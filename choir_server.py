#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
学校合唱团分声部试录合成后端（本地 HTTP + SQLite，不做音频处理）

业务模型
--------
- 发布规则：每句给出声部、起止拍与若干允许移调数（整数半音）；句间约束两类：
    * sustain  延音：两句须保持同一移调        （t_b - t_a = 0）
    * interval 同唱指定音程：两句相差给定半音  （t_b - t_a = k）
- 分区批准：声部指挥按分区（句集合 / 声部 / ID 区间）批准移调，系统求全约束一致解。
- 登记实录：录音师登记实录句的实际移调与节拍版本；一旦实录即固定音高与时间，
  不得改成新版值；录错单独标弃用，原记录仍可查；回执幂等且可查。
- 后续替补：换声部 / 退出 / 场记修订节拍后，仅对剩余未录句重新分配移调；
  在不弃用已录可用句的前提下若无完整解，返回具体冲突。
- 多解取舍（相同输入）：
    1) 保留最多“未变的已批准句”；
    2) 移调绝对值之和最小；
    3) 按句 ID 序取移调数列字典序最小（同约束组内全体随基准平移，等价于取最小基准）。
- 新节拍版复用：仅当已录句的起止拍与跨句延音接口（延音链接缝拍）均未改，
  对应实录才复用到新版；否则留在旧版可查、新版该句视为未录。
- 并发：所有写操作（含审批与实录）在同一全局锁 + 事务内按 ops.seq 单一全序生效。

运行：python3 choir_server.py --port 8000 --db choir.db
"""

import json
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

DB = None                       # 全局唯一 SQLite 连接（配合 LOCK 串行化）
LOCK = threading.RLock()        # 全局锁：所有请求处理均在其内，写操作形成单一全序

MAX_ALLOWED = 256               # 单句允许移调数上限
ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")

# ---------------------------------------------------------------- 基础工具

class ApiError(Exception):
    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status = status
        self.payload = {"error": code, "message": message}
        self.payload.update(extra)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def q(sql, args=()):
    return DB.execute(sql, args).fetchall()


def q1(sql, args=()):
    return DB.execute(sql, args).fetchone()


@contextmanager
def txn():
    """写事务：BEGIN IMMEDIATE，保证多步写原子生效。"""
    DB.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        DB.execute("ROLLBACK")
        raise
    DB.execute("COMMIT")


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def is_num(x):
    return is_int(x) or (isinstance(x, float) and x == x)  # 排除 NaN


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False)


# ---------------------------------------------------------------- 数据库

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY,
  name TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions(
  project TEXT NOT NULL,
  version INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(project, version)
);
CREATE TABLE IF NOT EXISTS phrases(
  project TEXT NOT NULL,
  version INTEGER NOT NULL,
  phrase_id TEXT NOT NULL,
  part TEXT NOT NULL,
  start_beat REAL NOT NULL,
  end_beat REAL NOT NULL,
  allowed TEXT NOT NULL,               -- JSON 数组：允许移调数（整数半音）
  PRIMARY KEY(project, version, phrase_id)
);
CREATE TABLE IF NOT EXISTS links(
  project TEXT NOT NULL,
  version INTEGER NOT NULL,
  a TEXT NOT NULL,
  b TEXT NOT NULL,
  k INTEGER NOT NULL,                  -- t_b - t_a = k
  kind TEXT NOT NULL,                  -- 'sustain' | 'interval'
  PRIMARY KEY(project, version, a, b, kind)
);
CREATE TABLE IF NOT EXISTS recordings(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  phrase_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  transposition INTEGER NOT NULL,
  deprecated INTEGER NOT NULL DEFAULT 0,
  deprecate_reason TEXT,
  carried_from INTEGER,                -- 复用自哪条旧版实录
  root_id INTEGER,                     -- 同一段实录的根记录 id（弃用按根级联）
  receipt_key TEXT,
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rec ON recordings(project, version, phrase_id, deprecated);
CREATE TABLE IF NOT EXISTS receipts(
  project TEXT NOT NULL,
  key TEXT NOT NULL,
  recording_id INTEGER NOT NULL,
  response TEXT NOT NULL,              -- 首次登记时的完整响应（回执）
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(project, key)
);
CREATE TABLE IF NOT EXISTS approvals(
  project TEXT NOT NULL,
  version INTEGER NOT NULL,
  phrase_id TEXT NOT NULL,
  value INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(project, version, phrase_id)
);
CREATE TABLE IF NOT EXISTS ops(        -- 全部写操作的单一全序日志
  project TEXT NOT NULL,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,                  -- publish_rules/approve/record/deprecate_recording/reassign
  detail TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(project, seq)
);
"""


def connect(path):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None        # 手动 BEGIN IMMEDIATE / COMMIT
    return conn


def init_db():
    DB.executescript(SCHEMA)


def next_seq(pid):
    return q1("SELECT COALESCE(MAX(seq),0)+1 s FROM ops WHERE project=?", (pid,))["s"]


def log_op(pid, seq, kind, detail):
    DB.execute("INSERT INTO ops(project,seq,kind,detail,created_at) VALUES(?,?,?,?,?)",
               (pid, seq, kind, jdump(detail), now_iso()))


# ---------------------------------------------------------------- 求解器

