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
import hashlib
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

DB = None                       # 全局唯一 SQLite 连接（配合 LOCK 串行化）
LOCK = threading.RLock()        # 全局锁：所有请求处理均在其内，写操作形成单一全序

MAX_ALLOWED = 256               # 单句允许移调数上限
MAX_CUT_SEGMENTS = 5000         # 单稿片段数上限
MAX_CUT_CHANGES = 5000          # 单次提交改动区间数上限
ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
CUT_ID_RE = ID_RE
KEY_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
ISSUE_NO_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
TRACK_RE = re.compile(r"^[^\x00-\x1f]{1,64}$")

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
  kind TEXT NOT NULL,                  -- publish_rules/approve/record/deprecate_recording/reassign/cutlist_create/cut_submit/cut_sign
  detail TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(project, seq)
);
-- ------------------------------------------------ 剪辑单（合稿 / 签发）
CREATE TABLE IF NOT EXISTS cutlists(
  id TEXT PRIMARY KEY,                 -- 剪辑单编号（客户端可给，否则 cl-xxxx）
  project TEXT NOT NULL,
  name TEXT,
  current_draft_id INTEGER,           -- 当前稿 cut_drafts.id
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cut_drafts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  cutlist_id TEXT NOT NULL,
  revision INTEGER NOT NULL,          -- 单内单调递增的稿次（初稿=1）
  base_draft_id INTEGER,               -- 本次提交指定的出发稿；初稿为 NULL
  kind TEXT NOT NULL,                  -- initial / cut_edit（出发稿即当前稿）/ cut_merge（与当前稿合稿）
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(cutlist_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_cut_drafts_cl ON cut_drafts(cutlist_id, revision);
CREATE TABLE IF NOT EXISTS cut_segments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  draft_id INTEGER NOT NULL,
  seg_no INTEGER NOT NULL,            -- 该稿内的片段编号（从 1 起，按排列顺序）
  track TEXT NOT NULL,                -- 声轨
  recording_id INTEGER NOT NULL,      -- 引用 recordings.id（具体复用行；同根视为同一录音）
  src_start INTEGER NOT NULL,         -- 实录原节拍稿源拍起（含）
  src_end INTEGER NOT NULL,           -- 源拍止（不含）
  out_start INTEGER NOT NULL,         -- 非负整数成片起拍；成片区间 [out_start, out_start+(src_end-src_start))
  -- 谱系：本块由出发稿（anchor_draft_id）的哪个片段（anchor_seg_id）的哪段源拍切出
  anchor_draft_id INTEGER,
  anchor_seg_id INTEGER,
  anchor_lo INTEGER,
  anchor_hi INTEGER,
  UNIQUE(draft_id, seg_no)
);
CREATE INDEX IF NOT EXISTS idx_cut_seg_draft ON cut_segments(draft_id, seg_no);
CREATE TABLE IF NOT EXISTS cut_submit_receipts(   -- 剪辑提交幂等回执
  project TEXT NOT NULL,
  cutlist_id TEXT NOT NULL,
  key TEXT NOT NULL,
  draft_id INTEGER NOT NULL,
  response TEXT NOT NULL,
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(cutlist_id, key)
);
CREATE TABLE IF NOT EXISTS cut_issues(             -- 成片签发编号（固定对应当时的稿）
  issue_no TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  cutlist_id TEXT NOT NULL,
  draft_id INTEGER NOT NULL,
  content_hash TEXT NOT NULL,
  receipt TEXT NOT NULL,             -- 首次签发的完整回执（含冻结稿快照）
  seq INTEGER NOT NULL,
  created_at TEXT NOT NULL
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


def pick_field(d, names, default=None):
    """按候选键顺序取第一个非 None 值（兼容不同接口命名；规范名排在最前）。"""
    for k in names:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default


def range_from_field(ch):
    """从扁平 src_start/src_end 或嵌套 source_range/range/src:[lo,hi] 取源拍区间。"""
    lo = pick_field(ch, ("src_start", "source_start", "src_start_beat",
                         "source_start_beat"))
    hi = pick_field(ch, ("src_end", "source_end", "src_end_beat",
                         "source_end_beat"))
    if lo is None or hi is None:
        for k in ("source_range", "src_range", "range", "src"):
            rv = ch.get(k) if isinstance(ch, dict) else None
            if isinstance(rv, (list, tuple)) and len(rv) == 2:
                lo, hi = rv[0], rv[1]
                break
    return lo, hi


def as_recording_id(v):
    if isinstance(v, dict):
        v = v.get("recording_id") or v.get("id") or v.get("rec_id")
    return v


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


# ---------------------------------------------------------------- 剪辑单：合稿与成片签发

"""
剪辑单模型
----------
- 一张剪辑单（cutlist）有若干历史稿（cut_drafts，revision 单调）；初稿由一组编号片段组成。
- 片段（cut_segments）：声轨 track、实录编号 recording_id、源拍区间 [src_start,src_end)
  （整数、含起含止语义为含起不含止，须落在该实录原节拍稿所录句内）、成片起拍 out_start
  （非负整数）；成片占用长度恒等于源区间长度：[out_start, out_start+(src_end-src_start))。
- 同一声轨的成片区间不得重叠；不同声轨可同拍。同一实录可被多个片段独立引用。
- 提交（submit）指定出发稿 base_draft_id 与按该稿片段编号+源拍段给出的一批改动；
  同一次提交对同一片段的改动区间互不重叠。改动动作：删除 / 移动到新成片起拍 /
  换同项目同句且覆盖该源拍段的实录；移动与换实录可兼得。
- 出发稿即当前稿：直接切分应用。出发稿是旧稿：把本批改动与当前稿做三方合稿，
  以出发稿的每个源拍小段为原子比较双方最后保留内容——一方未改则沿用另一方；
  双方改成相同值只采纳一次；移动维度与换实录维度可分别取自双方（可兼得）；
  同一项结果不同、或一边删除另一边修改 -> merge_conflict（指出出发稿片段编号与拍段）；
  合出的新稿若同轨重叠 -> track_overlap（报成片冲突位置）。任何失败都不产生新稿。
- 签发（sign）针对当前稿：非空、无同轨重叠、所用实录（按同根实录身份）均未弃用；
  签发编号固定对应那一稿；同编号重送同稿返回原回执，同编号换稿拒绝。
- 领取（release）按签发编号取冻结稿；领取时若所用实录后来被弃用（含节拍改版复用的
  同根副本级联弃用），整份拒绝并列出受影响片段。
"""


def must_cutlist(pid, cid):
    r = q1("SELECT * FROM cutlists WHERE id=? AND project=?", (cid, pid))
    if not r:
        raise ApiError(404, "cutlist_not_found", f"剪辑单 {cid} 不存在")
    return r


def load_cut_draft(draft_id):
    r = q1("SELECT * FROM cut_drafts WHERE id=?", (draft_id,))
    if not r:
        raise ApiError(404, "draft_not_found", f"剪辑稿 {draft_id} 不存在")
    return r


def load_cut_segments(draft_id):
    return [dict(r) for r in q(
        "SELECT * FROM cut_segments WHERE draft_id=? ORDER BY seg_no", (draft_id,))]


def load_cut_segment_row(seg_id):
    r = q1("SELECT * FROM cut_segments WHERE id=?", (seg_id,))
    return dict(r) if r else None


def load_rec_map(pid, rec_ids):
    """加载若干实录行；返回 {recording_id: dict}。"""
    ids = sorted({int(x) for x in rec_ids if x is not None})
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    return {r["id"]: dict(r) for r in q(
        f"SELECT * FROM recordings WHERE project=? AND id IN ({ph})", [pid, *ids])}


def rec_root_id(rec):
    """同一次实录在不同节拍版的复用编号视为同一录音：以根记录 id 为身份。"""
    return rec["root_id"] if rec["root_id"] is not None else rec["id"]


def recording_phrase_bounds(pid, rec):
    """该实录登记节拍版本中所属句的整数/数字起止拍。"""
    r = q1("SELECT start_beat AS s, end_beat AS e FROM phrases "
           "WHERE project=? AND version=? AND phrase_id=?",
           (pid, rec["version"], rec["phrase_id"]))
    return (r["s"], r["e"]) if r else (None, None)


def recording_deprecated_state(pid, rec_id):
    """返回 (是否已弃用[含同根级联], 根实录 id, 弃用原因)。"""
    rec = q1("SELECT * FROM recordings WHERE id=? AND project=?", (rec_id, pid))
    if not rec:
        return True, None, "recording_missing"
    root_id = rec_root_id(dict(rec))
    root = q1("SELECT deprecated, deprecate_reason FROM recordings "
              "WHERE id=? AND project=?", (root_id, pid))
    dep = bool(rec["deprecated"]) or bool(root and root["deprecated"])
    reason = rec["deprecate_reason"] or (root["deprecate_reason"] if root else None)
    return dep, root_id, reason


def seg_out_end(s):
    if "src_end" in s:
        return s["out_start"] + s["src_end"] - s["src_start"]
    return s["out_start"] + s["src_hi"] - s["src_lo"]


def seg_src_range(s):
    """统一返回片段的源拍区间 [lo, hi)（兼容库行 src_start/end 与合并块 src_lo/hi）。"""
    if "src_end" in s:
        return s["src_start"], s["src_end"]
    return s["src_lo"], s["src_hi"]


def piece_from_base(seg, lo, hi):
    """出发稿片段 seg 的源子区间 [lo,hi) 原样保留时，按线性映射得到的成片块。"""
    return {
        "track": seg["track"],
        "recording_id": seg["recording_id"],
        "src_lo": lo,
        "src_hi": hi,
        "out_start": seg["out_start"] + (lo - seg["src_start"]),
    }


def find_track_overlaps(segs):
    """同一声轨成片区间重叠检测；返回冲突明细（含成片拍位置与涉及片段）。"""
    for i, s in enumerate(segs, 1):
        s.setdefault("seg_no", i)
    conflicts = []
    by_track = {}
    for s in segs:
        by_track.setdefault(s["track"], []).append(s)
    for track, lst in by_track.items():
        lst = sorted(lst, key=lambda s: (s["out_start"], s["seg_no"]))
        for i, a in enumerate(lst):
            ae = seg_out_end(a)
            for b in lst[i + 1:]:
                be = seg_out_end(b)
                if b["out_start"] >= ae:
                    break  # 起点已不小于 a 的终点，其后更不可能与 a 重叠
                if a["out_start"] < be and b["out_start"] < ae:
                    lo = max(a["out_start"], b["out_start"])
                    hi = min(ae, be)

                    def view(s):
                        lo, hi = seg_src_range(s)
                        return {"seg_no": s["seg_no"], "recording_id": s["recording_id"],
                                "src_start": lo, "src_end": hi,
                                "out_start": s["out_start"], "out_end": seg_out_end(s)}

                    conflicts.append({
                        "type": "track_overlap",
                        "kind": "same_track_overlap",
                        "track": track,
                        "film_start": lo,
                        "film_end": hi,
                        "position": [lo, hi],
                        "segments": [view(a), view(b)],
                        "message": f"声轨「{track}」在成片拍 [{lo},{hi}) 同轨重叠："
                                   f"片段 #{a['seg_no']} 与 #{b['seg_no']}",
                    })
    return conflicts


def draft_payload(pid, draft_id):
    """组装一个稿的完整可读视图（片段带实录/弃用/句拍信息与实时重叠检测）。"""
    d = load_cut_draft(draft_id)
    segs = load_cut_segments(draft_id)
    rec_map = load_rec_map(pid, [s["recording_id"] for s in segs])
    out_segs = []
    for s in segs:
        item = {k: s[k] for k in (
            "id", "seg_no", "track", "recording_id", "src_start", "src_end",
            "out_start", "anchor_draft_id", "anchor_seg_id", "anchor_lo", "anchor_hi")}
        item["out_end"] = seg_out_end(s)
        rec = rec_map.get(s["recording_id"])
        if rec:
            ps, pe = recording_phrase_bounds(pid, rec)
            item.update({
                "phrase_id": rec["phrase_id"],
                "recording_root_id": rec_root_id(rec),
                "recording_version": rec["version"],
                "recording_deprecated": bool(rec["deprecated"]),
                "deprecate_reason": rec["deprecate_reason"],
                "phrase_beats": [ps, pe],
            })
        else:
            item["recording_deprecated"] = None
        out_segs.append(item)
    return {
        "draft_id": d["id"], "cutlist_id": d["cutlist_id"], "revision": d["revision"],
        "kind": d["kind"], "base_draft_id": d["base_draft_id"], "seq": d["seq"],
        "created_at": d["created_at"], "segments": out_segs,
        "overlaps": find_track_overlaps(segs),
    }


def affected_segment_view(s, pid):
    """签发/领取被弃用实录阻断时的受影响片段视图。"""
    dep, root_id, reason = recording_deprecated_state(pid, s["recording_id"])
    rec = q1("SELECT phrase_id FROM recordings WHERE id=? AND project=?",
             (s["recording_id"], pid))
    return {
        "seg_no": s["seg_no"], "track": s["track"], "recording_id": s["recording_id"],
        "recording_root_id": root_id,
        "phrase_id": rec["phrase_id"] if rec else None,
        "src_start": s["src_start"], "src_end": s["src_end"],
        "out_start": s["out_start"], "out_end": seg_out_end(s),
        "deprecated": dep, "deprecate_reason": reason,
    }


# ------------------------------------------------ 初稿创建与查询

def parse_initial_segments(pid, raw):
    if not isinstance(raw, list) or not raw:
        raise ApiError(422, "invalid_segments", "segments 须为非空数组（初稿片段）")
    if len(raw) > MAX_CUT_SEGMENTS:
        raise ApiError(422, "invalid_segments", f"单稿片段数超过上限 {MAX_CUT_SEGMENTS}")
    out = []
    for i, s in enumerate(raw):
        if not isinstance(s, dict):
            raise ApiError(422, "invalid_segments", f"segments[{i}] 须为对象")
        track = pick_field(s, ("track", "voice_track", "track_name", "part"))
        if not isinstance(track, str) or not TRACK_RE.match(track.strip()):
            raise ApiError(422, "invalid_track",
                           f"segments[{i}].track 须为 1..64 位非空声轨名")
        rid = as_recording_id(pick_field(
            s, ("recording_id", "rec_id", "recording", "recording_ref")))
        if not is_int(rid) or rid <= 0:
            raise ApiError(422, "invalid_recording_id",
                           f"segments[{i}].recording_id 须为正整数实录编号")
        rec = q1("SELECT * FROM recordings WHERE id=? AND project=?", (rid, pid))
        if not rec:
            raise ApiError(404, "recording_not_found",
                           f"实录 {rid} 不存在或不属于项目 {pid}")
        lo, hi = range_from_field(s)
        if not is_int(lo) or not is_int(hi) or hi <= lo:
            raise ApiError(422, "invalid_source_range",
                           f"segments[{i}] 源拍须为整数且 src_end>src_start")
        ps, pe = recording_phrase_bounds(pid, dict(rec))
        if ps is None:
            raise ApiError(409, "recording_phrase_missing",
                           f"实录 {rid} 登记的节拍版本缺少句 {rec['phrase_id']} 的区间")
        if not (lo >= ps and hi <= pe):
            raise ApiError(422, "source_outside_phrase",
                           f"片段[{i}] 源拍 [{lo},{hi}) 须落在实录 {rid} 原句拍 "
                           f"[{ps},{pe}) 内（含起不含止）",
                           index=i, recording_id=rid, phrase_beats=[ps, pe],
                           source_range=[lo, hi])
        out0 = pick_field(s, ("out_start", "output_start", "film_start",
                              "out_beat", "out"))
        if not is_int(out0) or out0 < 0:
            raise ApiError(422, "invalid_out_start",
                           f"segments[{i}].out_start 须为非负整数成片起拍")
        out.append({"track": track.strip(), "recording_id": rid,
                    "src_start": lo, "src_end": hi, "out_start": out0})
    return out


def create_cutlist(h, pid, body, params):
    must_project(pid)
    body = must_dict(body)
    cid = body.get("cutlist_id") or ("cl-" + uuid.uuid4().hex[:10])
    if not isinstance(cid, str) or not CUT_ID_RE.match(cid):
        raise ApiError(422, "invalid_cutlist_id",
                       "cutlist_id 仅限字母数字 _ -，长度 1..64")
    if q1("SELECT 1 FROM cutlists WHERE id=?", (cid,)):
        raise ApiError(409, "cutlist_exists", f"剪辑单 {cid} 已存在")
    name = body.get("name", "")
    if not isinstance(name, str):
        raise ApiError(422, "invalid_name", "name 须为字符串")
    segs = parse_initial_segments(pid, body.get("segments"))
    overlaps = find_track_overlaps(segs)
    if overlaps:
        raise ApiError(409, "track_overlap",
                       "初稿同一声轨存在成片重叠，须先调整", conflicts=overlaps)
    with txn():
        seq = next_seq(pid)
        DB.execute("INSERT INTO cutlists(id,project,name,current_draft_id,seq,created_at) "
                   "VALUES(?,?,?,?,?,?)", (cid, pid, name, None, seq, now_iso()))
        cur = DB.execute(
            "INSERT INTO cut_drafts(cutlist_id,revision,base_draft_id,kind,seq,created_at) "
            "VALUES(?,1,NULL,'initial',?,?)", (cid, seq, now_iso()))
        did = cur.lastrowid
        for no, s in enumerate(segs, 1):
            DB.execute(
                "INSERT INTO cut_segments(draft_id,seg_no,track,recording_id,"
                "src_start,src_end,out_start,anchor_draft_id,anchor_seg_id,"
                "anchor_lo,anchor_hi) VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,NULL)",
                (did, no, s["track"], s["recording_id"], s["src_start"],
                 s["src_end"], s["out_start"]))
        DB.execute("UPDATE cutlists SET current_draft_id=? WHERE id=?", (did, cid))
        log_op(pid, seq, "cutlist_create",
               {"cutlist_id": cid, "name": name, "revision": 1, "segments": len(segs)})
    send_json(h, 201, {"project": pid, "cutlist_id": cid, "name": name, "seq": seq,
                       "current_draft_id": did, "draft": draft_payload(pid, did)})


def list_cutlists(h, pid, body, params):
    must_project(pid)
    rows = q("SELECT * FROM cutlists WHERE project=? ORDER BY seq", (pid,))
    items = []
    for r in rows:
        rev = q1("SELECT revision FROM cut_drafts WHERE id=?", (r["current_draft_id"],))
        cnt = q1("SELECT COUNT(*) c FROM cut_segments WHERE draft_id=?",
                 (r["current_draft_id"],))["c"] if r["current_draft_id"] else 0
        issues = q1("SELECT COUNT(*) c FROM cut_issues WHERE cutlist_id=?", (r["id"],))["c"]
        items.append({"cutlist_id": r["id"], "name": r["name"],
                      "current_draft_id": r["current_draft_id"],
                      "current_revision": rev["revision"] if rev else None,
                      "segments": cnt, "issues": issues, "created_at": r["created_at"]})
    send_json(h, 200, {"project": pid, "cutlists": items})


def get_cutlist(h, pid, cid, body, params):
    must_project(pid)
    cl = must_cutlist(pid, cid)
    payload = draft_payload(pid, cl["current_draft_id"]) if cl["current_draft_id"] else None
    issues = q("SELECT issue_no,draft_id,seq,created_at FROM cut_issues "
               "WHERE cutlist_id=? ORDER BY seq", (cid,))
    send_json(h, 200, {"project": pid, "cutlist_id": cid, "name": cl["name"],
                       "current_draft_id": cl["current_draft_id"],
                       "created_at": cl["created_at"], "draft": payload,
                       "issues": [dict(r) for r in issues]})


def list_cut_drafts(h, pid, cid, body, params):
    must_project(pid)
    must_cutlist(pid, cid)
    rows = q("SELECT * FROM cut_drafts WHERE cutlist_id=? ORDER BY revision", (cid,))
    items = []
    for r in rows:
        cnt = q1("SELECT COUNT(*) c FROM cut_segments WHERE draft_id=?", (r["id"],))["c"]
        items.append({"draft_id": r["id"], "revision": r["revision"], "kind": r["kind"],
                      "base_draft_id": r["base_draft_id"], "segments": cnt,
                      "seq": r["seq"], "created_at": r["created_at"]})
    send_json(h, 200, {"project": pid, "cutlist_id": cid, "drafts": items})


def get_cut_draft(h, pid, cid, did, body, params):
    must_project(pid)
    must_cutlist(pid, cid)
    try:
        draft_id = int(did)
    except ValueError:
        raise ApiError(404, "draft_not_found", f"稿编号 {did} 不存在")
    d = q1("SELECT * FROM cut_drafts WHERE id=? AND cutlist_id=?", (draft_id, cid))
    if not d:
        raise ApiError(404, "draft_not_found", f"剪辑单 {cid} 没有稿 {draft_id}")
    send_json(h, 200, draft_payload(pid, draft_id))


# ------------------------------------------------ 提交改动与三方合稿

def parse_submit_changes(pid, body, base_segs):
    raw = body.get("changes")
    if not isinstance(raw, list) or not raw:
        raise ApiError(422, "invalid_changes", "changes 须为非空数组（每次提交至少一个区间改动）")
    if len(raw) > MAX_CUT_CHANGES:
        raise ApiError(422, "invalid_changes", f"单次改动数超过上限 {MAX_CUT_CHANGES}")
    by_no = {s["seg_no"]: s for s in base_segs}
    base_rec_map = load_rec_map(pid, [s["recording_id"] for s in base_segs])
    parsed = []
    for i, ch in enumerate(raw):
        if not isinstance(ch, dict):
            raise ApiError(422, "invalid_changes", f"changes[{i}] 须为对象")
        no = pick_field(ch, ("seg_no", "segment_no", "seg", "segment",
                             "number", "no", "index"))
        if not is_int(no) or no < 1:
            raise ApiError(422, "invalid_seg_no",
                           f"changes[{i}].seg_no 须为正整数（出发稿片段编号）")
        seg = by_no.get(no)
        if seg is None:
            raise ApiError(404, "segment_not_found",
                           f"出发稿中没有片段编号 {no}", seg_no=no)
        lo, hi = range_from_field(ch)
        if not is_int(lo) or not is_int(hi) or hi <= lo:
            raise ApiError(422, "invalid_range",
                           f"changes[{i}] 源拍段须为整数且 src_end>src_start")
        if lo < seg["src_start"] or hi > seg["src_end"]:
            raise ApiError(422, "range_outside_segment",
                           f"改动范围 [{lo},{hi}) 超出片段 #{no} 的源拍段 "
                           f"[{seg['src_start']},{seg['src_end']})",
                           seg_no=no, segment_source=[seg["src_start"], seg["src_end"]],
                           range=[lo, hi])
        delete = pick_field(ch, ("delete", "removed", "remove"), False)
        if not isinstance(delete, bool):
            raise ApiError(422, "invalid_delete", f"changes[{i}].delete 须为布尔值")
        move = None
        out0 = pick_field(ch, ("out_start", "new_out_start", "to_out_start",
                                "output_start", "film_start", "out_beat", "out"))
        if out0 is not None:
            if not is_int(out0) or out0 < 0:
                raise ApiError(422, "invalid_out_start",
                               f"changes[{i}].out_start 须为非负整数")
            move = out0
        swap = None
        rid_raw = pick_field(ch, ("recording_id", "new_recording_id", "rec_id",
                                  "recording", "recording_ref"))
        if rid_raw is not None:
            rid = as_recording_id(rid_raw)
            if not is_int(rid) or rid <= 0:
                raise ApiError(422, "invalid_recording_id",
                               f"changes[{i}].recording_id 须为正整数")
            rec = q1("SELECT * FROM recordings WHERE id=? AND project=?", (rid, pid))
            if not rec:
                raise ApiError(404, "recording_not_found",
                               f"替换实录 {rid} 不存在或不属于项目 {pid}")
            base_rec = base_rec_map.get(seg["recording_id"])
            phrase_id = base_rec["phrase_id"] if base_rec else None
            if rec["phrase_id"] != phrase_id:
                raise ApiError(422, "wrong_phrase_recording",
                               f"换录音须选同一句（{phrase_id}）的实录；"
                               f"所选实录 {rid} 属于句 {rec['phrase_id']}",
                               required_phrase_id=phrase_id,
                               recording_phrase_id=rec["phrase_id"])
            ps, pe = recording_phrase_bounds(pid, dict(rec))
            if ps is None or not (lo >= ps and hi <= pe):
                raise ApiError(422, "swap_range_not_covered",
                               f"替换实录 {rid} 原句拍 [{ps},{pe}) 未覆盖"
                               f"原来的取用拍段 [{lo},{hi})",
                               recording_id=rid, phrase_beats=[ps, pe],
                               source_range=[lo, hi])
            swap = rid
        if delete and (move is not None or swap is not None):
            raise ApiError(422, "delete_exclusive",
                           f"changes[{i}] 删除区间不能同时指定 out_start/recording_id")
        if not delete and move is None and swap is None:
            raise ApiError(422, "empty_change",
                           f"changes[{i}] 须指定 delete、out_start、recording_id 中至少一项")
        parsed.append({"seg_no": no, "lo": lo, "hi": hi, "delete": delete,
                       "out_start": move, "recording_id": swap})
    # 同一次提交对同一片段的范围须互不重叠（半开区间）
    groups = {}
    for c in parsed:
        groups.setdefault(c["seg_no"], []).append(c)
    overlaps = []
    for no, lst in groups.items():
        lst.sort(key=lambda c: (c["lo"], c["hi"]))
        for a, b in zip(lst, lst[1:]):
            if a["lo"] < b["hi"] and b["lo"] < a["hi"]:
                overlaps.append({"seg_no": no, "range_a": [a["lo"], a["hi"]],
                                 "range_b": [b["lo"], b["hi"]]})
    if overlaps:
        raise ApiError(422, "overlapping_changes",
                       "同一次提交对同一片段的改动范围须互不重叠",
                       overlapping_ranges=overlaps)
    return parsed


def incoming_atom_state(seg, x, y, seg_changes, base_d):
    """提交方（出发稿上的本批改动）对精细原子 [x,y) 的最后保留内容；None=删除。"""
    covered = [c for c in seg_changes if c["lo"] <= x and y <= c["hi"]]
    if not covered:
        return dict(base_d)
    c = covered[0]
    if c["delete"]:
        return None
    off = x - c["lo"]
    out = c["out_start"] + off if c["out_start"] is not None else base_d["out_start"]
    rec = c["recording_id"] if c["recording_id"] is not None else seg["recording_id"]
    return {"track": seg["track"], "recording_id": rec,
            "src_lo": x, "src_hi": y, "out_start": out}


def current_atom_state(x, y, projection):
    """当前稿经谱系投影到出发稿坐标后，对原子 [x,y) 的保留内容；None=当前稿已无此段。"""
    for p in projection:
        if p["lo"] <= x and y <= p["hi"]:
            out = p["out_start"] + (x - p["src_lo"])
            return {"track": p["track"], "recording_id": p["recording_id"],
                    "src_lo": x, "src_hi": y, "out_start": out}
    return None


def project_current_onto_base(current_draft_id, base_draft_id):
    """
    把当前稿的每个片段沿谱系链投影到出发稿 D0 的源拍坐标。
    源拍数值在切分/移动/换录中保持不变（换录仅要求新实录覆盖同拍段），
    故后代片段自身的 src 区间即其在 D0 坐标系中的区间；谱系用于定位 D0 片段编号。
    返回 {D0 片段 row id: [{lo,hi,src_lo,src_hi,out_start,track,recording_id}]}。
    """
    if current_draft_id == base_draft_id:
        view = {}
        for s in load_cut_segments(base_draft_id):
            view.setdefault(s["id"], []).append({
                "lo": s["src_start"], "hi": s["src_end"],
                "src_lo": s["src_start"], "src_hi": s["src_end"],
                "out_start": s["out_start"], "track": s["track"],
                "recording_id": s["recording_id"]})
        return view
    view = {}
    for p in load_cut_segments(current_draft_id):
        target_seg_id = None
        cur = p
        guard = 0
        while cur is not None and guard < 100000:
            guard += 1
            if cur.get("anchor_draft_id") == base_draft_id:
                target_seg_id = cur.get("anchor_seg_id")
                break
            ad, asid = cur.get("anchor_draft_id"), cur.get("anchor_seg_id")
            if ad is None or asid is None:
                break
            cur = load_cut_segment_row(asid)
        if target_seg_id is None:
            # 谱系不经过出发稿（并非两位剪辑员同稿分头修片的情形）；
            # 该当前片段无法按出发稿小段对齐，合稿时按“当前稿未覆盖此原子”处理会
            # 误判，故直接交由上层以冲突/校验暴露；此处跳过并在合并中保留提交方结果。
            continue
        view.setdefault(target_seg_id, []).append({
            "lo": p["src_start"], "hi": p["src_end"],
            "src_lo": p["src_start"], "src_hi": p["src_end"],
            "out_start": p["out_start"], "track": p["track"],
            "recording_id": p["recording_id"]})
    for lst in view.values():
        lst.sort(key=lambda e: (e["lo"], e["hi"]))
    return view


def state_summary(state, rec_map):
    if state is None:
        return {"retained": False, "deleted": True}
    rec = rec_map.get(state["recording_id"])
    return {"retained": True, "track": state["track"],
            "recording_id": state["recording_id"],
            "recording_root_id": rec_root_id(rec) if rec else state["recording_id"],
            "source_range": [state["src_lo"], state["src_hi"]],
            "out_start": state["out_start"],
            "out_end": state["out_start"] + state["src_hi"] - state["src_lo"]}


def reconcile_atom(seg, x, y, base_d, b_state, c_state, rec_map):
    """
    合并一个出发稿源拍原子。返回 (merged_or_None, conflict_or_None, tag)。
    tag: deleted / base_kept / from_incoming / from_current / same_value / dimensions_composed
    """
    b_del = b_state is None
    c_del = c_state is None
    if b_del and c_del:
        return None, None, "deleted"
    if b_del != c_del:
        side = "incoming" if b_del else "current"
        conflict = {
            "type": "merge_conflict", "kind": "delete_vs_modify",
            "base_seg_no": seg["seg_no"], "track": seg["track"],
            "src_start": x, "src_end": y, "source_range": [x, y],
            "deleted_side": side,
            "incoming": state_summary(b_state, rec_map),
            "current": state_summary(c_state, rec_map),
            "message": f"出发稿片段 #{seg['seg_no']} 源拍 [{x},{y})："
                       f"{'提交方删除而当前稿保留/修改' if b_del else '当前稿已删除而提交方修改'}，"
                       f"一边删除另一边修改，无法自动合稿",
        }
        return None, conflict, None

    base_key = rec_root_id(rec_map[base_d["recording_id"]]) if base_d["recording_id"] in rec_map \
        else base_d["recording_id"]
    b_key = rec_root_id(rec_map[b_state["recording_id"]]) if b_state["recording_id"] in rec_map \
        else b_state["recording_id"]
    c_key = rec_root_id(rec_map[c_state["recording_id"]]) if c_state["recording_id"] in rec_map \
        else c_state["recording_id"]
    b_rec_ch = b_key != base_key
    c_rec_ch = c_key != base_key
    if b_rec_ch and c_rec_ch and b_key != c_key:
        conflict = {
            "type": "merge_conflict", "kind": "recording_conflict",
            "base_seg_no": seg["seg_no"], "track": seg["track"],
            "src_start": x, "src_end": y, "source_range": [x, y],
            "item": "recording",
            "incoming": state_summary(b_state, rec_map),
            "current": state_summary(c_state, rec_map),
            "message": f"出发稿片段 #{seg['seg_no']} 源拍 [{x},{y})：双方都换了实录但结果不同"
                       f"（提交方根录音 {b_key}，当前稿根录音 {c_key}）",
        }
        return None, conflict, None

    b_mv = b_state["out_start"] != base_d["out_start"]
    c_mv = c_state["out_start"] != base_d["out_start"]
    if b_mv and c_mv and b_state["out_start"] != c_state["out_start"]:
        conflict = {
            "type": "merge_conflict", "kind": "move_conflict",
            "base_seg_no": seg["seg_no"], "track": seg["track"],
            "src_start": x, "src_end": y, "source_range": [x, y],
            "item": "out_start",
            "incoming": state_summary(b_state, rec_map),
            "current": state_summary(c_state, rec_map),
            "message": f"出发稿片段 #{seg['seg_no']} 源拍 [{x},{y})：双方都移动了成片起拍"
                       f"但结果不同（提交方 {b_state['out_start']}，当前稿 {c_state['out_start']}）",
        }
        return None, conflict, None

    # 录音维度取值：只一方改 -> 取该方；双方同根 -> 同一值采纳一次（取提交方具体编号）
    if b_rec_ch and c_rec_ch:
        rec_id = b_state["recording_id"]
        rec_dim = "same"
    elif b_rec_ch:
        rec_id = b_state["recording_id"]
        rec_dim = "b"
    elif c_rec_ch:
        rec_id = c_state["recording_id"]
        rec_dim = "c"
    else:
        rec_id = base_d["recording_id"]
        rec_dim = "base"
    # 移动维度取值
    if b_mv and c_mv:
        out = b_state["out_start"]          # 相等（不等已在上面报冲突）
        move_dim = "same"
    elif b_mv:
        out = b_state["out_start"]
        move_dim = "b"
    elif c_mv:
        out = c_state["out_start"]
        move_dim = "c"
    else:
        out = base_d["out_start"]
        move_dim = "base"

    merged = {"track": seg["track"], "recording_id": rec_id,
              "src_lo": x, "src_hi": y, "out_start": out,
              "_dim": {"rec": rec_dim, "move": move_dim}}

    sides = set()
    for d in (rec_dim, move_dim):
        if d == "b":
            sides.add("b")
        elif d == "c":
            sides.add("c")
        elif d == "same":
            sides.add("b")
            sides.add("c")
    if not sides:
        tag = "base_kept"
    elif sides == {"b"}:
        tag = "from_incoming"
    elif sides == {"c"}:
        tag = "from_current"
    elif rec_dim == "same" and move_dim == "same":
        tag = "same_value"
    else:
        tag = "dimensions_composed"
    return merged, None, tag


def coalesce_atoms(atoms):
    """把同一出发稿片段内相邻且可线性拼接的原子合并回一个片段；None 为删除空档。"""
    out = []
    for p in atoms:
        if p is None:
            out.append(None)
            continue
        if out and out[-1] is not None:
            q = out[-1]
            if (q["track"] == p["track"] and q["recording_id"] == p["recording_id"]
                    and q["src_hi"] == p["src_lo"]
                    and q["out_start"] + (q["src_hi"] - q["src_lo"]) == p["out_start"]):
                q["src_hi"] = p["src_hi"]
                q.pop("_dim", None)
                continue
        q = dict(p)
        q.pop("_dim", None)
        out.append(q)
    return [p for p in out if p is not None]


def apply_cut_changes(base_draft_id, base_segs, changes):
    """出发稿即当前稿时的直接应用：按改动区间切分，段外保持原位，删除留空档。"""
    by_seg = {}
    for c in changes:
        by_seg.setdefault(c["seg_no"], []).append(c)
    pieces = []
    for S in base_segs:
        s_changes = by_seg.get(S["seg_no"], [])
        cuts = {S["src_start"], S["src_end"]}
        for c in s_changes:
            cuts.add(c["lo"])
            cuts.add(c["hi"])
        pts = sorted(cuts)
        atoms = []
        for x, y in zip(pts, pts[1:]):
            if y <= x:
                continue
            base_d = piece_from_base(S, x, y)
            atoms.append(incoming_atom_state(S, x, y, s_changes, base_d))  # None=删除
        for p in coalesce_atoms(atoms):
            p["anchor_draft_id"] = base_draft_id
            p["anchor_seg_id"] = S["id"]
            p["anchor_lo"] = p["src_lo"]
            p["anchor_hi"] = p["src_hi"]
            pieces.append(p)
    return pieces


def merge_cut_drafts(pid, cid, base_draft, base_segs, changes, current_draft_id):
    """
    三方合稿纯计算：D0=出发稿，C=当前稿，B=本批改动作用于 D0。
    返回 (pieces, report, conflicts)；conflicts 非空时调用方不得落库。
    """
    d0_id = base_draft["id"]
    by_seg = {}
    for c in changes:
        by_seg.setdefault(c["seg_no"], []).append(c)
    view = project_current_onto_base(current_draft_id, d0_id)
    rec_ids = {s["recording_id"] for s in base_segs}
    for c in changes:
        if c["recording_id"] is not None:
            rec_ids.add(c["recording_id"])
    for lst in view.values():
        for e in lst:
            rec_ids.add(e["recording_id"])
    rec_map = load_rec_map(pid, rec_ids)

    conflicts, pieces = [], []
    report = {"atoms": 0, "deleted": 0, "base_kept": 0, "from_incoming": 0,
              "from_current": 0, "same_value": 0, "dimensions_composed": 0}
    composed = []
    for S in base_segs:
        s_changes = by_seg.get(S["seg_no"], [])
        cuts = {S["src_start"], S["src_end"]}
        for c in s_changes:
            cuts.add(c["lo"])
            cuts.add(c["hi"])
        for e in view.get(S["id"], []):
            cuts.add(e["lo"])
            cuts.add(e["hi"])
        pts = sorted(cuts)
        atom_results = []
        for x, y in zip(pts, pts[1:]):
            if y <= x:
                continue
            report["atoms"] += 1
            base_d = piece_from_base(S, x, y)
            b_state = incoming_atom_state(S, x, y, s_changes, base_d)
            c_state = current_atom_state(x, y, view.get(S["id"], []))
            merged, conflict, tag = reconcile_atom(
                S, x, y, base_d, b_state, c_state, rec_map)
            if conflict is not None:
                conflicts.append(conflict)
                continue
            atom_results.append(merged)
            if tag in report:
                report[tag] += 1
            dim = (merged or {}).get("_dim", {})
            if tag == "dimensions_composed" and {dim.get("rec"), dim.get("move")} == {"b", "c"}:
                composed.append({
                    "base_seg_no": S["seg_no"], "source_range": [x, y],
                    "recording_from": "incoming" if dim["rec"] == "b" else "current",
                    "move_from": "incoming" if dim["move"] == "b" else "current",
                    "merged_recording_id": merged["recording_id"],
                    "merged_out_start": merged["out_start"]})
        for p in coalesce_atoms(atom_results):
            p["anchor_draft_id"] = d0_id
            p["anchor_seg_id"] = S["id"]
            p["anchor_lo"] = p["src_lo"]
            p["anchor_hi"] = p["src_hi"]
            pieces.append(p)
    report["composed_cross_dimension"] = composed
    return pieces, report, conflicts


def submit_cut_edits(h, pid, cid, body, params):
    must_project(pid)
    cl = must_cutlist(pid, cid)
    body = must_dict(body)
    key = body.get("submit_key")
    if key is not None:
        if not isinstance(key, str) or not KEY_RE.match(key):
            raise ApiError(422, "invalid_submit_key",
                           "submit_key 须为 1..128 位字母数字 _ . : -")
        old = q1("SELECT response FROM cut_submit_receipts WHERE cutlist_id=? AND key=?",
                 (cid, key))
        if old:
            resp = json.loads(old["response"])
            resp["duplicate"] = True
            send_json(h, 200, resp)
            return
    base_id = pick_field(body, ("base_draft_id", "base", "from_draft_id", "draft_id"))
    base_rev = pick_field(body, ("base_revision", "from_revision", "base_rev"))
    if base_id is None and base_rev is None:
        base_draft = load_cut_draft(cl["current_draft_id"])
    elif base_id is not None:
        if not is_int(base_id):
            raise ApiError(422, "invalid_base_draft", "base_draft_id 须为整数稿编号")
        base_draft = q1("SELECT * FROM cut_drafts WHERE id=? AND cutlist_id=?",
                        (base_id, cid))
        if not base_draft:
            raise ApiError(404, "draft_not_found",
                           f"剪辑单 {cid} 没有出发稿 {base_id}")
    else:
        if not is_int(base_rev) or base_rev < 1:
            raise ApiError(422, "invalid_base_revision", "base_revision 须为正整数稿次")
        base_draft = q1("SELECT * FROM cut_drafts WHERE cutlist_id=? AND revision=?",
                        (cid, base_rev))
        if not base_draft:
            raise ApiError(404, "draft_not_found",
                           f"剪辑单 {cid} 没有第 {base_rev} 稿")
    base_segs = load_cut_segments(base_draft["id"])
    changes = parse_submit_changes(pid, body, base_segs)
    editor = body.get("editor", "")
    if editor is not None and not isinstance(editor, str):
        raise ApiError(422, "invalid_editor", "editor 须为字符串")
    current_id = cl["current_draft_id"]
    mode = "apply" if base_draft["id"] == current_id else "merge"
    if mode == "apply":
        pieces = apply_cut_changes(base_draft["id"], base_segs, changes)
        report = {"mode": "apply", "change_ranges": len(changes), "segments": len(pieces)}
    else:
        pieces, report, conflicts = merge_cut_drafts(
            pid, cid, dict(base_draft), base_segs, changes, current_id)
        if conflicts:
            raise ApiError(409, "merge_conflict",
                           "合稿冲突：双方对出发稿同一拍段的最后保留内容不一致，"
                           "本批提交未生成新稿，原稿照旧", conflicts=conflicts)
    for i, p in enumerate(pieces, 1):
        p["seg_no"] = i
    overlap_conflicts = find_track_overlaps(pieces)
    if overlap_conflicts:
        raise ApiError(409, "track_overlap",
                       "合并后的稿件在同一声轨上出现成片重叠，本批提交未生成新稿",
                       conflicts=overlap_conflicts)
    with txn():
        seq = next_seq(pid)
        rev = q1("SELECT COALESCE(MAX(revision),0)+1 r FROM cut_drafts "
                 "WHERE cutlist_id=?", (cid,))["r"]
        kind = "cut_edit" if mode == "apply" else "cut_merge"
        cur = DB.execute(
            "INSERT INTO cut_drafts(cutlist_id,revision,base_draft_id,kind,seq,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (cid, rev, base_draft["id"], kind, seq, now_iso()))
        did = cur.lastrowid
        for no, p in enumerate(pieces, 1):
            DB.execute(
                "INSERT INTO cut_segments(draft_id,seg_no,track,recording_id,"
                "src_start,src_end,out_start,anchor_draft_id,anchor_seg_id,"
                "anchor_lo,anchor_hi) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (did, no, p["track"], p["recording_id"], p["src_lo"], p["src_hi"],
                 p["out_start"], p["anchor_draft_id"], p["anchor_seg_id"],
                 p["anchor_lo"], p["anchor_hi"]))
        DB.execute("UPDATE cutlists SET current_draft_id=? WHERE id=?", (did, cid))
        payload = draft_payload(pid, did)
        resp = {"project": pid, "cutlist_id": cid, "seq": seq, "mode": mode,
                "editor": editor or "", "base_draft_id": base_draft["id"],
                "draft_id": did, "revision": rev, "merge_report": report,
                "draft": payload}
        if key is not None:
            DB.execute("INSERT INTO cut_submit_receipts(project,cutlist_id,key,"
                        "draft_id,response,seq,created_at) VALUES(?,?,?,?,?,?,?)",
                        (pid, cid, key, did, jdump(resp), seq, now_iso()))
        log_op(pid, seq, "cut_submit", {
            "cutlist_id": cid, "draft_id": did, "revision": rev, "mode": mode,
            "base_draft_id": base_draft["id"], "editor": editor or "",
            "changes": [{"seg_no": c["seg_no"], "source_range": [c["lo"], c["hi"]],
                         "delete": c["delete"], "out_start": c["out_start"],
                         "recording_id": c["recording_id"]} for c in changes],
            "merge_report": report, "segments": len(pieces)})
    send_json(h, 201, resp)


# ------------------------------------------------ 签发与领取

def sign_cutlist(h, pid, cid, body, params):
    must_project(pid)
    cl = must_cutlist(pid, cid)
    body = must_dict(body)
    issue_no = pick_field(body, ("issue_no", "issue_id", "release_no",
                                 "issue_number", "number", "issue"))
    if issue_no is not None and (not isinstance(issue_no, str) or not ISSUE_NO_RE.match(issue_no)):
        raise ApiError(422, "invalid_issue_no",
                       "issue_no 须为 1..128 位字母数字 _ . : -")
    note = body.get("note", "")
    if not isinstance(note, str):
        raise ApiError(422, "invalid_note", "note 须为字符串")
    cur_id = cl["current_draft_id"]
    if issue_no is not None:
        old = q1("SELECT * FROM cut_issues WHERE issue_no=?", (issue_no,))
        if old:
            if old["project"] != pid or old["cutlist_id"] != cid:
                raise ApiError(409, "issue_number_taken",
                               f"签发编号 {issue_no} 已属于其他剪辑单/项目")
            if old["draft_id"] == cur_id:
                resp = json.loads(old["receipt"])
                resp["duplicate"] = True
                send_json(h, 200, resp)
                return
            bound = load_cut_draft(old["draft_id"])
            cur = load_cut_draft(cur_id)
            raise ApiError(409, "issue_number_reused",
                           f"签发编号 {issue_no} 固定对应剪辑单 {cid} 的第 "
                           f"{bound['revision']} 稿（draft_id={old['draft_id']}）；"
                           f"当前已是第 {cur['revision']} 稿（draft_id={cur_id}），"
                           f"换稿请求拒绝，请使用新编号签发",
                           issue_no=issue_no, bound_draft_id=old["draft_id"],
                           bound_revision=bound["revision"],
                           current_draft_id=cur_id, current_revision=cur["revision"])
    draft = load_cut_draft(cur_id)
    segs = load_cut_segments(cur_id)
    if not segs:
        raise ApiError(409, "empty_cutlist",
                       "当前稿没有任何仍有内容的片段，不能签发")
    overlaps = find_track_overlaps(segs)
    if overlaps:
        raise ApiError(409, "track_overlap",
                       "当前稿存在同轨重叠，不能签发", conflicts=overlaps)
    affected = [affected_segment_view(s, pid) for s in segs
                if recording_deprecated_state(pid, s["recording_id"])[0]]
    if affected:
        raise ApiError(409, "issue_recordings_deprecated",
                       "当前稿所用实录存在已弃用（含节拍改版复用的同根实录），"
                       "只能签发所用实录都未弃用的完整剪辑单；请替换或删除失效片段",
                       affected_segments=affected)
    if issue_no is None:
        issue_no = "ISS-" + uuid.uuid4().hex[:12].upper()
        while q1("SELECT 1 FROM cut_issues WHERE issue_no=?", (issue_no,)):
            issue_no = "ISS-" + uuid.uuid4().hex[:12].upper()
    payload = draft_payload(pid, cur_id)
    content_hash = hashlib.sha256(jdump([
        [s["seg_no"], s["track"], s["recording_id"], s["src_start"],
         s["src_end"], s["out_start"]] for s in segs]).encode("utf-8")).hexdigest()
    issued_at = now_iso()
    receipt = {"issue_no": issue_no, "project": pid, "cutlist_id": cid,
               "draft_id": cur_id, "revision": draft["revision"],
               "content_hash": content_hash, "note": note,
               "segments_count": len(segs), "issued_at": issued_at,
               "draft": payload}
    with txn():
        seq = next_seq(pid)
        receipt["seq"] = seq
        DB.execute("INSERT INTO cut_issues(issue_no,project,cutlist_id,draft_id,"
                    "content_hash,receipt,seq,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (issue_no, pid, cid, cur_id, content_hash, jdump(receipt),
                     seq, issued_at))
        log_op(pid, seq, "cut_sign", {"issue_no": issue_no, "cutlist_id": cid,
                                      "draft_id": cur_id, "revision": draft["revision"],
                                      "segments": len(segs), "note": note})
    send_json(h, 201, receipt)


def list_cut_issues(h, pid, cid, body, params):
    must_project(pid)
    must_cutlist(pid, cid)
    rows = q("SELECT issue_no,draft_id,content_hash,seq,created_at FROM cut_issues "
             "WHERE project=? AND cutlist_id=? ORDER BY seq", (pid, cid))
    items = []
    for r in rows:
        d = q1("SELECT revision FROM cut_drafts WHERE id=?", (r["draft_id"],))
        items.append({"issue_no": r["issue_no"], "draft_id": r["draft_id"],
                      "revision": d["revision"] if d else None,
                      "content_hash": r["content_hash"], "seq": r["seq"],
                      "created_at": r["created_at"]})
    send_json(h, 200, {"project": pid, "cutlist_id": cid, "issues": items})


def get_issue(h, pid, issue_no, body, params):
    must_project(pid)
    r = q1("SELECT * FROM cut_issues WHERE issue_no=? AND project=?", (issue_no, pid))
    if not r:
        raise ApiError(404, "issue_not_found", f"签发编号 {issue_no} 不存在")
    send_json(h, 200, json.loads(r["receipt"]))


def do_release(h, row):
    """播出方凭编号领取：对冻结稿做实时弃用检查，整份通过或整份拒绝。"""
    issue_no = row["issue_no"]
    receipt = json.loads(row["receipt"])
    segs = load_cut_segments(row["draft_id"])
    affected = [affected_segment_view(s, row["project"]) for s in segs
                if recording_deprecated_state(row["project"], s["recording_id"])[0]]
    if affected:
        raise ApiError(409, "release_blocked",
                       f"签发单 {issue_no} 所用实录后来已被弃用（含经节拍改版复用的"
                       f"同一次实录），拒绝整份领取；受影响片段如下",
                       issue_no=issue_no, affected_segments=affected)
    send_json(h, 200, {
        "issue_no": issue_no, "project": row["project"], "cutlist_id": row["cutlist_id"],
        "draft_id": row["draft_id"], "revision": receipt.get("revision"),
        "content_hash": row["content_hash"], "issued_at": row["created_at"],
        "status": "releasable", "segments": receipt["draft"]["segments"]})


def release_issue_scoped(h, pid, issue_no, body, params):
    must_project(pid)
    r = q1("SELECT * FROM cut_issues WHERE issue_no=? AND project=?", (issue_no, pid))
    if not r:
        raise ApiError(404, "issue_not_found", f"签发编号 {issue_no} 不存在")
    do_release(h, r)


def release_issue_global(h, issue_no, body, params):
    r = q1("SELECT * FROM cut_issues WHERE issue_no=?", (issue_no,))
    if not r:
        raise ApiError(404, "issue_not_found", f"签发编号 {issue_no} 不存在")
    do_release(h, r)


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
    # 剪辑单：初稿 / 历史稿 / 提交合稿 / 签发 / 签发记录 / 凭编号领取
    ("POST", r"^/projects/([^/]+)/cutlists$",               create_cutlist),
    ("GET",  r"^/projects/([^/]+)/cutlists$",             list_cutlists),
    ("GET",  r"^/projects/([^/]+)/cutlists/([^/]+)$",      get_cutlist),
    ("GET",  r"^/projects/([^/]+)/cutlists/([^/]+)/drafts$",
                                                            list_cut_drafts),
    ("GET",  r"^/projects/([^/]+)/cutlists/([^/]+)/drafts/([^/]+)$",
                                                            get_cut_draft),
    ("POST", r"^/projects/([^/]+)/cutlists/([^/]+)/submit$",
                                                            submit_cut_edits),
    ("POST", r"^/projects/([^/]+)/cutlists/([^/]+)/sign$",
                                                            sign_cutlist),
    ("GET",  r"^/projects/([^/]+)/cutlists/([^/]+)/issues$",
                                                            list_cut_issues),
    ("GET",  r"^/projects/([^/]+)/issues/([^/]+)$",        get_issue),
    ("GET",  r"^/projects/([^/]+)/issues/([^/]+)/release$",
                                                            release_issue_scoped),
    ("GET",  r"^/issues/([^/]+)/release$",                 release_issue_global),
    # 兼容别名路径（同一套处理函数与载荷）
    ("POST", r"^/projects/([^/]+)/editlists$",              create_cutlist),
    ("GET",  r"^/projects/([^/]+)/editlists$",             list_cutlists),
    ("GET",  r"^/projects/([^/]+)/editlists/([^/]+)$",    get_cutlist),
    ("GET",  r"^/projects/([^/]+)/editlists/([^/]+)/drafts$",
                                                            list_cut_drafts),
    ("GET",  r"^/projects/([^/]+)/editlists/([^/]+)/drafts/([^/]+)$",
                                                            get_cut_draft),
    ("POST", r"^/projects/([^/]+)/editlists/([^/]+)/submit$",
                                                            submit_cut_edits),
    ("POST", r"^/projects/([^/]+)/cutlists/([^/]+)/edits$",
                                                            submit_cut_edits),
    ("POST", r"^/projects/([^/]+)/editlists/([^/]+)/edits$",
                                                            submit_cut_edits),
    ("POST", r"^/projects/([^/]+)/editlists/([^/]+)/sign$",
                                                            sign_cutlist),
    ("GET",  r"^/projects/([^/]+)/editlists/([^/]+)/issues$",
                                                            list_cut_issues),
    ("GET",  r"^/projects/([^/]+)/releases/([^/]+)$",      release_issue_scoped),
    ("GET",  r"^/releases/([^/]+)$",                       release_issue_global),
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
