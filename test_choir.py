#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后端测试：求解取舍、版本复用、冲突报告、幂等回执、弃用级联、并发全序。"""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import choir_server as srv


def solve(phrases, links, fixed, prefs):
    ph = {k: {"allowed": v, "allowed_set": set(v)} for k, v in phrases.items()}
    return srv.solve(ph, links, fixed, prefs)


class SolverTest(unittest.TestCase):
    def test_kept_approvals_first(self):
        # 目标1优先：保留已批准值 5，即使 |移调| 更大
        plan, c = solve({"x": [0, 5]}, [], {}, {"x": 5})
        self.assertEqual(plan, {"x": 5})

    def test_min_abs_sum(self):
        plan, _ = solve({"x": [-2, 1]}, [], {}, {})
        self.assertEqual(plan, {"x": 1})

    def test_lex_min_on_tie(self):
        # 目标3：±1 代价相同，取字典序最小（等价最小基准）
        plan, _ = solve({"x": [-1, 1]}, [], {}, {})
        self.assertEqual(plan, {"x": -1})
        plan, _ = solve({"a": [-1, 1], "b": [-1, 1]},
                        [{"a": "a", "b": "b", "k": 0, "kind": "sustain"}], {}, {})
        self.assertEqual(plan, {"a": -1, "b": -1})

    def test_interval_chain(self):
        links = [{"a": "s", "b": "a", "k": -3, "kind": "interval"}]
        plan, _ = solve({"s": [-2, -1, 0, 1, 2], "a": [-3, -2, -1, 0, 1]}, links, {}, {})
        self.assertEqual(plan["a"], plan["s"] - 3)
        self.assertEqual(plan, {"s": 0, "a": -3})

    def test_recording_mismatch_conflict(self):
        links = [{"a": "s", "b": "a", "k": -3, "kind": "interval"}]
        plan, c = solve({"s": [-2, 2], "a": [-3, 1]}, links, {"s": 0, "a": 0}, {})
        self.assertIsNone(plan)
        self.assertEqual(c[0]["type"], "recording_mismatch")

    def test_domain_violation_conflict(self):
        plan, c = solve({"s": [1, 2], "a": [-3]}, [], {}, {})
        self.assertEqual(plan, {"s": 1, "a": -3})  # 无约束各自独立
        links = [{"a": "s", "b": "a", "k": -3, "kind": "interval"}]
        plan, c = solve({"s": [1, 2], "a": [-3]}, links, {"a": -3}, {})
        self.assertIsNone(plan)
        self.assertEqual(c[0]["type"], "domain_violation")
        self.assertEqual(c[0]["violations"][0]["phrase"], "s")
        self.assertEqual(c[0]["violations"][0]["forced_value"], 0)

    def test_domain_empty_conflict(self):
        links = [{"a": "x", "b": "y", "k": 5, "kind": "interval"}]
        plan, c = solve({"x": [0], "y": [0]}, links, {}, {})
        self.assertIsNone(plan)
        self.assertEqual(c[0]["type"], "domain_empty")

    def test_constraint_cycle_conflict(self):
        links = [{"a": "x", "b": "y", "k": 1, "kind": "interval"},
                 {"a": "y", "b": "x", "k": 1, "kind": "interval"}]
        plan, c = solve({"x": [0, 1], "y": [0, 1]}, links, {}, {})
        self.assertIsNone(plan)
        self.assertEqual(c[0]["type"], "constraint_conflict")


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="choir_test_")
        cls.httpd = srv.make_server(0, os.path.join(cls.tmp, "t.db"))
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def new_project(self):
        ApiTest.n += 1
        pid = f"t{ApiTest.n}"
        code, r = self.call("POST", "/projects", {"project_id": pid})
        self.assertEqual(code, 201)
        return pid

    def publish_v1(self, pid):
        return self.call("POST", f"/projects/{pid}/rules", {
            "phrases": [
                {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
                {"id": "s2", "part": "soprano", "start": 4, "end": 8, "allowed_range": [-2, 2]},
                {"id": "a1", "part": "alto", "start": 0, "end": 4,
                 "allowed": [-3, -2, -1, 0, 1]},
            ],
            "constraints": [
                {"a": "s1", "b": "s2", "kind": "sustain"},
                {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
            ]})

    # ------------------------------------------------ 主流程
    def test_full_flow(self):
        pid = self.new_project()
        code, r = self.publish_v1(pid)
        self.assertEqual(code, 201)
        self.assertEqual(r["plan"]["status"], "ok")
        t = {i["phrase_id"]: i["transposition"] for i in r["plan"]["items"]}
        self.assertEqual(t, {"s1": 0, "s2": 0, "a1": -3})

        code, r = self.call("POST", f"/projects/{pid}/approvals",
                            {"region": {"part": "soprano"}})
        self.assertEqual(code, 200)
        self.assertEqual(r["approved"], {"s1": 0, "s2": 0})

        # 实录 s1=0，回执幂等
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "s1", "transposition": 0,
                             "beat_version": 1, "receipt_key": "k1"})
        self.assertEqual(code, 201)
        rid = r["recording_id"]
        code, r2 = self.call("POST", f"/projects/{pid}/recordings",
                             {"phrase_id": "s1", "transposition": 0,
                              "beat_version": 1, "receipt_key": "k1"})
        self.assertEqual(code, 200)
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["recording_id"], rid)
        code, r3 = self.call("GET", f"/projects/{pid}/receipts/k1")
        self.assertEqual(code, 200)
        self.assertEqual(r3["recording_id"], rid)

        # 同句重复实录（不同回执）-> 409
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "s1", "transposition": 1,
                             "beat_version": 1, "receipt_key": "k2"})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "already_recorded")

        # 录错 a1=0 -> 201 但冲突；弃用后恢复
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "a1", "transposition": 0,
                             "beat_version": 1, "receipt_key": "k3"})
        self.assertEqual(code, 201)
        self.assertEqual(r["plan"]["status"], "conflict")
        self.assertEqual(r["plan"]["conflicts"][0]["type"], "recording_mismatch")
        code, r = self.call("POST",
                            f"/projects/{pid}/recordings/{r['recording_id']}/deprecate",
                            {"reason": "唱错"})
        self.assertEqual(code, 200)
        self.assertEqual(r["plan"]["status"], "ok")
        # 原记录仍可查
        code, r = self.call("GET", f"/projects/{pid}/recordings?phrase_id=a1")
        self.assertTrue(any(x["deprecated"] for x in r["recordings"]))
        # 重录 a1=-3，交付就绪
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "a1", "transposition": -3,
                             "beat_version": 1, "receipt_key": "k4"})
        self.assertEqual(r["plan"]["status"], "ok")
        code, r = self.call("GET", f"/projects/{pid}/delivery")
        self.assertTrue(r["ready"])
        src = {i["phrase_id"]: i["source"] for i in r["items"]}
        self.assertEqual(src["s1"], "recorded")
        self.assertEqual(src["a1"], "recorded")

    # ------------------------------------------------ 版本复用
    def test_version_carryover(self):
        pid = self.new_project()
        self.publish_v1(pid)
        self.call("POST", f"/projects/{pid}/recordings",
                  {"phrase_id": "s1", "transposition": 0, "beat_version": 1, "receipt_key": "r1"})
        self.call("POST", f"/projects/{pid}/recordings",
                  {"phrase_id": "a1", "transposition": -3, "beat_version": 1, "receipt_key": "r2"})
        # v2：s2 节拍 4->5，延音接口改变 -> s1 实录不可复用；a1 无延音链且拍不变 -> 复用
        code, r = self.call("POST", f"/projects/{pid}/rules", {
            "phrases": [
                {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
                {"id": "s2", "part": "soprano", "start": 5, "end": 9, "allowed_range": [-2, 2]},
                {"id": "a1", "part": "alto", "start": 0, "end": 4,
                 "allowed": [-3, -2, -1, 0, 1]},
            ],
            "constraints": [
                {"a": "s1", "b": "s2", "kind": "sustain"},
                {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
            ]})
        self.assertEqual(code, 201)
        self.assertEqual([d["phrase_id"] for d in r["dropped_recordings"]], ["s1"])
        self.assertEqual(r["dropped_recordings"][0]["reasons"], ["sustain_interface_changed"])
        self.assertEqual([c["phrase_id"] for c in r["carried_recordings"]], ["a1"])
        # 复用的实录保持原移调（不得改成新版值）
        self.assertEqual(r["carried_recordings"][0]["transposition"], -3)
        # 旧版记录仍可查
        code, rr = self.call("GET", f"/projects/{pid}/recordings?version=1")
        self.assertEqual(len(rr["recordings"]), 2)
        # v3 完全不变 -> 全部复用
        code, r = self.call("POST", f"/projects/{pid}/rules", {
            "phrases": [
                {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
                {"id": "s2", "part": "soprano", "start": 5, "end": 9, "allowed_range": [-2, 2]},
                {"id": "a1", "part": "alto", "start": 0, "end": 4,
                 "allowed": [-3, -2, -1, 0, 1]},
            ],
            "constraints": [
                {"a": "s1", "b": "s2", "kind": "sustain"},
                {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
            ]})
        self.assertEqual([c["phrase_id"] for c in r["carried_recordings"]], ["a1"])
        self.assertEqual(r["dropped_recordings"], [])

    def test_beats_changed_not_reused(self):
        pid = self.new_project()
        self.publish_v1(pid)
        self.call("POST", f"/projects/{pid}/recordings",
                  {"phrase_id": "a1", "transposition": -3, "beat_version": 1, "receipt_key": "r1"})
        code, r = self.call("POST", f"/projects/{pid}/rules", {
            "phrases": [
                {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
                {"id": "s2", "part": "soprano", "start": 4, "end": 8, "allowed_range": [-2, 2]},
                {"id": "a1", "part": "alto", "start": 0, "end": 5,
                 "allowed": [-3, -2, -1, 0, 1]},
            ],
            "constraints": [
                {"a": "s1", "b": "s2", "kind": "sustain"},
                {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
            ]})
        self.assertEqual(r["dropped_recordings"][0]["reasons"], ["beats_changed"])

    # ------------------------------------------------ 替补与冲突
    def test_reassign_conflict_then_fix(self):
        pid = self.new_project()
        self.publish_v1(pid)
        self.call("POST", f"/projects/{pid}/recordings",
                  {"phrase_id": "a1", "transposition": -3, "beat_version": 1, "receipt_key": "r1"})
        # 替补音域 [1,2] 与已录 a1=-3 冲突 -> 409 并指出具体冲突
        code, r = self.call("POST", f"/projects/{pid}/reassign",
                            {"reason": "退出", "allowed_updates": {"s1": [1, 2]}})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "no_complete_solution")
        self.assertEqual(r["conflicts"][0]["type"], "domain_violation")
        self.assertEqual(r["conflicts"][0]["violations"][0]["phrase"], "s1")
        self.assertEqual(r["conflicts"][0]["forced_by"][0]["recorded_transposition"], -3)
        # 失败回滚：规则未被改写
        code, rules = self.call("GET", f"/projects/{pid}/rules")
        s1 = [p for p in rules["phrases"] if p["id"] == "s1"][0]
        self.assertEqual(s1["allowed"], [-2, -1, 0, 1, 2])
        # 可行替补
        code, r = self.call("POST", f"/projects/{pid}/reassign",
                            {"reason": "退出", "allowed_updates": {"s1": [0, 1]}})
        self.assertEqual(code, 200)
        t = {i["phrase_id"]: i["transposition"] for i in r["plan"]["items"]}
        self.assertEqual(t["a1"], -3)   # 实录未被改动
        self.assertEqual(t["s1"], 0)

    def test_approve_explicit_values(self):
        pid = self.new_project()
        self.publish_v1(pid)
        # 显式指定 s1=1 -> s2=1, a1=-2
        code, r = self.call("POST", f"/projects/{pid}/approvals",
                            {"region": {"part": "soprano"}, "values": {"s1": 1}})
        self.assertEqual(code, 200)
        self.assertEqual(r["approved"], {"s1": 1, "s2": 1})
        t = {i["phrase_id"]: i["transposition"] for i in r["plan"]["items"]}
        self.assertEqual(t["a1"], -2)
        # 非法值 -> 422
        code, r = self.call("POST", f"/projects/{pid}/approvals",
                            {"region": {"part": "soprano"}, "values": {"s1": 9}})
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "value_not_allowed")
        # 实录后不得用批准覆盖实录值
        self.call("POST", f"/projects/{pid}/recordings",
                  {"phrase_id": "s1", "transposition": 1, "beat_version": 1, "receipt_key": "r1"})
        code, r = self.call("POST", f"/projects/{pid}/approvals",
                            {"region": {"part": "soprano"}, "values": {"s1": 0}})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "cannot_override_recording")

    def test_stale_beat_version(self):
        pid = self.new_project()
        self.publish_v1(pid)
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "s1", "transposition": 0,
                             "beat_version": 7, "receipt_key": "r1"})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "stale_beat_version")
        self.assertEqual(r["current_version"], 1)

    def test_deprecate_cascades_to_carried(self):
        pid = self.new_project()
        self.publish_v1(pid)
        _, r = self.call("POST", f"/projects/{pid}/recordings",
                         {"phrase_id": "a1", "transposition": -3,
                          "beat_version": 1, "receipt_key": "r1"})
        rid = r["recording_id"]
        # v2 规则不变 -> 复用
        code, r = self.call("POST", f"/projects/{pid}/rules", {
            "phrases": [
                {"id": "s1", "part": "soprano", "start": 0, "end": 4, "allowed_range": [-2, 2]},
                {"id": "s2", "part": "soprano", "start": 4, "end": 8, "allowed_range": [-2, 2]},
                {"id": "a1", "part": "alto", "start": 0, "end": 4,
                 "allowed": [-3, -2, -1, 0, 1]},
            ],
            "constraints": [
                {"a": "s1", "b": "s2", "kind": "sustain"},
                {"a": "s1", "b": "a1", "kind": "interval", "semitones": -3},
            ]})
        self.assertEqual(len(r["carried_recordings"]), 1)
        # 弃用原记录 -> 级联弃用复用副本
        code, r = self.call("POST", f"/projects/{pid}/recordings/{rid}/deprecate",
                            {"reason": "废片"})
        self.assertEqual(code, 200)
        self.assertEqual(len(r["affected_recordings"]), 2)
        code, rr = self.call("GET", f"/projects/{pid}/recordings")
        self.assertTrue(all(x["deprecated"] for x in rr["recordings"]))

    # ------------------------------------------------ 并发全序
    def test_concurrent_total_order(self):
        pid = self.new_project()
        phrases = []
        for i in range(6):
            phrases.append({"id": f"r{i}", "part": "soprano", "start": i * 4,
                            "end": i * 4 + 4, "allowed": [-2, 0, 2]})
            phrases.append({"id": f"a{i}", "part": "alto", "start": i * 4,
                            "end": i * 4 + 4, "allowed": [-2, 0, 2]})
        code, r = self.call("POST", f"/projects/{pid}/rules",
                            {"phrases": phrases, "constraints": []})
        self.assertEqual(code, 201)
        barrier = threading.Barrier(12)
        results = []

        def work(i, kind):
            barrier.wait()
            if kind == "rec":
                code, r = self.call("POST", f"/projects/{pid}/recordings",
                                    {"phrase_id": f"r{i}", "transposition": 0,
                                     "beat_version": 1, "receipt_key": f"ck-{i}"})
            else:
                code, r = self.call("POST", f"/projects/{pid}/approvals",
                                    {"region": {"phrase_ids": [f"a{i}"]}})
            results.append((kind, code, r.get("seq")))

        threads = [threading.Thread(target=work, args=(i, "rec" if i % 2 == 0 else "appr"))
                   for i in range(6)]
        threads += [threading.Thread(target=work, args=(i, "appr" if i % 2 == 0 else "rec"))
                    for i in range(6)]
        # 去重：保证 6 条实录 + 6 次审批
        kinds = [("rec", i) for i in range(6)] + [("appr", i) for i in range(6)]
        threads = [threading.Thread(target=work, args=(i, k)) for k, i in kinds]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(c in (200, 201) for _, c, _ in results))
        seqs = sorted(s for _, _, s in results)
        self.assertEqual(seqs, list(range(2, 14)))          # 1 是发布，之后连续无重号
        code, r = self.call("GET", f"/projects/{pid}/ops")
        self.assertEqual([o["seq"] for o in r["ops"]], list(range(1, 14)))
        self.assertEqual([o["kind"] for o in r["ops"]].count("record"), 6)
        self.assertEqual([o["kind"] for o in r["ops"]].count("approve"), 6)
        # 重复回执不进全序日志
        for i in range(6):
            code, r = self.call("POST", f"/projects/{pid}/recordings",
                                {"phrase_id": f"r{i}", "transposition": 0,
                                 "beat_version": 1, "receipt_key": f"ck-{i}"})
            self.assertEqual(code, 200)
            self.assertTrue(r["duplicate"])
        code, r = self.call("GET", f"/projects/{pid}/ops")
        self.assertEqual(len(r["ops"]), 13)
        # 最终方案一致可用
        code, r = self.call("GET", f"/projects/{pid}/delivery")
        self.assertTrue(r["ready"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