def solve(phrases, links, fixed, prefs):
    """
    phrases: {pid: {"allowed": [int], "allowed_set": set, ...}}
    links:   [{"a","b","k","kind"}]   语义：value[b] - value[a] == k
    fixed:   {pid: int}  已录可用句（硬约束，绝不改动）
    prefs:   {pid: int}  已批准句（软偏好）
    返回 (plan, conflicts)；有冲突时 plan 为 None。
    多解取舍：1) 保留最多未变已批准句  2) |移调| 之和最小  3) 句 ID 序字典序最小。
    """
    parent = {p: p for p in phrases}
    diff = {p: 0 for p in phrases}     # diff[x] = value(x) - value(parent[x])
    conflicts = []

    def find(x):
        if parent[x] == x:
            return x
        px = parent[x]
        root = find(px)
        diff[x] += diff[px]
        parent[x] = root
        return root

    for c in links:
        a, b, k = c["a"], c["b"], c["k"]
        ra, rb = find(a), find(b)
        if ra == rb:
            implied = diff[b] - diff[a]
            if implied != k:
                conflicts.append({
                    "type": "constraint_conflict",
                    "constraint": {"a": a, "b": b, "semitones": k, "kind": c.get("kind")},
                    "implied_difference": implied,
                    "message": f"约束矛盾：要求 {b} - {a} = {k} 半音，"
                               f"但既有约束链已推出二者相差 {implied} 半音",
                })
            continue
        # 把 ra 挂到 rb 下，保持 value(b) - value(a) = k
        diff[ra] = diff[b] - diff[a] - k
        parent[ra] = rb

    comps = {}
    for p in phrases:
        comps.setdefault(find(p), []).append((p, diff[p]))

    plan = {}
    for root, members in comps.items():
        members.sort(key=lambda t: t[0])
        fixed_members = [(p, pot) for p, pot in members if p in fixed]
        if fixed_members:
            # 组内有已录句：基准被实录值钉死
            shifts = {}
            for p, pot in fixed_members:
                shifts.setdefault(fixed[p] - pot, []).append(p)
            if len(shifts) > 1:
                conflicts.append({
                    "type": "recording_mismatch",
                    "component": [p for p, _ in members],
                    "recordings": [
                        {"phrase": p, "recorded_transposition": fixed[p],
                         "required_shift": fixed[p] - pot}
                        for p, pot in fixed_members
                    ],
                    "message": "已录句在同一约束组内推出不同的整体基准：" + "；".join(
                        f"句 {p} 实录 {fixed[p]}（要求基准 {fixed[p]-pot:+d}）"
                        for p, pot in fixed_members),
                })
                continue
            base = next(iter(shifts))
            bad = [{"phrase": p, "forced_value": base + pot, "allowed": phrases[p]["allowed"]}
                   for p, pot in members if base + pot not in phrases[p]["allowed_set"]]
            if bad:
                conflicts.append({
                    "type": "domain_violation",
                    "forced_by": [{"phrase": p, "recorded_transposition": fixed[p]}
                                  for p, pot in fixed_members],
                    "violations": bad,
                    "message": "已录句固定的移调使其他句无可允许值：" + "；".join(
                        f"句 {x['phrase']} 被迫取 {x['forced_value']}，但仅允许 {x['allowed']}"
                        for x in bad),
                })
                continue
            for p, pot in members:
                plan[p] = base + pot
            continue

        # 组内无已录句：可行基准 = 各句允许集平移后的交
        feas = None
        culprit = None
        for p, pot in members:
            shifted = {d - pot for d in phrases[p]["allowed"]}
            if feas is None:
                feas = shifted
                continue
            inter = feas & shifted
            if not inter:
                culprit = (p, pot, sorted(feas))
                break
            feas = inter
        if culprit is not None:
            p, pot, before = culprit
            conflicts.append({
                "type": "domain_empty",
                "component": [x for x, _ in members],
                "phrase": p,
                "relative_shift": pot,
                "phrase_allowed": phrases[p]["allowed"],
                "candidate_shifts_before": before,
                "message": f"约束组无可行移调：到句 {p}（允许 {phrases[p]['allowed']}，"
                           f"相对偏移 {pot:+d}）时，候选基准 {before} 与其无交集",
            })
            continue

        best_key, best_base = None, None
        for b in sorted(feas):
            kept = sum(1 for p, pot in members if prefs.get(p) == b + pot)
            cost = sum(abs(b + pot) for p, pot in members)
            # 第三键即“按句 ID 序字典序最小”：同组全体随基准同步平移，最小基准即字典序最小
            key = (-kept, cost, b)
            if best_key is None or key < best_key:
                best_key, best_base = key, b
        for p, pot in members:
            plan[p] = best_base + pot

    if conflicts:
        return None, conflicts
    return plan, []


# ---------------------------------------------------------------- 装载与派生

def must_project(pid):
    r = q1("SELECT * FROM projects WHERE id=?", (pid,))
    if not r:
        raise ApiError(404, "project_not_found", f"项目 {pid} 不存在")
    return r


def must_version(pid):
    v = q1("SELECT MAX(version) v FROM versions WHERE project=?", (pid,))["v"]
    if v is None:
        raise ApiError(409, "no_rules", "尚未发布规则")
    return v


