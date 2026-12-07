#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
剪辑单「两位剪辑员合稿 + 制作人签发 + 播出方领取」可复跑小样例。

只走 HTTP（与正式使用方式一致），自起服务、使用临时 SQLite：
  python3 demo_cutlist.py

剧情：
  1. 建项目、发布 v1 节拍稿，登记 s1/a1 实录；
  2. 节拍改版 v2（s1 句拍 0..8 -> 0..9，旧 s1 实录弃复用）后登记同句替补 s1-B；
     v3 规则不变 -> s1-B 产生同根复用副本（同一录音）；
  3. 建剪辑单初稿（3 个编号片段，含同一实录多次选用、不同声轨同拍）；
  4. 剪辑员甲基于初稿移动两个片段（切开一段、段外原位）；
  5. 剪辑员乙也基于同一初稿，把同一段的前半换成替补实录 s1-B；
     服务端三方合稿：甲挪的成片位置 + 乙选的替换实录兼得；
  6. 再提交一份互相冲突的移动 -> 409 merge_conflict，指出初稿片段与拍段，原稿不变；
  7. 一次直接编辑造成同轨重叠 -> 409 track_overlap，报成片冲突位置，不落新稿；
  8. 制作人按当前稿签发编号 CUT-ISSUE-001；同号重送同稿返回原回执；
  9. 播出方凭编号领取成功；随后又出一稿，同号换稿重签被拒绝；
 10. 录音师弃用 s1-B（级联节拍改版复用副本）-> 凭旧编号领取整份拒绝并列出受影响片段；
     历史签发回执仍可查询。
