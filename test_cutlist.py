#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""剪辑单（合稿 / 签发 / 领取）测试：校验、切分、三方合稿、冲突、重叠、签发幂等、
弃用联动、并发全序与重启持久化。运行：python3 test_cutlist.py"""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import choir_server as srv


class CutApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="choir_cut_test_")
        cls.httpd = srv.make_server(0, os.path.join(cls.tmp, "cut.db"))
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, method, path, body=None, port=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port or self.port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def new_pid(self):
        CutApiTest.n += 1
        pid = f"c{CutApiTest.n}"
        code, r = self.call("POST", "/projects", {"project_id": pid})
        self.assertEqual(code, 201, r)
        return pid

    def setup_sheet(self, pid=None, extra_takes=0):
        """建项目 + v1 规则 + s1/a1 实录；可直接补登同句备选实录。
        返回 (pid, sa, aa, extra_ids)。"""
        pid = pid or self.new_pid()
        code, _ = self.call("POST", f"/projects/{pid}/rules", {"phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 8, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8,
             "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []})
        self.assertEqual(code, 201)
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "s1", "transposition": 0, "beat_version": 1,
                             "receipt_key": f"{pid}-sa"})
        self.assertEqual(code, 201, r)
        sa = r["recording_id"]
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "a1", "transposition": -3, "beat_version": 1,
                             "receipt_key": f"{pid}-aa"})
        self.assertEqual(code, 201, r)
        aa = r["recording_id"]
        extra = [self.seed_recording(pid, "s1", 1, f"{pid}-sb{i}") for i in range(extra_takes)]
        return pid, sa, aa, extra

    def seed_recording(self, pid, phrase_id, version, key, transposition=0,
                       root_id=None, carried_from=None, beats=None):
        """经现有库结构补登一条实录（模拟录音师台账中的同句备选/复用副本）。"""
        with srv.LOCK:
            with srv.txn():
                seq = srv.next_seq(pid)
                cur = srv.DB.execute(
                    "INSERT INTO recordings(project,phrase_id,version,transposition,"
                    "deprecated,carried_from,root_id,receipt_key,seq,created_at) "
                    "VALUES(?,?,?,?,0,?,?,?,?,?)",
                    (pid, phrase_id, version, transposition, carried_from, root_id,
                     key, seq, srv.now_iso()))
                rid = cur.lastrowid
                srv.log_op(pid, seq, "record",
                           {"seed": True, "recording_id": rid, "phrase_id": phrase_id})
                return rid

    def create_cl(self, pid, segments, cid=None):
        body = {"segments": segments}
        if cid:
            body["cutlist_id"] = cid
        return self.call("POST", f"/projects/{pid}/cutlists", body)

    def base_segments(self, sa, aa):
        return [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0},
            {"track": "alto", "recording_id": aa, "src_start": 0, "src_end": 8,
             "out_start": 0},
            {"track": "soprano", "recording_id": sa, "src_start": 2, "src_end": 6,
             "out_start": 20},
        ]

    # ------------------------------------------------ 初稿与校验
    def test_initial_draft_and_validation(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, self.base_segments(sa, aa), cid="cl-init")
        self.assertEqual(code, 201, cl)
        self.assertEqual(cl["draft"]["revision"], 1)
        self.assertEqual([s["seg_no"] for s in cl["draft"]["segments"]], [1, 2, 3])
        self.assertEqual(cl["draft"]["segments"][0]["out_end"], 8)
        d0 = cl["draft"]["draft_id"]
        # 历史稿列表 / 单稿查询
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-init/drafts")
        self.assertEqual(code, 200)
        self.assertEqual([d["revision"] for d in lst["drafts"]], [1])
        code, one = self.call("GET", f"/projects/{pid}/cutlists/cl-init/drafts/{d0}")
        self.assertEqual(code, 200)
        self.assertEqual(len(one["segments"]), 3)
        code, clist = self.call("GET", f"/projects/{pid}/cutlists")
        self.assertTrue(any(c["cutlist_id"] == "cl-init" for c in clist["cutlists"]))

        # 源区间超出实录句内拍
        code, r = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 9,
             "out_start": 0}], cid="cl-bad1")
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "source_outside_phrase")
        # 非整数拍
        code, r = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4.5,
             "out_start": 0}], cid="cl-bad2")
        self.assertEqual(code, 422)
        # 负成片起拍
        code, r = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": -1}], cid="cl-bad3")
        self.assertEqual(code, 422)
        # 未知实录
        code, r = self.create_cl(pid, [
            {"track": "soprano", "recording_id": 99999, "src_start": 0, "src_end": 4,
             "out_start": 0}], cid="cl-bad4")
        self.assertEqual(code, 404)
        # 同轨重叠 -> 409 并报成片冲突位置；不同轨同拍允许
        code, r = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": 0},
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": 2},
        ], cid="cl-overlap")
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "track_overlap")
        c0 = r["conflicts"][0]
        self.assertEqual(c0["film_start"], 2)
        self.assertEqual(c0["film_end"], 4)
        self.assertEqual({s["seg_no"] for s in c0["segments"]}, {1, 2})
        # 半开区间首尾相接不算重叠；不同声轨同拍允许
        code, r = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": 0},
            {"track": "soprano", "recording_id": sa, "src_start": 4, "src_end": 8,
             "out_start": 4},
            {"track": "alto", "recording_id": aa, "src_start": 0, "src_end": 8,
             "out_start": 0},
        ], cid="cl-adj")
        self.assertEqual(code, 201, r)
        # 编号重复
        code, r = self.create_cl(pid, self.base_segments(sa, aa), cid="cl-init")
        self.assertEqual(code, 409)

    # ------------------------------------------------ 直接提交：切分/移动/删除/换录
    def test_apply_split_move_delete_swap_and_idempotency(self):
        pid, sa, aa, extra = self.setup_sheet(extra_takes=1)
        sb = extra[0]
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0},
        ], cid="cl-apply")
        d0 = cl["draft"]["draft_id"]
        # 三段相邻改动：前段移动；中段同时换录+移动；后段删除
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": d0, "submit_key": "edit-apply-1", "editor": "A",
            "changes": [
                {"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 10},
                {"seg_no": 1, "src_start": 4, "src_end": 6, "recording_id": sb,
                 "out_start": 40},
                {"seg_no": 1, "src_start": 6, "src_end": 8, "delete": True},
            ]})
        self.assertEqual(code, 201, r)
        self.assertEqual(r["mode"], "apply")
        segs = r["draft"]["segments"]
        self.assertEqual([(s["src_start"], s["src_end"], s["recording_id"],
                           s["out_start"]) for s in segs],
                         [(0, 4, sa, 10), (4, 6, sb, 40)])
        self.assertEqual([s["seg_no"] for s in segs], [1, 2])
        # 幂等重放：不产生新稿
        code, r2 = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": d0, "submit_key": "edit-apply-1",
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 10}]})
        self.assertEqual(code, 200)
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["draft_id"], r["draft_id"])
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-apply/drafts")
        self.assertEqual([d["revision"] for d in lst["drafts"]], [1, 2])
        # 出发稿原样未改（段外内容保持原位的基准稿）
        code, old = self.call("GET", f"/projects/{pid}/cutlists/cl-apply/drafts/{d0}")
        self.assertEqual(len(old["segments"]), 1)
        self.assertEqual(old["segments"][0]["out_start"], 0)

        # 同次提交同片段范围重叠 -> 422
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": r["draft_id"],
            "changes": [
                {"seg_no": 1, "src_start": 0, "src_end": 3, "out_start": 0},
                {"seg_no": 1, "src_start": 2, "src_end": 4, "out_start": 1},
            ]})
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "overlapping_changes")
        # 范围超出片段
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 9, "out_start": 0}]})
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "range_outside_segment")
        # 换错句（a1 的实录）
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4,
                         "recording_id": aa}]})
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "wrong_phrase_recording")
        # 删除与移动并用
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4,
                         "delete": True, "out_start": 3}]})
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "delete_exclusive")
        # 空改动 / 未知片段
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit",
                            {"base_draft_id": d0, "changes": []})
        self.assertEqual(code, 422)
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-apply/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 7, "src_start": 0, "src_end": 1}]})
        self.assertEqual(code, 404)

    def test_swap_must_cover_source_range_across_versions(self):
        pid, sa, aa, _ = self.setup_sheet()
        # v2：s1 句拍改成 [0,5)，sa 因 beats_changed 不复用；登记新实录 sb2
        code, _ = self.call("POST", f"/projects/{pid}/rules", {"phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 5, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8,
             "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []})
        self.assertEqual(code, 201)
        code, r = self.call("POST", f"/projects/{pid}/recordings",
                            {"phrase_id": "s1", "transposition": 0, "beat_version": 2,
                             "receipt_key": f"{pid}-sb2"})
        self.assertEqual(code, 201, r)
        sb2 = r["recording_id"]
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-cov")
        d0 = cl["draft"]["draft_id"]
        # [4,6) 不被 sb2 的句拍 [0,5) 覆盖
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-cov/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 4, "src_end": 6,
                         "recording_id": sb2}]})
        self.assertEqual(code, 422)
        self.assertEqual(r["error"], "swap_range_not_covered")
        # [0,5) 恰好被覆盖（含止 5 <= 5）-> 成功
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-cov/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 5,
                         "recording_id": sb2}]})
        self.assertEqual(code, 201, r)
        self.assertEqual(r["draft"]["segments"][0]["recording_id"], sb2)

    # ------------------------------------------------ 三方合稿
    def test_merge_composes_move_and_swap(self):
        pid, sa, aa, extra = self.setup_sheet(extra_takes=1)
        sb = extra[0]
        code, cl = self.create_cl(pid, self.base_segments(sa, aa), cid="cl-merge")
        d0 = cl["draft"]["draft_id"]
        # 甲：移动 #1 前半到 10；移动 #3 到 30
        code, ra = self.call("POST", f"/projects/{pid}/cutlists/cl-merge/submit", {
            "base_draft_id": d0, "editor": "A",
            "changes": [
                {"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 10},
                {"seg_no": 3, "src_start": 2, "src_end": 6, "out_start": 30},
            ]})
        self.assertEqual(code, 201, ra)
        d1 = ra["draft_id"]
        # 乙：同出发稿，把 #1 前半换成备选实录 sb
        code, rb = self.call("POST", f"/projects/{pid}/cutlists/cl-merge/submit", {
            "base_draft_id": d0, "editor": "B",
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4,
                         "recording_id": sb}]})
        self.assertEqual(code, 201, rb)
        self.assertEqual(rb["mode"], "merge")
        segs = rb["draft"]["segments"]
        head = [s for s in segs if s["src_start"] == 0 and s["src_end"] == 4][0]
        # 甲挪过的位置 + 乙选中的替换实录兼得
        self.assertEqual(head["out_start"], 10)
        self.assertEqual(head["recording_id"], sb)
        rep = rb["merge_report"]
        self.assertEqual(rep["dimensions_composed"], 1)
        comp = rep["composed_cross_dimension"][0]
        self.assertEqual(comp["recording_from"], "incoming")
        self.assertEqual(comp["move_from"], "current")
        # 其余内容保持
        by_src = {(s["src_start"], s["src_end"]): s for s in segs}
        self.assertEqual((by_src[(4, 8)]["recording_id"], by_src[(4, 8)]["out_start"]),
                         (sa, 4))
        self.assertEqual((by_src[(0, 8)]["track"], by_src[(0, 8)]["recording_id"],
                          by_src[(0, 8)]["out_start"]), ("alto", aa, 0))
        self.assertEqual((by_src[(2, 6)]["out_start"], by_src[(2, 6)]["recording_id"]),
                         (30, sa))
        # 历次稿都可查
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-merge/drafts")
        self.assertEqual([d["draft_id"] for d in lst["drafts"]], [d0, d1, rb["draft_id"]])

    def test_merge_same_value_dedup_and_carried_identity(self):
        pid, sa, aa, extra = self.setup_sheet(extra_takes=1)
        sb = extra[0]
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-same")
        d0 = cl["draft"]["draft_id"]
        # 发布不变 v2 -> sb（及 sa/aa）产生同根复用副本
        code, _ = self.call("POST", f"/projects/{pid}/rules", {"phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 8, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8,
             "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []})
        self.assertEqual(code, 201)
        rows = self.call("GET", f"/projects/{pid}/recordings?phrase_id=s1&version=2")[1]
        sb_copy = [r["recording_id"] for r in rows["recordings"] if r["root_id"] == sb][0]
        # 甲：移到 10 且换 sb
        code, ra = self.call("POST", f"/projects/{pid}/cutlists/cl-same/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4,
                         "out_start": 10, "recording_id": sb}]})
        self.assertEqual(code, 201, ra)
        # 乙：同值移动 10，换的是 sb 在 v2 的复用编号（同一次实录）-> 只采纳一次
        code, rb = self.call("POST", f"/projects/{pid}/cutlists/cl-same/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4,
                         "out_start": 10, "recording_id": sb_copy}]})
        self.assertEqual(code, 201, rb)
        head = rb["draft"]["segments"][0]
        self.assertEqual(head["out_start"], 10)
        self.assertEqual(head["recording_root_id"], sb)
        self.assertEqual(rb["merge_report"]["same_value"], 1)
        # 同值不产生冲突
        self.assertNotIn("conflicts", rb)

    def test_merge_double_delete_converges(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-dd")
        d0 = cl["draft"]["draft_id"]
        code, ra = self.call("POST", f"/projects/{pid}/cutlists/cl-dd/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "delete": True}]})
        self.assertEqual(code, 201, ra)
        code, rb = self.call("POST", f"/projects/{pid}/cutlists/cl-dd/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "delete": True}]})
        self.assertEqual(code, 201, rb)
        segs = rb["draft"]["segments"]
        self.assertEqual(len(segs), 1)
        self.assertEqual((segs[0]["src_start"], segs[0]["src_end"],
                          segs[0]["out_start"]), (4, 8, 4))
        self.assertEqual(rb["merge_report"]["deleted"], 1)

    def test_merge_partial_overlap_cross_dimension(self):
        # A 移动 [0,6)->20；B 换录 [4,8)->sb；重叠子段 [4,6) 同时吃到移动与换录
        pid, sa, aa, extra = self.setup_sheet(extra_takes=1)
        sb = extra[0]
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-po")
        d0 = cl["draft"]["draft_id"]
        code, ra = self.call("POST", f"/projects/{pid}/cutlists/cl-po/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 6, "out_start": 20}]})
        self.assertEqual(code, 201, ra)
        code, rb = self.call("POST", f"/projects/{pid}/cutlists/cl-po/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 4, "src_end": 8,
                         "recording_id": sb}]})
        self.assertEqual(code, 201, rb)
        by = {(s["src_start"], s["src_end"]): s for s in rb["draft"]["segments"]}
        self.assertEqual((by[(0, 4)]["recording_id"], by[(0, 4)]["out_start"]), (sa, 20))
        self.assertEqual((by[(4, 6)]["recording_id"], by[(4, 6)]["out_start"]), (sb, 24))
        self.assertEqual((by[(6, 8)]["recording_id"], by[(6, 8)]["out_start"]), (sb, 6))
        comp = rb["merge_report"]["composed_cross_dimension"]
        self.assertTrue(any(c["source_range"] == [4, 6] for c in comp))

    def test_merge_conflicts_and_atomicity(self):
        pid, sa, aa, extra = self.setup_sheet(extra_takes=2)
        sb, sc = extra[0], extra[1]
        # --- 移动冲突
        code, cl = self.create_cl(pid, self.base_segments(sa, aa), cid="cl-conf-move")
        d0 = cl["draft"]["draft_id"]
        code, ra = self.call("POST", f"/projects/{pid}/cutlists/cl-conf-move/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 10}]})
        self.assertEqual(code, 201)
        d1 = ra["draft_id"]
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-conf-move/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 50}]})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "merge_conflict")
        cf = r["conflicts"][0]
        self.assertEqual(cf["kind"], "move_conflict")
        self.assertEqual((cf["base_seg_no"], cf["src_start"], cf["src_end"]), (1, 0, 4))
        # 原稿照旧：仍是 d1，稿数 2
        code, cur = self.call("GET", f"/projects/{pid}/cutlists/cl-conf-move")
        self.assertEqual(cur["current_draft_id"], d1)
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-conf-move/drafts")
        self.assertEqual(len(lst["drafts"]), 2)

        # --- 换实录冲突
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-conf-rec")
        d0r = cl["draft"]["draft_id"]
        self.call("POST", f"/projects/{pid}/cutlists/cl-conf-rec/submit", {
            "base_draft_id": d0r,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "recording_id": sb}]})
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-conf-rec/submit", {
            "base_draft_id": d0r,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "recording_id": sc}]})
        self.assertEqual(code, 409)
        self.assertEqual(r["conflicts"][0]["kind"], "recording_conflict")

        # --- 一边删除另一边修改（两个方向）
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-conf-del1")
        d0d = cl["draft"]["draft_id"]
        self.call("POST", f"/projects/{pid}/cutlists/cl-conf-del1/submit", {
            "base_draft_id": d0d,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "delete": True}]})
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-conf-del1/submit", {
            "base_draft_id": d0d,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 9}]})
        self.assertEqual(code, 409)
        self.assertEqual(r["conflicts"][0]["kind"], "delete_vs_modify")
        self.assertEqual(r["conflicts"][0]["deleted_side"], "current")

        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-conf-del2")
        d0e = cl["draft"]["draft_id"]
        self.call("POST", f"/projects/{pid}/cutlists/cl-conf-del2/submit", {
            "base_draft_id": d0e,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 9}]})
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-conf-del2/submit", {
            "base_draft_id": d0e,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "delete": True}]})
        self.assertEqual(code, 409)
        self.assertEqual(r["conflicts"][0]["kind"], "delete_vs_modify")
        self.assertEqual(r["conflicts"][0]["deleted_side"], "incoming")

    def test_merge_overlap_reports_film_positions(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": 0},
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": 100},
        ], cid="cl-merge-ov")
        d0 = cl["draft"]["draft_id"]
        # 甲把 #1 挪到 20
        code, ra = self.call("POST", f"/projects/{pid}/cutlists/cl-merge-ov/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 20}]})
        self.assertEqual(code, 201, ra)
        # 乙把 #2 也挪到 20（双方改的是不同出发片段，无语义冲突；合出同轨重叠）
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-merge-ov/submit", {
            "base_draft_id": d0,
            "changes": [{"seg_no": 2, "src_start": 0, "src_end": 4, "out_start": 20}]})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "track_overlap")
        c0 = r["conflicts"][0]
        self.assertEqual(c0["film_start"], 20)
        self.assertEqual(c0["film_end"], 24)
        # 失败不落稿
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-merge-ov/drafts")
        self.assertEqual(len(lst["drafts"]), 2)

    # ------------------------------------------------ 签发与领取
    def test_sign_idempotency_reuse_and_release_gate(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, self.base_segments(sa, aa), cid="cl-sign")
        cur = cl["draft"]["draft_id"]
        # 自动编号签发
        code, iss = self.call("POST", f"/projects/{pid}/cutlists/cl-sign/sign",
                              {"note": "首签"})
        self.assertEqual(code, 201, iss)
        self.assertTrue(iss["issue_no"].startswith("ISS-"))
        self.assertEqual(iss["draft_id"], cur)
        auto_no = iss["issue_no"]
        code, got = self.call("GET", f"/projects/{pid}/issues/{auto_no}")
        self.assertEqual(code, 200)
        self.assertEqual(got["issue_no"], auto_no)
        # 指定编号 + 重送同稿 -> 原回执
        code, iss1 = self.call("POST", f"/projects/{pid}/cutlists/cl-sign/sign",
                               {"issue_no": "ISS-FIXED-1"})
        self.assertEqual(code, 201)
        code, iss1b = self.call("POST", f"/projects/{pid}/cutlists/cl-sign/sign",
                                {"issue_no": "ISS-FIXED-1"})
        self.assertEqual(code, 200)
        self.assertTrue(iss1b["duplicate"])
        self.assertEqual(iss1b["draft_id"], iss1["draft_id"])
        # 领取成功（项目内路由与全局路由均可）
        code, rel = self.call("GET", f"/projects/{pid}/issues/ISS-FIXED-1/release")
        self.assertEqual(code, 200)
        self.assertEqual(rel["status"], "releasable")
        self.assertEqual(len(rel["segments"]), 3)
        code, relg = self.call("GET", "/issues/ISS-FIXED-1/release")
        self.assertEqual(code, 200)
        # 新编辑后同编号重签 -> 拒绝换稿
        code, ed = self.call("POST", f"/projects/{pid}/cutlists/cl-sign/submit", {
            "base_draft_id": cur,
            "changes": [{"seg_no": 2, "src_start": 0, "src_end": 8, "out_start": 16}]})
        self.assertEqual(code, 201, ed)
        code, rs = self.call("POST", f"/projects/{pid}/cutlists/cl-sign/sign",
                             {"issue_no": "ISS-FIXED-1"})
        self.assertEqual(code, 409)
        self.assertEqual(rs["error"], "issue_number_reused")
        # 历史签发记录仍可查
        code, hist = self.call("GET", f"/projects/{pid}/cutlists/cl-sign/issues")
        self.assertEqual(code, 200)
        self.assertEqual({i["issue_no"] for i in hist["issues"]},
                         {auto_no, "ISS-FIXED-1"})

    def test_sign_blocked_by_deprecated_and_release_refused(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-dep")
        # 签发前先弃用 -> 签发被拒并指出片段
        code, dep = self.call("POST", f"/projects/{pid}/recordings/{sa}/deprecate",
                              {"reason": "唱错"})
        self.assertEqual(code, 200)
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-dep/sign",
                            {"issue_no": "ISS-DEP-1"})
        self.assertEqual(code, 409)
        self.assertEqual(r["error"], "issue_recordings_deprecated")
        self.assertEqual(r["affected_segments"][0]["seg_no"], 1)
        self.assertEqual(r["affected_segments"][0]["recording_id"], sa)
        # 草稿仍保留失效片段可供定位
        code, d = self.call("GET", f"/projects/{pid}/cutlists/cl-dep")
        self.assertEqual(code, 200)
        self.assertTrue(d["draft"]["segments"][0]["recording_deprecated"])

        # 新项目：先签发，后弃用 -> 领取整份拒绝
        pid2, sa2, aa2, _ = self.setup_sheet()
        code, cl2 = self.create_cl(pid2, [
            {"track": "soprano", "recording_id": sa2, "src_start": 0, "src_end": 8,
             "out_start": 0},
            {"track": "alto", "recording_id": aa2, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-rel")
        self.assertEqual(code, 201)
        code, iss = self.call("POST", f"/projects/{pid2}/cutlists/cl-rel/sign",
                              {"issue_no": "ISS-REL-1"})
        self.assertEqual(code, 201, iss)
        code, rel = self.call("GET", f"/projects/{pid2}/issues/ISS-REL-1/release")
        self.assertEqual(code, 200)
        self.call("POST", f"/projects/{pid2}/recordings/{sa2}/deprecate", {"reason": "废片"})
        code, rel2 = self.call("GET", f"/projects/{pid2}/issues/ISS-REL-1/release")
        self.assertEqual(code, 409)
        self.assertEqual(rel2["error"], "release_blocked")
        ids = {a["recording_id"] for a in rel2["affected_segments"]}
        self.assertIn(sa2, ids)
        # 历史回执本身仍可查询
        code, receipt = self.call("GET", f"/projects/{pid2}/issues/ISS-REL-1")
        self.assertEqual(code, 200)
        self.assertEqual(receipt["issue_no"], "ISS-REL-1")

    def test_release_counts_carried_copy_as_same_recording(self):
        pid, sa, aa, _ = self.setup_sheet()
        # v2 规则不变 -> sa 复用出同根副本 sa_copy
        code, _ = self.call("POST", f"/projects/{pid}/rules", {"phrases": [
            {"id": "s1", "part": "soprano", "start": 0, "end": 8, "allowed_range": [-2, 2]},
            {"id": "a1", "part": "alto", "start": 0, "end": 8,
             "allowed": [-3, -2, -1, 0, 1]},
        ], "constraints": []})
        self.assertEqual(code, 201)
        rows = self.call("GET", f"/projects/{pid}/recordings?phrase_id=s1&version=2")[1]
        sa_copy = [r["recording_id"] for r in rows["recordings"] if r["root_id"] == sa][0]
        # 剪辑单引用的是节拍改版后的复用编号
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa_copy, "src_start": 0, "src_end": 8,
             "out_start": 0}], cid="cl-carry-rel")
        self.assertEqual(code, 201, cl)
        code, iss = self.call("POST", f"/projects/{pid}/cutlists/cl-carry-rel/sign",
                              {"issue_no": "ISS-CARRY-1"})
        self.assertEqual(code, 201, iss)
        code, rel = self.call("GET", "/issues/ISS-CARRY-1/release")
        self.assertEqual(code, 200)
        # 弃用根实录 -> 级联复用副本；领取按同一次实录判定受影响
        code, dep = self.call("POST", f"/projects/{pid}/recordings/{sa}/deprecate",
                              {"reason": "改版后弃用"})
        self.assertEqual(code, 200)
        self.assertIn(sa_copy, dep["affected_recordings"])
        code, rel2 = self.call("GET", "/issues/ISS-CARRY-1/release")
        self.assertEqual(code, 409)
        aff = rel2["affected_segments"][0]
        self.assertEqual(aff["recording_id"], sa_copy)
        self.assertEqual(aff["recording_root_id"], sa)

    def test_sign_empty_draft_rejected(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, self.base_segments(sa, aa), cid="cl-empty")
        d0 = cl["draft"]["draft_id"]
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-empty/submit", {
            "base_draft_id": d0,
            "changes": [
                {"seg_no": 1, "src_start": 0, "src_end": 8, "delete": True},
                {"seg_no": 2, "src_start": 0, "src_end": 8, "delete": True},
                {"seg_no": 3, "src_start": 2, "src_end": 6, "delete": True},
            ]})
        self.assertEqual(code, 201, r)
        self.assertEqual(len(r["draft"]["segments"]), 0)
        code, s = self.call("POST", f"/projects/{pid}/cutlists/cl-empty/sign",
                            {"issue_no": "ISS-EMPTY"})
        self.assertEqual(code, 409)
        self.assertEqual(s["error"], "empty_cutlist")

    # ------------------------------------------------ 并发全序
    def test_alias_routes_and_field_spellings(self):
        pid, sa, aa, _ = self.setup_sheet()
        # /editlists 别名路径 + 别名字段（rec_id / 嵌套 source_range / out）
        code, cl = self.call("POST", f"/projects/{pid}/editlists", {
            "cutlist_id": "cl-alias",
            "segments": [{"track": "soprano", "rec_id": sa,
                          "source_range": [0, 8], "out": 0}]})
        self.assertEqual(code, 201, cl)
        # /cutlists/{cid}/edits 别名提交路径 + segment_no / base_revision / to_out_start
        code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-alias/edits", {
            "base_revision": 1,
            "changes": [{"segment_no": 1, "source_range": [0, 4],
                         "to_out_start": 11}]})
        self.assertEqual(code, 201, r)
        self.assertEqual(r["draft"]["segments"][0]["out_start"], 11)
        # /editlists/{cid}/sign 别名 + issue_id 别名
        code, iss = self.call("POST", f"/projects/{pid}/editlists/cl-alias/sign",
                              {"issue_id": "ISS-ALIAS"})
        self.assertEqual(code, 201, iss)
        # /projects/{pid}/releases/{no} 与全局 /releases/{no} 别名领取
        code, rel = self.call("GET", f"/projects/{pid}/releases/ISS-ALIAS")
        self.assertEqual(code, 200, rel)
        code, relg = self.call("GET", "/releases/ISS-ALIAS")
        self.assertEqual(code, 200, relg)

    def test_concurrent_merges_disjoint_segments(self):
        pid, sa, aa, _ = self.setup_sheet()
        segs = [{"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
                 "out_start": i * 100} for i in range(8)]
        code, cl = self.create_cl(pid, segs, cid="cl-conc")
        d0 = cl["draft"]["draft_id"]
        barrier = threading.Barrier(8)
        results = []

        def work(i):
            barrier.wait()
            code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-conc/submit", {
                "base_draft_id": d0, "editor": f"e{i}",
                "changes": [{"seg_no": i + 1, "src_start": 0, "src_end": 4,
                             "out_start": i * 100 + 10}]})
            results.append((i, code, r.get("draft_id")))

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(all(c == 201 for _, c, _ in results), results)
        code, cur = self.call("GET", f"/projects/{pid}/cutlists/cl-conc")
        outs = sorted(s["out_start"] for s in cur["draft"]["segments"])
        self.assertEqual(outs, sorted(i * 100 + 10 for i in range(8)))
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-conc/drafts")
        self.assertEqual(len(lst["drafts"]), 9)  # 初稿 + 8 次提交

    def test_concurrent_conflict_single_winner(self):
        pid, sa, aa, _ = self.setup_sheet()
        code, cl = self.create_cl(pid, [
            {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 4,
             "out_start": 0}], cid="cl-conf-conc")
        d0 = cl["draft"]["draft_id"]
        barrier = threading.Barrier(2)
        results = []

        def work(val):
            barrier.wait()
            code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-conf-conc/submit", {
                "base_draft_id": d0,
                "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": val}]})
            results.append((code, r.get("error"), r.get("draft_id")))

        t1 = threading.Thread(target=work, args=(111,))
        t2 = threading.Thread(target=work, args=(222,))
        t1.start(); t2.start(); t1.join(); t2.join()
        codes = sorted(c for c, _, _ in results)
        self.assertEqual(codes, [201, 409], results)
        self.assertTrue(any(e == "merge_conflict" for _, e, _ in results))
        code, lst = self.call("GET", f"/projects/{pid}/cutlists/cl-conf-conc/drafts")
        self.assertEqual(len(lst["drafts"]), 2)
        code, cur = self.call("GET", f"/projects/{pid}/cutlists/cl-conf-conc")
        self.assertIn(cur["draft"]["segments"][0]["out_start"], (111, 222))

    def test_concurrent_sign_same_number(self):
        pid, sa, aa, _ = self.setup_sheet()
        self.create_cl(pid, self.base_segments(sa, aa), cid="cl-sign-conc")
        barrier = threading.Barrier(8)
        results = []

        def work():
            barrier.wait()
            code, r = self.call("POST", f"/projects/{pid}/cutlists/cl-sign-conc/sign",
                                {"issue_no": "ISS-CONC"})
            results.append((code, r.get("duplicate", False)))

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for c, _ in results if c == 201), 1, results)
        self.assertEqual(sum(1 for c, d in results if c == 200 and d), 7, results)
        code, hist = self.call("GET", f"/projects/{pid}/cutlists/cl-sign-conc/issues")
        self.assertEqual(len(hist["issues"]), 1)


class RestartPersistenceTest(unittest.TestCase):
    """重启进程/重开数据库后，剪辑单、稿次、签发与领取状态完整可续办。"""

    def test_restart_reopens_db_and_continues(self):
        old_db = srv.DB
        tmp = tempfile.mkdtemp(prefix="choir_cut_restart_")
        dbpath = os.path.join(tmp, "restart.db")
        httpd = srv.make_server(0, dbpath)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()

        def call(method, path, body=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                         method=method,
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        try:
            self.assertEqual(call("POST", "/projects", {"project_id": "rp"})[0], 201)
            call("POST", "/projects/rp/rules", {"phrases": [
                {"id": "s1", "part": "soprano", "start": 0, "end": 8,
                 "allowed_range": [-2, 2]}], "constraints": []})
            _, r = call("POST", "/projects/rp/recordings",
                        {"phrase_id": "s1", "transposition": 0, "beat_version": 1,
                         "receipt_key": "rp-sa"})
            sa = r["recording_id"]
            code, cl = call("POST", "/projects/rp/cutlists", {"cutlist_id": "rcl", "segments": [
                {"track": "soprano", "recording_id": sa, "src_start": 0, "src_end": 8,
                 "out_start": 0}]})
            self.assertEqual(code, 201)
            d0 = cl["draft"]["draft_id"]
            code, sub = call("POST", "/projects/rp/cutlists/rcl/submit", {
                "base_draft_id": d0,
                "changes": [{"seg_no": 1, "src_start": 0, "src_end": 4, "out_start": 12}]})
            self.assertEqual(code, 201)
            self.assertEqual(sub["revision"], 2)
            code, iss = call("POST", "/projects/rp/cutlists/rcl/sign",
                             {"issue_no": "ISS-RESTART"})
            self.assertEqual(code, 201, iss)
        finally:
            httpd.shutdown()
            httpd.server_close()
            srv.DB.close()

        # 模拟重启：同一路径重新打开数据库
        httpd2 = srv.make_server(0, dbpath)
        port2 = httpd2.server_address[1]
        th2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        th2.start()
        try:
            def call2(method, path, body=None):
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(f"http://127.0.0.1:{port2}{path}", data=data,
                                             method=method,
                                             headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req) as r:
                        return r.status, json.loads(r.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            code, lst = call2("GET", "/projects/rp/cutlists/rcl/drafts")
            self.assertEqual([d["revision"] for d in lst["drafts"]], [1, 2])
            code, cur = call2("GET", "/projects/rp/cutlists/rcl")
            self.assertEqual(code, 200)
            self.assertEqual(cur["draft"]["segments"][0]["out_start"], 12)
            code, rel = call2("GET", "/issues/ISS-RESTART/release")
            self.assertEqual(code, 200, rel)
            # 重启后可继续办理：再提交一稿并签发新编号
            cur_id = cur["current_draft_id"]
            # 首次提交把原 #1 切成两块：#1=[0,4)（已移到 12），#2=[4,8) 原位
            code, sub2 = call2("POST", "/projects/rp/cutlists/rcl/submit", {
                "base_draft_id": cur_id,
                "changes": [{"seg_no": 2, "src_start": 4, "src_end": 8, "out_start": 20}]})
            self.assertEqual(code, 201, sub2)
            self.assertEqual(sub2["revision"], 3)
            code, iss2 = call2("POST", "/projects/rp/cutlists/rcl/sign",
                               {"issue_no": "ISS-RESTART-2"})
            self.assertEqual(code, 201, iss2)
            code, hist = call2("GET", "/projects/rp/cutlists/rcl/issues")
            self.assertEqual(len(hist["issues"]), 2)
        finally:
            httpd2.shutdown()
            httpd2.server_close()
            srv.DB.close()
            srv.DB = old_db


if __name__ == "__main__":
    unittest.main(verbosity=2)