def load_rules(pid, ver):
    phrases = {}
    for r in q("SELECT * FROM phrases WHERE project=? AND version=?", (pid, ver)):
        allowed = json.loads(r["allowed"])
        phrases[r["phrase_id"]] = {
            "part": r["part"], "start": r["start_beat"], "end": r["end_beat"],
            "allowed": allowed, "allowed_set": set(allowed),
        }
    links = [{"a": r["a"], "b": r["b"], "k": r["k"], "kind": r["kind"]}
             for r in q("SELECT * FROM links WHERE project=? AND version=? ORDER BY a,b", (pid, ver))]
    return phrases, links


def load_fixed(pid, ver):
    """当前版本有效（未弃用）实录：{phrase: transposition} 及元信息。"""
    fixed, meta = {}, {}
    for r in q("SELECT * FROM recordings WHERE project=? AND version=? AND deprecated=0 ORDER BY id",
               (pid, ver)):
        fixed[r["phrase_id"]] = r["transposition"]
        meta[r["phrase_id"]] = {"recording_id": r["id"], "receipt_key": r["receipt_key"],
                                "carried_from": r["carried_from"]}
    return fixed, meta


def load_approvals(pid, ver):
    return {r["phrase_id"]: r["value"]
            for r in q("SELECT * FROM approvals WHERE project=? AND version=?", (pid, ver))}


def build_plan(pid):
    """派生当前方案：已录句固定 + 求解器分配未录句。"""
    ver = q1("SELECT MAX(version) v FROM versions WHERE project=?", (pid,))["v"]
    if ver is None:
        return {"version": None, "status": "no_rules", "items": [], "conflicts": []}
    phrases, links = load_rules(pid, ver)
    fixed, rec_meta = load_fixed(pid, ver)
    prefs = load_approvals(pid, ver)
    plan, conflicts = solve(phrases, links, fixed, prefs)
    items = []
    for fid in sorted(phrases):
        ph = phrases[fid]
        item = {"phrase_id": fid, "part": ph["part"], "start": ph["start"],
                "end": ph["end"], "allowed": ph["allowed"]}
        if fid in fixed:
            item.update({"transposition": fixed[fid], "source": "recorded",
                         "recording_id": rec_meta[fid]["recording_id"],
                         "receipt_key": rec_meta[fid]["receipt_key"]})
        elif plan is not None:
            item["transposition"] = plan[fid]
            if prefs.get(fid) == plan[fid]:
                item["source"] = "approved"
            else:
                item["source"] = "proposed"
                if fid in prefs:
                    item["approved_value"] = prefs[fid]   # 已被新方案取代的批准值
        else:
            item["transposition"] = None
            item["source"] = "unassigned"
        items.append(item)
    return {"version": ver, "status": "ok" if not conflicts else "conflict",
            "items": items, "conflicts": conflicts}


def sustain_interface_changed(fid, old_sustains, new_sustains, old_phrases, new_phrases):
    """跨句延音接口：涉及 fid 的延音链及其接缝拍（a 的结束拍, b 的开始拍）是否有变化。"""
    def iface(sustains, ph):
        s = set()
        for c in sustains:
            if (c["a"] == fid or c["b"] == fid) and c["a"] in ph and c["b"] in ph:
                s.add((c["a"], c["b"], ph[c["a"]]["end"], ph[c["b"]]["start"]))
        return s
    return iface(old_sustains, old_phrases) != iface(new_sustains, new_phrases)


# ---------------------------------------------------------------- 入参校验

def must_dict(body):
    if not isinstance(body, dict):
        raise ApiError(422, "invalid_body", "请求体须为 JSON 对象")
    return body


def parse_allowed(p, i):
    if "allowed" in p:
        raw = p["allowed"]
        if not isinstance(raw, list) or not raw or not all(is_int(x) for x in raw):
            raise ApiError(422, "invalid_allowed", f"phrases[{i}].allowed 须为非空整数数组")
        allowed = sorted(set(raw))
    elif "allowed_range" in p:
        r = p["allowed_range"]
        if (not isinstance(r, list) or len(r) != 2 or not all(is_int(x) for x in r)
                or r[0] > r[1]):
            raise ApiError(422, "invalid_allowed",
                           f"phrases[{i}].allowed_range 须为 [最小, 最大] 整数")
        allowed = list(range(r[0], r[1] + 1))
    else:
        raise ApiError(422, "invalid_allowed", f"phrases[{i}] 缺少 allowed 或 allowed_range")
    if len(allowed) > MAX_ALLOWED:
        raise ApiError(422, "invalid_allowed", f"phrases[{i}] 允许移调数超过上限 {MAX_ALLOWED}")
    return allowed


def parse_phrases(raw):
    if not isinstance(raw, list) or not raw:
        raise ApiError(422, "invalid_phrases", "phrases 须为非空数组")
    out = {}
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            raise ApiError(422, "invalid_phrases", f"phrases[{i}] 须为对象")
        fid = p.get("id")
        if not isinstance(fid, str) or not fid:
            raise ApiError(422, "invalid_phrases", f"phrases[{i}].id 须为非空字符串")
        if fid in out:
            raise ApiError(422, "invalid_phrases", f"句 ID 重复: {fid}")
        part = p.get("part")
        if not isinstance(part, str) or not part:
            raise ApiError(422, "invalid_phrases", f"phrases[{i}].part 须为非空字符串")
        start, end = p.get("start"), p.get("end")
        if not is_num(start) or not is_num(end) or not end > start:
            raise ApiError(422, "invalid_phrases", f"phrases[{i}] 起止拍须为数字且 end>start")
        allowed = parse_allowed(p, i)
        out[fid] = {"part": part, "start": start, "end": end,
                    "allowed": allowed, "allowed_set": set(allowed)}
    return out