"""
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request

import choir_server as srv

PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"
PID = "cutchoir"


def call(method, path, body=None, note=""):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            code, payload = r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        code, payload = e.code, json.loads(e.read().decode("utf-8"))
    print(f"\n=== {note}\n{method} {path} -> {code}")
    txt = json.dumps(payload, ensure_ascii=False, indent=2)
    print(txt[:2200] + (" …(截断)" if len(txt) > 2200 else ""))
    return code, payload


def check(cond, msg):
    if not cond:
        raise AssertionError("样例自检失败：" + msg)
    print(f"  ✓ {msg}")


def seg_brief(draft):
    return [{"#": s["seg_no"], "track": s["track"], "rec": s["recording_id"],
             "root": s.get("recording_root_id"),
             "src": [s["src_start"], s["src_end"]],
             "out": [s["out_start"], s["out_end"]],
             "deprecated": s.get("recording_deprecated")}
            for s in draft["segments"]]


def main():
    db = os.path.join(tempfile.mkdtemp(prefix="choir_cut_demo_"), "cut_demo.db")
    httpd = srv.make_server(PORT, db)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        run()
    finally:
        httpd.shutdown()


def run():
    # 1) 项目 + v1 规则 + 实录
    code, _ = call("POST", "/projects", {"project_id": PID, "name": "校合唱团剪辑单"},
                   "1. 创建项目")
    check(code == 201, "项目创建")

    code, _ = call("POST", f"/projects/{PID}/rules", {
        "phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 8, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8, "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []}, "2. 发布节拍规则 v1（s1/a1 句拍均为 0..8）")
    check(code == 201, "规则 v1 发布")

    code, sa = call("POST", f"/projects/{PID}/recordings", {
        "phrase_id": "s1", "transposition": 0, "beat_version": 1, "receipt_key": "take-s1-A"},
        "3a. 登记 s1 实录 A（recording_id 记为 sa）")
    check(code == 201, "s1-A 登记")
    sa_id = sa["recording_id"]
    code, aa = call("POST", f"/projects/{PID}/recordings", {
        "phrase_id": "a1", "transposition": -3, "beat_version": 1, "receipt_key": "take-a1-A"},
        "3b. 登记 a1 实录 A")
    aa_id = aa["recording_id"]
    check(code == 201, "a1-A 登记")

    # 2) v2 改 s1 句拍 -> sa 不复用；登记同句替补 s1-B
    code, v2 = call("POST", f"/projects/{PID}/rules", {
        "phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 9, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8, "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []}, "4a. 发布 v2：s1 句拍改为 0..9（旧 s1-A 因 beats_changed 弃复用）")
    check([d["phrase_id"] for d in v2["dropped_recordings"]] == ["s1"], "s1-A 留在旧版可查")
    code, sb = call("POST", f"/projects/{PID}/recordings", {
        "phrase_id": "s1", "transposition": 0, "beat_version": 2, "receipt_key": "take-s1-B"},
        "4b. 登记同句替补实录 s1-B（句拍 0..9，可覆盖原取用拍段）")
    sb_id = sb["recording_id"]
    check(code == 201, "s1-B 登记")

    # v3 不变 -> s1-B 复用出同根副本
    code, v3 = call("POST", f"/projects/{PID}/rules", {
        "phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 9, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8, "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []}, "5. 发布 v3（节拍不变）：s1-B 产生复用副本（同一录音）")
    sb_copy = [c["recording_id"] for c in v3["carried_recordings"] if c["phrase_id"] == "s1"][0]
    check(sb_copy != sb_id, "复用副本有新编号但 root 相同（稍后弃用级联验证）")

    # 3) 初稿剪辑单
    code, cl = call("POST", f"/projects/{PID}/cutlists", {
        "cutlist_id": "cut-demo", "name": "校合唱团首演剪辑单",
        "segments": [
            {"track": "soprano", "recording_id": sa_id, "src_start": 0, "src_end": 8,
             "out_start": 0},
            {"track": "alto", "recording_id": aa_id, "src_start": 0, "src_end": 8,
             "out_start": 0},
            {"track": "soprano", "recording_id": sa_id, "src_start": 2, "src_end": 6,
             "out_start": 20},
        ]}, "6. 创建剪辑单初稿（#1 女高整句 / #2 女低同拍不同轨 / #3 同一实录再次选用）")
    check(code == 201, "初稿创建")
    d0 = cl["draft"]["draft_id"]
    print("初稿片段：", json.dumps(seg_brief(cl["draft"]), ensure_ascii=False))

    # 4) 剪辑员甲：基于初稿移动
    code, ra = call("POST", f"/projects/{PID}/cutlists/cut-demo/submit", {
        "base_draft_id": d0, "editor": "剪辑员甲",
        "changes": [
            {"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 10},
            {"seg_no": 3, "src_start": 2, "src_end": 6, "out_start": 30},
        ]}, "7. 甲提交：#1 前半 [0,4) 移到成片 10；#3 整段移到 30（#1 后半 [4,8) 原位不动）")
    check(code == 201 and ra["mode"] == "apply", "甲的改动生成完整新稿 rev2")
    d1 = ra["draft_id"]
    print("甲稿片段：", json.dumps(seg_brief(ra["draft"]), ensure_ascii=False))
    check(any(s["src_start"] == 4 and s["src_end"] == 8 and s["out_start"] == 4
              for s in ra["draft"]["segments"]), "切开后段外 [4,8) 保持原位（成片 4）")

    # 5) 剪辑员乙：同一初稿换实录 -> 合稿
    code, rb = call("POST", f"/projects/{PID}/cutlists/cut-demo/submit", {
        "base_draft_id": d0, "editor": "剪辑员乙",
        "changes": [
            {"seg_no": 1, "src_start": 0, "src_end": 4, "recording_id": sb_id},
        ]}, "8. 乙基于同一初稿提交：#1 前半 [0,4) 换用替补实录 s1-B")
    check(code == 201 and rb["mode"] == "merge", "乙的旧稿提交与当前稿三方合稿")
    d2 = rb["draft_id"]
    print("合稿片段：", json.dumps(seg_brief(rb["draft"]), ensure_ascii=False))
    print("合稿报告：", json.dumps(rb["merge_report"], ensure_ascii=False, indent=2))
    head = [s for s in rb["draft"]["segments"]
            if s["src_start"] == 0 and s["src_end"] == 4][0]
    check(head["recording_id"] == sb_id and head["out_start"] == 10,
          "合稿兼得：甲挪到的成片位置 10 + 乙选中的替换实录 s1-B")

    # 6) 冲突提交
    code, cf = call("POST", f"/projects/{PID}/cutlists/cut-demo/submit", {
        "base_draft_id": d0, "editor": "剪辑员丙",
        "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 50}]},
        "9. 丙基于初稿把同一拍段移到 50 -> 与合稿中乙/甲的结果冲突")
    check(code == 409 and cf["error"] == "merge_conflict", "合稿冲突 409")
    c0 = cf["conflicts"][0]
    check(c0["base_seg_no"] == 1 and c0["source_range"] == [0, 4]
          and c0["kind"] == "move_conflict", "冲突指明出发稿片段 #1 与拍段 [0,4)")
    code, drafts = call("GET", f"/projects/{PID}/cutlists/cut-demo/drafts",
                        None, "9b. 历次存稿（冲突未产生新稿，仍为 3 稿）")
    check(len(drafts["drafts"]) == 3, "失败提交原子回滚，稿数不变")

    # 7) 同轨重叠
    code, ov = call("POST", f"/projects/{PID}/cutlists/cut-demo/submit", {
        "base_draft_id": d2,
        "changes": [{"seg_no": 2, "src_start": 4, "src_end": 8, "out_start": 12}]},
        "10. 基于当前合稿把 #2（soprano [4,8)）移到 12 -> 与 #1 成片 [10,14) 重叠")
    check(code == 409 and ov["error"] == "track_overlap", "同轨重叠 409")
    check(ov["conflicts"][0]["position"] == [12, 14],
          f"报成片冲突位置 {ov['conflicts'][0]['position']}")

    # 8) 签发 + 幂等
    code, iss = call("POST", f"/projects/{PID}/cutlists/cut-demo/sign", {
        "issue_no": "CUT-ISSUE-001", "note": "首演正式签发"},
        "11. 制作人按当前稿（rev3 合稿）签发 CUT-ISSUE-001")
    check(code == 201 and iss["draft_id"] == d2, "签发编号固定对应 rev3")
    code, iss_dup = call("POST", f"/projects/{PID}/cutlists/cut-demo/sign", {
        "issue_no": "CUT-ISSUE-001"}, "12. 相同编号重送相同稿 -> 返回原回执")
    check(code == 200 and iss_dup.get("duplicate") is True
          and iss_dup["draft_id"] == d2, "同号同稿幂等")

    # 9) 领取成功 -> 换稿拒签
    code, rel = call("GET", f"/issues/CUT-ISSUE-001/release", None,
                     "13. 播出方凭编号领取（弃用前）-> 整份剪辑单")
    check(code == 200 and len(rel["segments"]) == 4, "领取到冻结的 4 片段稿")
    code, ed = call("POST", f"/projects/{PID}/cutlists/cut-demo/submit", {
        "base_draft_id": d2,
        "changes": [{"seg_no": 3, "src_start": 0, "src_end": 8, "delete": True}]},
        "14. 后续编辑：删除女低片段 #3 -> 新稿 rev4")
    check(code == 201 and ed["revision"] == 4, "新稿 rev4 生成")
    code, reused = call("POST", f"/projects/{PID}/cutlists/cut-demo/sign", {
        "issue_no": "CUT-ISSUE-001"}, "15. 用旧编号对新稿签发 -> 拒绝（换稿）")
    check(code == 409 and reused["error"] == "issue_number_reused", "同号换稿拒绝")
    code, iss2 = call("POST", f"/projects/{PID}/cutlists/cut-demo/sign", {
        "issue_no": "CUT-ISSUE-002"}, "16. 制作人对 rev4 用新编号签发 CUT-ISSUE-002")
    check(code == 201, "rev4 签发成功")

    # 10) 弃用 -> 领取拒绝
    code, dep = call("POST", f"/projects/{PID}/recordings/{sb_id}/deprecate",
                     {"reason": "s1-B 录错，弃用"},
                     "17. 录音师用现有入口弃用 s1-B（级联 v3 复用副本）")
    check(code == 200 and sb_copy in dep["affected_recordings"],
          "同一次实录的节拍改版复用副本一并弃用")
    code, blocked = call("GET", "/issues/CUT-ISSUE-001/release", None,
                         "18. 播出方凭 CUT-ISSUE-001 再领取 -> 整份拒绝")
    check(code == 409 and blocked["error"] == "release_blocked", "弃用后领取被拒")
    aff = blocked["affected_segments"]
    check(any(a["recording_id"] == sb_id and a["seg_no"] == 1 for a in aff),
          f"指出受影响片段：{[(a['seg_no'], a['recording_id']) for a in aff]}")
    code, hist = call("GET", f"/projects/{PID}/cutlists/cut-demo/issues", None,
                     "19. 历史签发记录仍可查询")
    check(code == 200 and {i["issue_no"] for i in hist["issues"]}
          == {"CUT-ISSUE-001", "CUT-ISSUE-002"}, "两条签发记录都在")
    code, receipt = call("GET", f"/projects/{PID}/issues/CUT-ISSUE-001", None,
                         "20. 单查 CUT-ISSUE-001 原始回执（冻结稿快照不变）")
    check(code == 200 and receipt["issue_no"] == "CUT-ISSUE-001"
          and receipt["draft_id"] == d2, "原回执可查且仍对应 rev3")
    code, ops = call("GET", f"/projects/{PID}/ops", None, "21. 全序操作日志（含合稿/签发/弃用）")
    kinds = [o["kind"] for o in ops["ops"]]
    check("cut_submit" in kinds and "cut_sign" in kinds
          and kinds.count("deprecate_recording") >= 1, "ops 日志记录全部办理")

    print("\n========== demo_cutlist 全部步骤自检通过 ==========")


if __name__ == "__main__":
    main()
