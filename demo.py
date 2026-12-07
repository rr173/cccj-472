#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小样例：发布规则 -> 分区批准 -> 登记实录（含重复回执、录错弃用）
        -> 场记修订节拍（新版复用判定）-> 后续替补（冲突与修复）-> 交付。
运行：python3 demo.py
"""
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request

import choir_server as srv

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


def call(method, path, body=None, note=""):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            code, payload = r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        code, payload = e.code, json.loads(e.read().decode())
    print(f"\n=== {note}\n{method} {path} -> {code}")
    txt = json.dumps(payload, ensure_ascii=False, indent=2)
    print(txt[:1600] + (" …(截断)" if len(txt) > 1600 else ""))
    return code, payload


def main():
    db = os.path.join(tempfile.mkdtemp(prefix="choir_demo_"), "demo.db")
    httpd = srv.make_server(PORT, db)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        run()
    finally:
        httpd.shutdown()


def run():
    # 0) 建项目
    _, proj = call("POST", "/projects", {"project_id": "chorus", "name": "校合唱团"},
                   "0. 创建项目")
    pid = proj["project_id"]

    # 1) 发布规则 v1：女高 s1->s2 延音须同移调；s1 与女低 a1 同唱指定音程（a1 = s1 - 3）
    call("POST", f"/projects/{pid}/rules", {
        "phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
            {"id": "s2", "part": "soprano", "start": 4, "end": 8, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto",    "start": 0, "end": 4, "allowed": [-3, -2, -1, 0, 1]},
        ],
        "constraints": [
            {"a": "s1", "b": "s2", "kind": "sustain"},
            {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
        ],
    }, "1. 发布规则 v1（延音 + 同唱音程约束）")

    # 2) 声部指挥分区批准（自动求解：|移调|和最小 -> s1=s2=0, a1=-3）
    call("POST", f"/projects/{pid}/approvals", {"region": {"part": "soprano"}},
         "2a. 女高指挥分区批准")
    call("POST", f"/projects/{pid}/approvals", {"region": {"part": "alto"}},
         "2b. 女低指挥分区批准")

    # 3) 录音师登记实录：s1 实录 0（v1），回执 rec-001
    call("POST", f"/projects/{pid}/recordings",
         {"phrase_id": "s1", "transposition": 0, "beat_version": 1, "receipt_key": "rec-001"},
         "3a. 登记实录 s1=0")
    call("POST", f"/projects/{pid}/recordings",
         {"phrase_id": "s1", "transposition": 0, "beat_version": 1, "receipt_key": "rec-001"},
         "3b. 同一回执重复登记 -> 返回原回执（duplicate）")
    call("GET", f"/projects/{pid}/receipts/rec-001", None, "3c. 回执可查")

    # 4) 录错：a1 实录 0（与 s1=0 差 0 ≠ -3）-> 登记成功但报具体冲突；标弃用后重录
    code, bad = call("POST", f"/projects/{pid}/recordings",
                     {"phrase_id": "a1", "transposition": 0, "beat_version": 1,
                      "receipt_key": "rec-002"},
                     "4a. 录错 a1=0 -> 已固定但无完整解，给出具体冲突")
    call("POST", f"/projects/{pid}/recordings/{bad['recording_id']}/deprecate",
         {"reason": "音程唱错"}, "4b. 录错单独标弃用（原记录仍可查）")
    call("POST", f"/projects/{pid}/recordings",
         {"phrase_id": "a1", "transposition": -3, "beat_version": 1, "receipt_key": "rec-003"},
         "4c. 重录 a1=-3 -> 恢复一致")
    call("GET", f"/projects/{pid}/recordings", None, "4d. 实录台账（含已弃用原记录）")

    # 5) 场记修订节拍：s2 改为 5..9 拍 -> 延音接口(4,4)变了，s1 的实录不可复用；a1 无延音链且拍不变，复用
    call("POST", f"/projects/{pid}/rules", {
        "phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
            {"id": "s2", "part": "soprano", "start": 5, "end": 9, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto",    "start": 0, "end": 4, "allowed": [-3, -2, -1, 0, 1]},
        ],
        "constraints": [
            {"a": "s1", "b": "s2", "kind": "sustain"},
            {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
        ],
    }, "5. 发布规则 v2（s2 节拍改变 -> s1 实录弃复用留旧版，a1 复用）")

    # 6) 有人退出，替补音域有限：先试 s1 只能 [1,2] -> 与已录 a1=-3 冲突；改 [0,1] 可行
    call("POST", f"/projects/{pid}/reassign",
         {"reason": "女高退出，替补音域受限", "allowed_updates": {"s1": [1, 2]}},
         "6a. 替补方案 s1∈[1,2] -> 不弃用已录句则无解，指出具体冲突")
    call("POST", f"/projects/{pid}/reassign",
         {"reason": "女高退出，替补音域受限", "allowed_updates": {"s1": [0, 1]}},
         "6b. 替补方案 s1∈[0,1] -> 可行，保留最多已批准句")

    # 7) 新版下补录 s1（注意 beat_version=2），随后交付
    call("POST", f"/projects/{pid}/recordings",
         {"phrase_id": "s1", "transposition": 0, "beat_version": 2, "receipt_key": "rec-004"},
         "7a. v2 下补录 s1=0")
    call("GET", f"/projects/{pid}/delivery", None, "7b. 交付当前可用版")
    call("GET", f"/projects/{pid}/ops", None, "7c. 全序操作日志（审批/实录同一顺序生效）")


if __name__ == "__main__":
    main()