def parse_links(raw, phrases):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(422, "invalid_constraints", "constraints 须为数组")
    out, seen = [], set()
    for i, c in enumerate(raw):
        if not isinstance(c, dict):
            raise ApiError(422, "invalid_constraints", f"constraints[{i}] 须为对象")
        a, b, kind = c.get("a"), c.get("b"), c.get("kind")
        if kind not in ("sustain", "interval"):
            raise ApiError(422, "invalid_constraints",
                           f"constraints[{i}].kind 须为 sustain（延音）或 interval（同唱音程）")
        for ep in (a, b):
            if not isinstance(ep, str) or ep not in phrases:
                raise ApiError(422, "invalid_constraints", f"constraints[{i}] 引用了未知句: {ep}")
        if a == b:
            raise ApiError(422, "invalid_constraints", f"constraints[{i}] 不能自引用 {a}")
        if kind == "sustain":
            if "semitones" in c and c["semitones"] != 0:
                raise ApiError(422, "invalid_constraints", "sustain 约束的 semitones 只能为 0")
            k = 0
        else:
            k = c.get("semitones")
            if not is_int(k):
                raise ApiError(422, "invalid_constraints",
                               f"constraints[{i}].semitones 须为整数（t_b - t_a 的半音数）")
        if (a, b, kind) in seen:
            raise ApiError(422, "invalid_constraints", f"约束重复: {a}->{b} ({kind})")
        seen.add((a, b, kind))
        out.append({"a": a, "b": b, "k": k, "kind": kind})
    return out


def resolve_region(region, phrases):
    """分区：phrase_ids（列表）/ part（声部）/ from_id..to_id（ID 区间），可组合取交集。"""
    if not isinstance(region, dict) or not region:
        raise ApiError(422, "invalid_region",
                       "region 须为非空对象（phrase_ids / part / from_id / to_id）")
    ids = set(phrases)
    unknown = []
    if "phrase_ids" in region:
        req = region["phrase_ids"]
        if not isinstance(req, list) or not req or not all(isinstance(x, str) for x in req):
            raise ApiError(422, "invalid_region", "phrase_ids 须为非空字符串数组")
        unknown = [x for x in req if x not in phrases]
        ids &= set(req)
    if "part" in region:
        part = region["part"]
        if not isinstance(part, str) or not part:
            raise ApiError(422, "invalid_region", "part 须为非空字符串")
        ids &= {p for p in phrases if phrases[p]["part"] == part}
    lo, hi = region.get("from_id"), region.get("to_id")
    if lo is not None and not isinstance(lo, str):
        raise ApiError(422, "invalid_region", "from_id 须为字符串")
    if hi is not None and not isinstance(hi, str):
        raise ApiError(422, "invalid_region", "to_id 须为字符串")
    if lo is not None or hi is not None:
        ids = {p for p in ids if (lo is None or p >= lo) and (hi is None or p <= hi)}
    if unknown:
        raise ApiError(422, "unknown_phrases", f"分区含未知句: {unknown}", unknown=unknown)
    if not ids:
        raise ApiError(422, "empty_region", "分区解析后为空")
    return ids


# ---------------------------------------------------------------- 接口实现

def create_project(h, body, params):
    body = must_dict(body)
    pid = body.get("project_id") or "p" + uuid.uuid4().hex[:8]
    if not ID_RE.match(pid):
        raise ApiError(422, "invalid_project_id", "project_id 仅限字母数字 _ -，长度 1..64")
    name = body.get("name", "")
    if not isinstance(name, str):
        raise ApiError(422, "invalid_name", "name 须为字符串")
    with txn():
        if q1("SELECT 1 FROM projects WHERE id=?", (pid,)):
            raise ApiError(409, "project_exists", f"项目 {pid} 已存在")
        DB.execute("INSERT INTO projects VALUES(?,?,?)", (pid, name, now_iso()))
    send_json(h, 201, {"project_id": pid, "name": name})


def get_project(h, pid, body, params):
    must_project(pid)
    ver = q1("SELECT MAX(version) v FROM versions WHERE project=?", (pid,))["v"]
    info = {"project": pid, "current_version": ver}
    if ver is not None:
        plan = build_plan(pid)
        info.update({
            "phrases": len(q("SELECT 1 FROM phrases WHERE project=? AND version=?", (pid, ver))),
            "active_recordings": q1("SELECT COUNT(*) c FROM recordings WHERE project=? "
                                    "AND version=? AND deprecated=0", (pid, ver))["c"],
            "approvals": q1("SELECT COUNT(*) c FROM approvals WHERE project=? AND version=?",
                            (pid, ver))["c"],
            "plan_status": plan["status"],
        })
    send_json(h, 200, info)


def publish_rules(h, pid, body, params):
    must_project(pid)
    body = must_dict(body)
    phrases = parse_phrases(body.get("phrases"))
    links = parse_links(body.get("constraints"), phrases)
    old_ver = q1("SELECT MAX(version) v FROM versions WHERE project=?", (pid,))["v"]
    new_ver = 1 if old_ver is None else old_ver + 1
    carried, dropped = [], []
    with txn():
        seq = next_seq(pid)
        DB.execute("INSERT INTO versions VALUES(?,?,?,?)", (pid, new_ver, seq, now_iso()))
        for fid, p in phrases.items():
            DB.execute("INSERT INTO phrases VALUES(?,?,?,?,?,?,?)",
                       (pid, new_ver, fid, p["part"], p["start"], p["end"], jdump(p["allowed"])))
        for c in links:
            DB.execute("INSERT INTO links VALUES(?,?,?,?,?,?)",
                       (pid, new_ver, c["a"], c["b"], c["k"], c["kind"]))
        if old_ver is not None:
            old_phrases, old_links = load_rules(pid, old_ver)
            old_sus = [c for c in old_links if c["kind"] == "sustain"]
            new_sus = [c for c in links if c["kind"] == "sustain"]
            # 复用判定：起止拍不变 且 跨句延音接口不变
            for r in q("SELECT * FROM recordings WHERE project=? AND version=? AND deprecated=0",
                       (pid, old_ver)):
                fid = r["phrase_id"]
                reasons = []
                if fid not in phrases:
                    reasons.append("phrase_removed")
                else:
                    op, np_ = old_phrases[fid], phrases[fid]
                    if op["start"] != np_["start"] or op["end"] != np_["end"]:
                        reasons.append("beats_changed")
                    if sustain_interface_changed(fid, old_sus, new_sus, old_phrases, phrases):
                        reasons.append("sustain_interface_changed")
                if reasons:
                    dropped.append({"phrase_id": fid, "recording_id": r["id"],
                                    "transposition": r["transposition"], "reasons": reasons})
                else:
                    root = r["root_id"] if r["root_id"] is not None else r["id"]
                    cur = DB.execute(
                        "INSERT INTO recordings(project,phrase_id,version,transposition,"
                        "deprecated,carried_from,root_id,receipt_key,seq,created_at) "
                        "VALUES(?,?,?,?,0,?,?,?,?,?)",
                        (pid, fid, new_ver, r["transposition"], r["id"], root,
                         r["receipt_key"], seq, now_iso()))
                    carried.append({"phrase_id": fid, "recording_id": cur.lastrowid,
                                    "carried_from": r["id"], "transposition": r["transposition"]})
            # 已批准句带入新版（值仍合法时），作为“保留最多未变”的基准
            for fid, val in load_approvals(pid, old_ver).items():
                if fid in phrases and val in phrases[fid]["allowed_set"]:
                    DB.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?)",
                               (pid, new_ver, fid, val, seq, now_iso()))
        plan = build_plan(pid)
        log_op(pid, seq, "publish_rules",
               {"version": new_ver, "phrases": len(phrases), "constraints": len(links),
                "carried": carried, "dropped": dropped,
                "status": plan["status"], "conflicts": plan["conflicts"]})
    send_json(h, 201, {"project": pid, "version": new_ver, "seq": seq,
                       "carried_recordings": carried, "dropped_recordings": dropped,
                       "plan": plan})


def get_rules(h, pid, body, params):
    must_project(pid)
    if "version" in params:
        try:
            ver = int(params["version"][0])
        except ValueError:
            raise ApiError(422, "invalid_version", "version 须为整数")
        if not q1("SELECT 1 FROM versions WHERE project=? AND version=?", (pid, ver)):
            raise ApiError(404, "version_not_found", f"版本 {ver} 不存在")
    else:
        ver = must_version(pid)
    phrases, links = load_rules(pid, ver)
    send_json(h, 200, {
        "project": pid, "version": ver,
        "phrases": [{"id": fid, "part": phrases[fid]["part"], "start": phrases[fid]["start"],
                     "end": phrases[fid]["end"], "allowed": phrases[fid]["allowed"]}
                    for fid in sorted(phrases)],
        "constraints": [{"a": c["a"], "b": c["b"], "kind": c["kind"], "semitones": c["k"]}
                        for c in links],
    })


def approve(h, pid, body, params):
    must_project(pid)
    ver = must_version(pid)
    body = must_dict(body)
    phrases, links = load_rules(pid, ver)
    ids = resolve_region(body.get("region"), phrases)
    values = body.get("values")          # 可选：分区内显式指定移调（硬钉），其余自动求解
    fixed, _ = load_fixed(pid, ver)
    pinned = {}
    if values is not None:
        if not isinstance(values, dict) or not values:
            raise ApiError(422, "invalid_values", "values 须为非空对象 {句ID: 移调数}")
        for k, v in values.items():
            if k not in ids:
                raise ApiError(422, "value_outside_region", f"values 含分区外的句: {k}")
            if not is_int(v):
                raise ApiError(422, "invalid_values", f"句 {k} 的移调数须为整数")
            if v not in phrases[k]["allowed_set"]:
                raise ApiError(422, "value_not_allowed",
                               f"句 {k} 不允许移调 {v}，允许 {phrases[k]['allowed']}",
                               allowed=phrases[k]["allowed"])
            if k in fixed and fixed[k] != v:
                raise ApiError(409, "cannot_override_recording",
                               f"句 {k} 已实录为 {fixed[k]}，不得把实录改成新版值",
                               recorded=fixed[k])
            pinned[k] = v
    prefs = load_approvals(pid, ver)
    merged = dict(fixed)
    merged.update(pinned)
    plan, conflicts = solve(phrases, links, merged, prefs)
    if conflicts:
        raise ApiError(409, "no_complete_solution",
                       "该分区批准下无完整解（未弃用任何已录可用句）", conflicts=conflicts)
    changed = [{"phrase_id": f, "from": prefs[f], "to": plan[f]}
               for f in sorted(ids) if f in prefs and prefs[f] != plan[f]]
    stale = [{"phrase_id": f, "approved": prefs[f], "plan": plan.get(f)}
             for f in sorted(prefs) if f not in ids and prefs[f] != plan.get(f)]
    with txn():
        seq = next_seq(pid)
        for fid in sorted(ids):
            DB.execute("INSERT OR REPLACE INTO approvals VALUES(?,?,?,?,?,?)",
                       (pid, ver, fid, plan[fid], seq, now_iso()))
        log_op(pid, seq, "approve",
               {"version": ver, "region": body.get("region"), "pinned": pinned,
                "approved": {f: plan[f] for f in sorted(ids)},
                "changed_approvals": changed, "stale_approvals": stale})
    send_json(h, 200, {"project": pid, "version": ver, "seq": seq,
                       "approved": {f: plan[f] for f in sorted(ids)},
                       "changed_approvals": changed, "stale_approvals": stale,
                       "plan": build_plan(pid)})


def get_approvals(h, pid, body, params):
    must_project(pid)
    ver = must_version(pid)
    rows = q("SELECT * FROM approvals WHERE project=? AND version=? ORDER BY phrase_id",
             (pid, ver))
    send_json(h, 200, {"project": pid, "version": ver, "approvals": [
        {"phrase_id": r["phrase_id"], "transposition": r["value"],
         "seq": r["seq"], "updated_at": r["updated_at"]} for r in rows]})


def record(h, pid, body, params):
    must_project(pid)
    body = must_dict(body)
    phrase_id = body.get("phrase_id")
    transposition = body.get("transposition")
    beat_version = body.get("beat_version")
    key = body.get("receipt_key")
    if not isinstance(phrase_id, str) or not phrase_id:
        raise ApiError(422, "invalid_recording", "phrase_id 须为非空字符串")
    if not is_int(transposition):
        raise ApiError(422, "invalid_recording", "transposition 须为整数半音")
    if not is_int(beat_version):
        raise ApiError(422, "invalid_recording", "beat_version 须为整数")
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise ApiError(422, "invalid_recording", "receipt_key 须为 1..128 位字母数字 _ . : -")
    # 幂等：同一回执键重复登记，直接返回首次回执（不产生新记录、不进全序日志）
    row = q1("SELECT * FROM receipts WHERE project=? AND key=?", (pid, key))
    if row:
        resp = json.loads(row["response"])
        resp["duplicate"] = True
        send_json(h, 200, resp)
        return
    ver = q1("SELECT MAX(version) v FROM versions WHERE project=?", (pid,))["v"]
    if ver is None:
        raise ApiError(409, "no_rules", "尚未发布规则")
    if beat_version != ver:
        raise ApiError(409, "stale_beat_version",
                       f"当前节拍版本为 {ver}，收到 {beat_version}；请按当前版本登记",
                       current_version=ver)
    phrases, links = load_rules(pid, ver)
    if phrase_id not in phrases:
        raise ApiError(404, "phrase_not_found", f"句 {phrase_id} 不在当前版本规则中")
    existing = q1("SELECT * FROM recordings WHERE project=? AND version=? AND phrase_id=? "
                  "AND deprecated=0", (pid, ver, phrase_id))
    if existing:
        raise ApiError(409, "already_recorded",
                       f"句 {phrase_id} 在当前版本已有有效实录（recording_id={existing['id']}），"
                       f"如需重录请先将其标弃用", recording_id=existing["id"])
    with txn():
        seq = next_seq(pid)
        cur = DB.execute(
            "INSERT INTO recordings(project,phrase_id,version,transposition,deprecated,"
            "carried_from,root_id,receipt_key,seq,created_at) VALUES(?,?,?,?,0,NULL,NULL,?,?,?)",
            (pid, phrase_id, ver, transposition, key, seq, now_iso()))
        rid = cur.lastrowid
        plan = build_plan(pid)
        receipt = {"receipt_key": key, "recording_id": rid, "project": pid,
                   "phrase_id": phrase_id, "transposition": transposition,
                   "beat_version": ver, "seq": seq, "recorded_at": now_iso(),
                   "plan_status": plan["status"]}
        resp = dict(receipt)
        resp["plan"] = plan
        if plan["conflicts"]:
            resp["message"] = ("实录已登记并固定，但当前在不弃用已录可用句的前提下无完整解；"
                               "请检查 conflicts，录错可标弃用后重录")
        DB.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?)",
                   (pid, key, rid, jdump(resp), seq, now_iso()))
        log_op(pid, seq, "record", {"receipt": receipt, "status": plan["status"],
                                    "conflicts": plan["conflicts"]})
    send_json(h, 201, resp)


def list_recordings(h, pid, body, params):
    must_project(pid)
    sql = "SELECT * FROM recordings WHERE project=?"
    args = [pid]
    if "phrase_id" in params:
        sql += " AND phrase_id=?"
        args.append(params["phrase_id"][0])
    if "version" in params:
        sql += " AND version=?"
        args.append(int(params["version"][0]))
    if params.get("active_only", ["0"])[0] in ("1", "true"):
        sql += " AND deprecated=0"
    sql += " ORDER BY id"
    rows = [{
        "recording_id": r["id"], "phrase_id": r["phrase_id"], "version": r["version"],
        "transposition": r["transposition"], "deprecated": bool(r["deprecated"]),
        "deprecate_reason": r["deprecate_reason"], "carried_from": r["carried_from"],
        "root_id": r["root_id"], "receipt_key": r["receipt_key"],
        "seq": r["seq"], "created_at": r["created_at"],
    } for r in q(sql, args)]
    send_json(h, 200, {"project": pid, "recordings": rows})


def deprecate_recording(h, pid, rec_id, body, params):
    must_project(pid)
    try:
        rid = int(rec_id)
    except ValueError:
        raise ApiError(404, "recording_not_found", f"实录 {rec_id} 不存在")
    r = q1("SELECT * FROM recordings WHERE id=? AND project=?", (rid, pid))
    if not r:
        raise ApiError(404, "recording_not_found", f"实录 {rec_id} 不存在")
    reason = (must_dict(body) if body else {}).get("reason", "")
    if r["deprecated"]:
        send_json(h, 200, {"recording_id": rid, "already_deprecated": True,
                           "plan": build_plan(pid)})
        return
    # 弃用按“同一段实录”级联：含各版本复用副本；原记录保留可查
    root = r["root_id"] if r["root_id"] is not None else r["id"]
    with txn():
        seq = next_seq(pid)
        affected = [x["id"] for x in q(
            "SELECT id FROM recordings WHERE project=? AND (id=? OR root_id=?) AND deprecated=0",
            (pid, root, root))]
        DB.execute("UPDATE recordings SET deprecated=1, deprecate_reason=? "
                   "WHERE project=? AND (id=? OR root_id=?)", (reason, pid, root, root))
        plan = build_plan(pid)
        log_op(pid, seq, "deprecate_recording",
               {"recording_id": rid, "root_id": root, "affected": affected,
                "phrase_id": r["phrase_id"], "reason": reason,
                "status": plan["status"], "conflicts": plan["conflicts"]})
    send_json(h, 200, {"recording_id": rid, "deprecated": True,
                       "affected_recordings": affected, "seq": seq, "plan": plan})


def reassign(h, pid, body, params):
    """后续替补：换声部/退出/场记修订后，仅对剩余未录句重新分配移调。"""
    must_project(pid)
    ver = must_version(pid)
    body = must_dict(body)
    reason = body.get("reason", "")
    allowed_updates = body.get("allowed_updates") or {}
    part_updates = body.get("part_updates") or {}
    if not isinstance(allowed_updates, dict) or not isinstance(part_updates, dict):
        raise ApiError(422, "invalid_reassign", "allowed_updates / part_updates 须为对象")
    phrases, links = load_rules(pid, ver)
    for fid, lst in allowed_updates.items():
        if fid not in phrases:
            raise ApiError(422, "unknown_phrases", f"allowed_updates 含未知句: {fid}")
        if not isinstance(lst, list) or not lst or not all(is_int(x) for x in lst):
            raise ApiError(422, "invalid_allowed", f"句 {fid} 的允许移调须为非空整数数组")
        lst = sorted(set(lst))
        if len(lst) > MAX_ALLOWED:
            raise ApiError(422, "invalid_allowed", f"句 {fid} 允许移调数超过上限 {MAX_ALLOWED}")
        allowed_updates[fid] = lst
    for fid, pt in part_updates.items():
        if fid not in phrases:
            raise ApiError(422, "unknown_phrases", f"part_updates 含未知句: {fid}")
        if not isinstance(pt, str) or not pt:
            raise ApiError(422, "invalid_part", f"句 {fid} 的声部须为非空字符串")
    fixed, _ = load_fixed(pid, ver)
    prefs = load_approvals(pid, ver)
    old_plan, _ = solve(phrases, links, fixed, prefs)
    new_phrases = {fid: dict(p) for fid, p in phrases.items()}
    for fid, lst in allowed_updates.items():
        new_phrases[fid]["allowed"] = lst
        new_phrases[fid]["allowed_set"] = set(lst)
    for fid, pt in part_updates.items():
        new_phrases[fid]["part"] = pt
    # 已录句仍在 fixed 中钉死：绝不会把实录改成新版值
    plan, conflicts = solve(new_phrases, links, fixed, prefs)
    if conflicts:
        raise ApiError(409, "no_complete_solution",
                       "在不弃用已录可用句的情况下无完整解", conflicts=conflicts)
    changed = [{"phrase_id": f, "from": (old_plan or {}).get(f), "to": plan[f]}
               for f in sorted(plan) if (old_plan or {}).get(f) != plan[f]]
    stale = [{"phrase_id": f, "approved": prefs[f], "plan": plan.get(f)}
             for f in sorted(prefs) if prefs[f] != plan.get(f)]
    with txn():
        seq = next_seq(pid)
        for fid, lst in allowed_updates.items():
            DB.execute("UPDATE phrases SET allowed=? WHERE project=? AND version=? AND phrase_id=?",
                       (jdump(lst), pid, ver, fid))
        for fid, pt in part_updates.items():
            DB.execute("UPDATE phrases SET part=? WHERE project=? AND version=? AND phrase_id=?",
                       (pt, pid, ver, fid))
        log_op(pid, seq, "reassign",
               {"version": ver, "reason": reason, "allowed_updates": allowed_updates,
                "part_updates": part_updates, "changed": changed, "stale_approvals": stale})
    send_json(h, 200, {"project": pid, "version": ver, "seq": seq, "reason": reason,
                       "changed": changed, "stale_approvals": stale,
                       "plan": build_plan(pid)})


def get_plan(h, pid, body, params):
    must_project(pid)
    send_json(h, 200, dict(build_plan(pid), project=pid))


def get_delivery(h, pid, body, params):
    """交付：当前版本可直接使用的一版（已录句固定值 + 未录句分配值）。"""
    must_project(pid)
    plan = build_plan(pid)
    ready = (plan["status"] == "ok"
             and all(it["transposition"] is not None for it in plan["items"]))
    send_json(h, 200, {"project": pid, "version": plan["version"], "ready": ready,
                       "items": plan["items"], "conflicts": plan["conflicts"]})


def get_receipt(h, pid, key, body, params):
    must_project(pid)
    r = q1("SELECT * FROM receipts WHERE project=? AND key=?", (pid, key))
    if not r:
        raise ApiError(404, "receipt_not_found", f"回执 {key} 不存在")
    send_json(h, 200, json.loads(r["response"]))


def list_receipts(h, pid, body, params):
    must_project(pid)
    rows = q("SELECT * FROM receipts WHERE project=? ORDER BY seq", (pid,))
    send_json(h, 200, {"project": pid, "receipts": [
        {"key": r["key"], "recording_id": r["recording_id"],
         "seq": r["seq"], "created_at": r["created_at"]} for r in rows]})


def get_ops(h, pid, body, params):
    must_project(pid)
    rows = q("SELECT * FROM ops WHERE project=? ORDER BY seq", (pid,))
    send_json(h, 200, {"project": pid, "ops": [
        {"seq": r["seq"], "kind": r["kind"], "detail": json.loads(r["detail"]),
         "created_at": r["created_at"]} for r in rows]})


def health(h, body, params):
    send_json(h, 200, {"ok": True})


def root_info(h, body, params):
    send_json(h, 200, {
        "service": "合唱团分声部试录合成后端",
        "endpoints": [f"{m} {p}" for m, p, _ in ROUTES],
    })


# ---------------------------------------------------------------- 路由与 HTTP

ROUTES = [
    ("GET",  r"^/$",                                        root_info),
    ("GET",  r"^/health$",                                  health),
    ("POST", r"^/projects$",                                create_project),
    ("GET",  r"^/projects/([^/]+)$",                        get_project),
    ("POST", r"^/projects/([^/]+)/rules$",                  publish_rules),
    ("GET",  r"^/projects/([^/]+)/rules$",                  get_rules),
    ("POST", r"^/projects/([^/]+)/approvals$",              approve),
    ("GET",  r"^/projects/([^/]+)/approvals$",              get_approvals),
    ("POST", r"^/projects/([^/]+)/recordings$",             record),
    ("GET",  r"^/projects/([^/]+)/recordings$",             list_recordings),
    ("POST", r"^/projects/([^/]+)/recordings/([^/]+)/deprecate$", deprecate_recording),
    ("GET",  r"^/projects/([^/]+)/receipts$",               list_receipts),
    ("GET",  r"^/projects/([^/]+)/receipts/([^/]+)$",       get_receipt),
    ("POST", r"^/projects/([^/]+)/reassign$",               reassign),
    ("GET",  r"^/projects/([^/]+)/plan$",                   get_plan),
    ("GET",  r"^/projects/([^/]+)/delivery$",               get_delivery),
    ("GET",  r"^/projects/([^/]+)/ops$",                    get_ops),
]


def send_json(h, status, obj):
    data = jdump(obj).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


def read_json_body(h):
    n = int(h.headers.get("Content-Length") or 0)
    if n == 0:
        return {}
    raw = h.rfile.read(n)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        raise ApiError(400, "bad_json", "请求体不是合法 JSON")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        try:
            with LOCK:      # 全局锁：审批与实录等所有请求按同一完整顺序生效
                self._route(method)
        except ApiError as e:
            send_json(self, e.status, e.payload)
        except Exception as e:  # noqa
            send_json(self, 500, {"error": "internal", "message": str(e)})

    def _route(self, method):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        body = read_json_body(self) if method == "POST" else {}
        for m, rx, fn in ROUTES:
            if m != method:
                continue
            mo = re.match(rx, parsed.path)
            if mo:
                groups = [unquote(g) for g in mo.groups()]
                return fn(self, *groups, body=body, params=params)
        raise ApiError(404, "not_found", f"无此路由: {method} {parsed.path}")


class Server(ThreadingHTTPServer):
    daemon_threads = True


def make_server(port, db_path, host="127.0.0.1"):
    global DB
    DB = connect(db_path)
    init_db()
    return Server((host, port), Handler)


def main():
    import argparse
    ap = argparse.ArgumentParser(description="合唱团分声部试录合成后端")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--db", default="choir.db")
    args = ap.parse_args()
    httpd = make_server(args.port, args.db, args.host)
    print(f"合唱团合成后端已启动: http://{args.host}:{args.port}  (db={args.db})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
