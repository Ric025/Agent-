"""长任务和并行阅读的核对依据是本轮实际落账的读取结果。"""
from __future__ import annotations

import json
import unittest

from agent import filecontext, visualnotes
from helpers import Case, HAS_LG, LG_SKIP


class RejectedRead(Case):
    """即使模型先请求了不支持的参数，恢复也能对账。失败记录绝不能变成已读证据。"""
    def check(self, factory):
        from realmodel import batch_reading
        from agent.store import digest_of
        e = factory([
            {"content": "", "tool_calls": [("read_file", {"path": "清单.txt", "not_an_arg": 2})]},
            {"content": "", "tool_calls": [("read_file", {"path": "清单.txt"})]},
            {"content": "已核对 9478。"}], mode="full")
        e.write("清单.txt", "工单编号 9478")
        sid = e.start("查看工单")
        self.assertTrue(e.rt.wait_idle(sid, 8))
        failed, ok = e.results(sid)
        self.assertFalse(failed["ok"])
        self.assertTrue(ok["ok"])
        self.assertTrue(failed["action_id"], "被拒读件缺少审计编号")
        self.assertNotEqual(ok["action_id"], failed["action_id"])
        receipt = e.rt.store.action(failed["action_id"])
        self.assertEqual(receipt["state"], "failed")
        self.assertIs(receipt["result"]["executed"], False)
        self.assertEqual(receipt["digest"], digest_of("read_file", receipt["args"], receipt["revision"]))
        started = [x["payload"]["action_id"] for x in e.events(sid, ("tool_started",))]
        self.assertEqual(started, [ok["action_id"]])
        rows = batch_reading.ledger(e.rt.store, sid, batch_reading.Wire())["read_actions"]
        self.assertEqual([row["id"] for row in rows], [failed["action_id"], ok["action_id"]])
        self.assertEqual([row["ok"] for row in rows], [0, 1])

    def test_builtin_rejected(self):
        self.check(self.env)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_graph_rejected(self):
        self.check(self.lg_env)


class ReadLedger(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([], mode="full")
        self.sid = self.e.new_session()

    @property
    def store(self):
        return self.e.rt.store

    def request(self, *files):
        return self.store.add_event(self.sid, "user_message", {
            "text": "逐份核对全文并抄录编号", "files": list(files)})["seq"]

    def result(self, path, *, sid=None, tool="read_file", ok=True, image=False, tail="", source_version=None, **data):
        payload = {"tool": tool, "ok": ok,
                   "content": json.dumps({"path": path, **data}, ensure_ascii=False) + tail}
        if image:
            payload["image"] = "data:image/png;base64,YQ=="
            if type(image) is int and image > 1:
                payload["images"] = [payload["image"]] * image
        if source_version:
            payload["source_version"] = source_version
        return self.store.add_event(sid or self.sid, "tool_result", payload)["seq"]

    def notice(self, upto=None):
        return filecontext.coverage_notice(self.store, self.sid, upto or self.store.last_seq() + 1, "全部读完")

    def progress(self, upto=None):
        return filecontext.with_progress("摘要", self.store, self.sid, upto or self.store.last_seq())

    def spawn(self):
        a = self.store.add_action(self.sid, 1, "call", "spawn_agent", {"tasks": ["分头查阅"]}, "read", "running")
        self.store.add_event(self.sid, "tool_started", {
            "tool": a["tool"], "action_id": a["id"], "call_id": a["call_id"]})
        return a["id"]

    def child(self, aid, **kwargs):
        fields = dict(kind="sub", parent_id=self.sid, meta={"parent_action_id": aid})
        fields.update(kwargs)
        sid = self.store.add_session(self.e.ws["id"], **fields)["id"]
        self.store.add_event(sid, "user_message", {"text": "读原件"})
        self.store.set_session(sid, status="done")
        return sid

    def finish(self, aid, ok=True):
        result = {"ok": ok, "content": '{"report":"所有文件全都看过了，编号 111111"}'}
        self.store.set_action(aid, "done" if ok else "failed", result)
        return self.store.add_event(self.sid, "tool_result", {
            "tool": "spawn_agent", "action_id": aid, "call_id": "call", **result})["seq"]

    def test_frame_numbers_without_matching_image_bytes_are_not_evidence(self):
        name = "批次.tif"
        self.request(name)
        self.result(name, page="1–3", pages=3, view_pages=[1, 2, 3], image=True)
        self.assertIn(name, str(self.notice()))
        self.result(name, page=3, pages=3, view_pages=[3], image=False)
        self.result(name + "#1", page=1, pages=3, view_pages=[1], image=True)
        self.result(name + "#2", page=2, pages=3, view_pages=[2], image=True)
        self.assertIn(name, str(self.notice()))
        self.result(name + "#3", page=3, pages=3, view_pages=[3], image=True)
        self.assertIsNone(self.notice())

    def test_later_pdf_text_does_not_clear_missing_scan_or_unmatched_page_images(self):
        name = "混排.pdf"
        self.request(name)
        self.result(name, pages=5, offset=0, text="页眉甲", view_pages=[1], image=True, unread_pages=[2],
                    note="第 2 页画不成图", truncated=True, next_offset=3)
        self.result(name, pages=5, offset=3, text="乙丙", view_pages=[3, 4], image=True, truncated=True, next_offset=5)
        self.result(name, pages=5, offset=5, text="末页", total_chars=7)
        self.assertIn("#2", str(self.notice()))
        self.result(name + "#2", pages=5, page=2, view_pages=[2], image=True)
        self.assertIn("#3", str(self.notice()))
        self.result(name + "#3", pages=5, page=3, view_pages=[3], image=False)
        self.assertIn("#3", str(self.notice()))
        self.result(name + "#3", pages=5, page=3, view_pages=[3], image=True)
        self.assertIn("#4", str(self.notice()))
        self.result(name + "#4", pages=5, page=4, view_pages=[4], image=True)
        self.assertIsNone(self.notice())

    def test_word_picture_indices_alone_do_not_complete_a_document(self):
        name = "材料.docx"
        self.request(name)
        self.result(name, offset=0, text="正文", total_chars=2, pictures=2, view_pictures=[1, 2], image=True)
        self.assertIn(name, str(self.notice()))
        for i in (1, 2):
            self.result(name + "#图%d" % i, pictures=2, view_pictures=[i], image=True)
        self.assertIsNone(self.notice())

    def test_single_page_ocr_text_does_not_verify_every_frame(self):
        name = "确认单.tif"
        self.request(name)
        self.result(name, page=1, pages=3, text="甲", offset=0, total_chars=1)
        self.result(name + "#3", page=3, pages=3, text="丙", offset=0, total_chars=1)
        self.assertIn("缺第 2 页", str(self.notice()))
        self.result(name + "#2", page=2, pages=3, text="乙", offset=0, total_chars=1)
        self.assertIsNone(self.notice())

    def test_numeric_suffix_for_text_does_not_create_a_phantom_second_document(self):
        path = "明细.md"
        start = self.request(path)
        self.result(path, offset=0, text="编号 12", total_chars=10, truncated=True)
        call = self.store.add_action(self.sid, 1, "text2", "read_file", {"path": path + "#5", "offset": 5}, "read")
        self.store.set_action(call["id"], "done")
        self.store.add_event(self.sid, "tool_result", {
            "tool": "read_file", "ok": True, "call_id": "text2", "action_id": call["id"],
            "content": json.dumps({"path": path, "text": "345", "offset": 5, "total_chars": 10, "truncated": True})})
        self.assertIn("offset=8", self.notice())
        self.assertNotIn(path + "#5", self.notice())
        self.result(path, offset=8, text="67", total_chars=10)
        self.assertIsNone(self.notice())
        self.assertEqual(visualnotes._records(self.store, self.sid, start)[0][path], {"1234567"})
        self.assertEqual(self.store.action(call["id"])["args"]["path"], path + "#5")

    def test_wrong_tool_for_tsv_does_not_lose_the_next_text_offset(self):
        path = "出库明细.tsv"
        self.request(path)
        self.result(path, text="12345", offset=0, total_chars=10, truncated=True)
        self.result(path, tool="excel_inspect", ok=False)
        self.assertIn("offset=5", self.notice())
        self.result(path, text="67890", offset=5, total_chars=10)
        self.result(path, tool="excel_read", ok=False)
        self.assertIsNone(self.notice())
        self.result(path, ok=False)
        self.assertIn("读取失败", self.notice())

    def test_long_text_resume_summary_and_visible_notice_share_real_gap_after_restart(self):
        path = "逐条.txt"
        start = self.request(path)
        for pos in range(144):
            if pos == 3:
                continue
            self.result(path, offset=pos * 4, text="私密原文", total_chars=576 if pos == 143 else None,
                        truncated=pos < 143)
        cutoff = self.store.last_seq()
        self.e.restart()
        self.assertIn("offset=12", self.notice())
        progress = self.progress()
        self.assertIn("offset=12", progress)
        self.assertNotIn("私密原文", progress)
        _, note, meta = filecontext.review(self.e.rt, self.sid, "全部读完", {"read_file"})
        self.assertIn("offset=12", note)
        self.assertEqual(meta["resume_at"], (start, path, 12))
        reply = self.e.rt.emit(self.sid, "assistant_message", {"content": "全部读完"})
        notices = [ev["payload"] for ev in self.e.events(self.sid, ("notice",)) if ev["payload"].get("file_coverage")]
        self.assertEqual([(v["msg_seq"], v["text"]) for v in notices], [(reply["seq"], self.notice())])
        self.result(path, offset=12, text="私密原文", total_chars=None, truncated=True)
        self.assertIn("offset=12", self.progress(cutoff))
        self.assertIsNone(self.notice())
        self.assertNotIn("续读", self.progress())
        self.e.rt.emit(self.sid, "assistant_message", {"content": "全部读完"})
        self.assertEqual(len(self.e.events(self.sid, ("notice",))), 1)

    def test_more_than_128_all_pages_pictures_and_rows_allow_out_of_order_gap_repair(self):
        self.request("扫描.pdf", "报表.xlsx", "正文.docx")
        self.result("正文.docx", offset=0, text="完整", total_chars=2, pictures=144, view_pictures=[1], image=True)
        self.result("报表.xlsx", tool="excel_inspect", sheets=[{"name": "第一表", "rows": 144, "sample": [[1]]},
                                                               {"name": "第二表", "rows": 1, "sample": []}])
        for n in range(1, 145):
            if n == 2:
                continue
            self.result("扫描.pdf#%d" % n, pages=144, page=n, view_pages=[n], image=True)
            self.result("报表.xlsx", tool="excel_read", start=n, sheet="第一表", records=[[n]], total_rows=144)
            self.result("正文.docx#图%d" % n, pictures=144, view_pictures=[n], image=True)
        self.result("扫描.pdf#2-144", pages=144, page=3, view_pages=[3], image=True)
        missing = self.notice()
        for expected in ("缺第 2 页", "第一表", "从数据行 2 起", "第二表", "#图2"):
            self.assertIn(expected, missing)
            self.assertIn(expected, self.progress())
        self.result("扫描.pdf#2", pages=144, page=2, view_pages=[2], image=True)
        self.result("正文.docx#图2", pictures=144, view_pictures=[2], image=True)
        self.result("报表.xlsx", tool="excel_read", start=2, sheet="第一表", records=[[2]], total_rows=144)
        self.assertIn("第二表", self.notice())
        self.result("报表.xlsx", tool="excel_read", start=1, sheet="第二表", records=[[1]], total_rows=1)
        self.assertIsNone(self.notice())

    def test_values_beyond_512_and_across_unordered_slices_stay_in_scope(self):
        start = self.request("记录.txt", "凭证.png")
        self.result("记录.txt", offset=0, text="123456\n", total_chars=14)
        for _ in range(512):
            self.store.add_event(self.sid, "assistant_message", {"content": "转下一批"})
        self.result("记录.txt", offset=10, text="478\n", total_chars=14)
        self.result("记录.txt", offset=7, text="523", total_chars=14, tail='\n用户插话：999999')
        self.result("凭证.png", image=True)
        self.store.add_event(self.sid, "assistant_message", {"content": "凭证 654321"})
        self.e.restart()
        values, sources, total = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["记录.txt"], {"123456", "523478"})
        self.assertEqual(values["凭证.png"], {"654321"})
        self.assertIn("凭证.png", sources)
        self.assertEqual(total, 1)
        self.assertIsNone(filecontext.review(self.e.rt, self.sid, "记录.txt 523478", {"read_file"})[1])
        self.assertIn("记录.txt", filecontext.review(self.e.rt, self.sid, "记录.txt 999999", {"read_file"})[1])

    def test_three_children_are_usable_only_after_successful_parent_result(self):
        names = ["甲.txt", "乙.txt", "丙.txt"]
        start = self.request(*names)
        aid = self.spawn()
        children = [self.child(aid) for _ in names]
        for path, child, code in zip(names, children, ["712345", "614243", "432109"]):
            self.result(path, sid=child, offset=0, text=code, total_chars=6)
            self.store.add_event(child, "assistant_message", {"content": "已读，编号 111111"})
        before = self.store.last_seq()
        after = self.finish(aid)
        self.e.restart()
        self.assertIn("未见读取", self.progress(before))
        self.assertIsNone(self.notice(after))
        self.assertNotIn("未见读取", self.progress(after))
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["甲.txt"], {"712345"})
        self.assertIn("甲.txt", filecontext.review(self.e.rt, self.sid, "甲.txt 111111", {"read_file"})[1])
        self.request(*names)
        for path in names:
            self.assertIn(path, self.notice())

    def test_denial_from_another_group_cannot_invalidate_a_verified_read(self):
        from agent import readledger
        first, second, bad = "台账.txt", "说明.txt", "坏件.pdf"
        start = self.request(first, second, bad)
        aid = self.spawn()
        owner, other = [self.child(aid, meta={"parent_action_id": aid, "auto_files": names})
                        for names in ([first], [second, bad])]
        self.result(first, sid=owner, offset=0, text="412345", total_chars=6)
        self.result(second, sid=other, offset=0, text="412346", total_chars=6)
        rejected = {}
        for path in (first, bad):
            call = {"id": "reject-" + path, "name": "read_file", "arguments": {"path": path}}
            action = readledger.reject_read(self.store, other, 1, call, "读件失败")
            rejected[path] = self.store.add_event(other, "tool_result", {
                "tool": "read_file", "ok": False, "content": "读件失败",
                "call_id": call["id"], "action_id": action["id"]})["seq"]
        after = self.finish(aid)
        self.e.restart()
        rows = list(readledger.reads(self.store, self.sid, start, after))
        self.assertEqual([r["seq"] for r in rows if not r["success"]], [rejected[bad]])
        self.assertEqual({r["data"]["path"] for r in rows if r["success"]}, {first, second})
        own = list(readledger.reads(self.store, other, 0, after))
        self.assertEqual({r["seq"] for r in own if not r["success"]}, set(rejected.values()))
        self.assertNotIn(first, self.notice(after))
        self.assertIn(bad, self.notice(after))

    def test_unassigned_evidence_cannot_fill_a_sibling_gap(self):
        from agent import readledger
        start = self.request("单据.pdf", "缺件.txt")
        aid = self.spawn()
        child = self.child(aid, meta={"parent_action_id": aid, "auto_files": ["单据.pdf"]})
        ok = self.result("单据.pdf#1", sid=child, page=1, pages=1, text="412347")
        self.result("缺件.txt", sid=child, offset=0, text="412348", total_chars=6)
        after = self.finish(aid)
        self.assertEqual([r["seq"] for r in readledger.reads(self.store, self.sid, start, after)], [ok])
        self.assertIn("缺件.txt", self.notice(after))

    def test_truncated_parent_receipt_is_not_a_complete_delivery(self):
        self.request("甲.txt")
        aid = self.spawn()
        self.result("甲.txt", sid=self.child(aid), offset=0, text="内容", total_chars=2)
        self.store.set_action(aid, "done", {"ok": True, "truncated": True})
        self.store.add_event(self.sid, "tool_result", {"action_id": aid, "tool": "spawn_agent", "ok": True,
                                                       "content": "只返回一部分", "truncated": True})
        self.assertIn("甲.txt", self.notice())

    def test_only_verified_subtasks_may_fill_a_parent_gap(self):
        path = "汇总.txt"
        self.request(path)
        aid = self.spawn()
        other = self.e.new_session()
        for fields in (dict(kind="task"), dict(parent_id=other), dict(meta={}), dict(meta={"parent_action_id": "bad"})):
            self.result(path, sid=self.child(aid, **fields), offset=0, text="全表", total_chars=2)
        failed = self.child(aid)
        self.result(path, sid=failed, offset=0, text="全表", total_chars=2)
        self.store.set_session(failed, status="failed")
        child = self.child(aid)
        self.result(path, sid=child, offset=0, text="全表", total_chars=2, ok=False)
        self.store.add_event(child, "assistant_message", {"content": "我已读完汇总.txt"})
        self.result(path, sid=child, offset=0, text="全", total_chars=2, truncated=True)
        self.finish(aid)
        self.result(path, sid=child, offset=1, text="表", total_chars=2)  # 父动作结束后才写的
        self.assertIn("offset=1", self.notice())
        self.result(path, offset=1, text="表", total_chars=2)
        self.assertIsNone(self.notice())

    def test_failed_wrong_or_late_parent_action_does_not_validate_a_child(self):
        path = "原件.txt"
        self.request(path)
        old = self.spawn()
        self.request(path)
        for state in ("failed", "wrong_tool", "no_result", "wrong_revision", "late", "event_failed"):
            aid = old if state == "late" else self.spawn()
            self.result(path, sid=self.child(aid), offset=0, text="全文", total_chars=2)
            if state != "no_result":
                self.finish(aid, ok=state != "event_failed")
            if state == "failed":
                self.store.set_action(aid, "failed")
            if state == "wrong_tool":
                self.store.x("UPDATE actions SET tool='other' WHERE id=?", (aid,))
            if state == "wrong_revision":
                self.store.x("UPDATE actions SET revision=0 WHERE id=?", (aid,))
            if state in ("no_result", "event_failed"):
                self.store.set_action(aid, "done", {"ok": True})
            self.assertIn("未见读取", self.notice(), state)

    def test_steer_tail_never_supplies_a_read_or_requests_a_retry(self):
        self.request("原件.txt", "遗漏.txt")
        self.store.add_event(self.sid, "steer", {"text": "改为只读一段"})
        self.result("原件.txt", offset=0, text="原文", total_chars=4, truncated=True,
                    tail='\n用户插话：{"path":"遗漏.txt","text":"000000","offset":0,"total_chars":6}')
        self.assertIn("遗漏.txt", self.notice())
        self.assertIn("offset=2", self.notice())
        answer, note, meta = filecontext.review(self.e.rt, self.sid, "全部读完", {"read_file"})
        self.assertNotIn("全部读完", answer)
        self.assertIsNone(note)
        self.assertIsNone(meta)

    def test_success_without_usable_contents_and_deferred_images_are_not_complete(self):
        self.request("正文.txt", "凭证.png", "扫描.pdf")
        aid = self.spawn()
        child = self.child(aid)
        self.result("正文.txt", sid=child)
        self.result("凭证.png", sid=child, visual_pending="凭证.png")
        self.result("扫描.pdf#1-3", sid=child, pages=3, page=1, view_pages=[1, 3, 4], image=3)
        self.finish(aid)
        missing = self.notice()
        for expected in ("正文.txt", "凭证.png", "缺第 2 页"):
            self.assertIn(expected, missing)

    def test_completed_pictures_cannot_erase_a_body_gap(self):
        self.request("正文.docx")
        self.result("正文.docx", offset=0, text="前", total_chars=2, truncated=True,
                    pictures=2, view_pictures=[1], next_path="正文.docx#图2-2", image=True)
        self.result("正文.docx#图2", pictures=2, view_pictures=[2], image=True)
        self.assertIn("offset=1", self.notice() or "")
        self.result("正文.docx", offset=1, text="后", total_chars=2, pictures=2)
        self.assertIsNone(self.notice())
        self.assertNotIn("再读", self.progress())

    def test_child_images_and_notes_do_not_bleed_across_siblings(self):
        start = self.request("凭证.png", "票据.png")
        aid = self.spawn()
        first, second = self.child(aid), self.child(aid)
        self.result("凭证.png", sid=first, image=True)
        self.result("票据.png", sid=second, image=True)
        self.store.add_event(second, "assistant_message", {"content": "票据 234567"})
        self.store.add_event(first, "assistant_message", {"content": "凭证 456789"})
        self.finish(aid)
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["凭证.png"], {"456789"})
        self.assertEqual(values["票据.png"], {"234567"})
        _, note, _ = filecontext.review(self.e.rt, self.sid, "凭证.png 234567\n票据.png 234567", {"read_file"})
        self.assertIn("凭证.png", note)
        self.assertNotIn("票据.png", note)

    def test_copied_action_cannot_certify_another_turn_or_another_attachment(self):
        path = "原件.txt"
        self.request(path)
        a = self.store.add_action(self.sid, 1, "old", "read_file", {"path": path}, "read", "done")
        self.request(path)
        self.store.add_event(self.sid, "tool_result", {
            "tool": "read_file", "action_id": a["id"], "call_id": "old", "ok": True,
            "content": json.dumps({"path": path, "offset": 0, "total_chars": 6, "text": "111111"})})
        self.assertIn("未见读取", self.notice() or "")
        start = self.request(path)
        aid = self.spawn()
        child = self.child(aid)
        a = self.store.add_action(child, 1, "child", "read_file", {"path": "另一份.txt"}, "read", "done")
        self.store.add_event(child, "tool_result", {
            "tool": "read_file", "action_id": a["id"], "call_id": "child", "ok": True,
            "content": json.dumps({"path": path, "offset": 0, "total_chars": 6, "text": "222222"})})
        self.finish(aid)
        self.assertIn("未见读取", self.notice() or "")
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertNotIn(path, values)

    def test_child_that_spans_a_steer_is_not_used_for_the_new_instruction(self):
        self.request("原件.txt")
        aid = self.spawn()
        self.result("原件.txt", sid=self.child(aid), text="上版", offset=0, total_chars=2)
        self.store.add_event(self.sid, "steer", {"text": "已换成新版本，请以新版本为准"})
        self.finish(aid)
        self.assertIn("未见读取", self.notice() or "")
        self.assertIsNone(filecontext.review(self.e.rt, self.sid, "全部读完", {"read_file"})[1])
        new = self.spawn()
        self.result("原件.txt", sid=self.child(new), text="新版", offset=0, total_chars=2)
        self.finish(new)
        self.assertIsNone(self.notice())

    def test_old_turn_lookup_stops_at_next_user_even_when_the_ledger_has_moved_on(self):
        from agent import readledger
        start = self.request("凭证.png")
        self.result("凭证.png", image=True)
        self.store.add_event(self.sid, "assistant_message", {"content": "凭证 654321"})
        self.request("凭证.png")
        aid = self.spawn()
        self.result("凭证.png", sid=self.child(aid), offset=0, text="111111", total_chars=6)
        self.result("凭证.png", offset=0, text="222222", total_chars=6)
        self.finish(aid)
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["凭证.png"], {"654321"})
        self.assertEqual(readledger.children(self.store, self.sid, start, self.store.last_seq()), {})

    def test_cancelled_active_and_unrelated_children_do_not_supply_identifiers(self):
        start = self.request("凭证.txt")
        aid = self.spawn()
        for state in ("cancelled", "paused", "running", "failed"):
            child = self.child(aid)
            self.result("凭证.txt", sid=child, offset=0, text="999999", total_chars=6)
            self.store.set_session(child, status=state)
        other_workspace = self.store.add_workspace("另一个空间", self.e.root)
        child = self.child(aid)
        self.store.set_session(child, workspace_id=other_workspace["id"])
        self.result("凭证.txt", sid=child, offset=0, text="888888", total_chars=6)
        self.finish(aid)
        self.assertIn("未见读取", self.notice())
        self.assertNotIn("凭证.txt", visualnotes._records(self.store, self.sid, start)[0])

    def test_child_can_finish_its_last_visible_image_after_continuing_text(self):
        start = self.request("正文.docx", "正文.txt")
        aid = self.spawn()
        child = self.child(aid)
        self.result("正文.docx", sid=child, image=True, text="编号 224466", offset=0, total_chars=9,
                    pictures=1, view_pictures=[1])
        self.store.add_event(child, "assistant_message", {"content": "", "tool_calls": [{"name": "read_file"}]})
        self.result("正文.txt", sid=child, text="编号 321456", offset=0, total_chars=9)
        self.store.add_event(child, "assistant_message", {"content": "正文.txt 321456\n正文.docx 224466、987654",
                                                         "tool_calls": []})
        self.finish(aid)
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["正文.docx"], {"224466", "987654"})
        self.assertEqual(values["正文.txt"], {"321456"})

    def test_only_conflicting_child_image_can_be_checked_again_once(self):
        from agent import reading, readledger
        from agent.tools import fs
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from test_doctext import png
        rt, store = self.e.rt, self.store
        photo, other = "原图.png", "核算.txt"
        path = Path(self.e.root, photo)
        path.write_bytes(png())
        store.add_event(self.sid, "user_message", {"text": "逐份核对全文，每份文件一行，写出文件名，按出现顺序抄录所有编号。",
                                                   "files": [photo, other]})
        store.add_event(self.sid, "assistant_message", {"auto_groups": [[photo], [other]], "content": ""})
        aid = self.spawn()
        child = self.child(aid)
        store.add_event(child, "tool_result", {"tool": "read_file", "ok": True, "source_local": True,
                        "source_version": readledger.version(path), "image": "data:image/png;base64,YQ==",
                        "content": json.dumps({"path": photo, "view_pages": [1], "pages": 1, "page": 1})})
        store.add_event(child, "assistant_message", {"content": "原图.png 编号 12345", "tool_calls": [{"name": "read_file"}]})
        self.result(other, sid=child, text="编号 773100", offset=0, total_chars=9)
        answer = "原图.png 编号 112345\n核算.txt 编号 773100\n已全部读完"
        store.add_event(child, "assistant_message", {"content": answer})
        self.finish(aid)
        ctx = SimpleNamespace(rt=rt, sid=self.sid, root=self.e.root, cfg=rt.cfg, store=store, is_sub=False)

        def check(key, body=answer, closed=True):
            return reading.check_reply(ctx, body, [], {"read_file"}, set(), key, report_only=closed)

        with patch.object(fs, "_sees", return_value=True):
            for key in ("args", "arguments"):
                _, call, note, meta = check(key)
                self.assertEqual(call, {"name": "read_file", key: {"path": photo}, "id": None})
                self.assertEqual(meta["image_recheck"], photo)
                self.assertIsNone(note)
            self.assertIsNone(check("args", closed=False)[1])
            self.assertIsNone(check("args", answer.replace("112345", "12345"))[1])
            with patch.object(fs, "_sees", return_value=False):
                self.assertIsNone(check("args")[1])
            with patch.object(store, "tool_setting", return_value="ask"):
                self.assertIsNone(check("args")[1])
            store.add_event(self.sid, "assistant_message", {"image_recheck": photo, "content": ""})
            self.assertIsNone(check("args")[1])
            path.write_bytes(png() + b"changed")
            body, call, _, meta = check("args")
            self.assertIsNone(call)
            self.assertIn("版本", body)

    def test_unusual_child_value_only_selects_an_original_for_a_single_review(self):
        from agent import reading, readledger, delegation
        from agent.tools import fs
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from test_doctext import png
        rt, store = self.e.rt, self.store
        names = ["甲.png", "乙.png", "丙.png"]
        rows = ["甲.png 10078002、10078003、10078004", "乙.png 21671005、21671006、21671007",
                "丙.png 31078008、3707809、31078010"]
        text = "逐份核对全文，每份文件一行，写出文件名，按出现顺序抄录所有编号。"
        store.add_event(self.sid, "user_message", {"text": text, "files": names})
        store.add_event(self.sid, "assistant_message", {"auto_groups": [names[:2], names[2:]], "content": ""})
        aid = self.spawn()
        child = self.child(aid)
        for name, line in zip(names, rows):
            path = Path(self.e.root, name)
            path.write_bytes(png())
            store.add_event(child, "tool_result", {"tool": "read_file", "ok": True, "source_local": True,
                            "source_version": readledger.version(path), "image": "data:image/png;base64,YQ==",
                            "content": json.dumps({"path": name, "view_pages": [1], "pages": 1, "page": 1})})
            store.add_event(child, "assistant_message", {"content": line, "tool_calls": [{"name": "read_file"}]})
        answer = "\n".join(rows)
        store.add_event(child, "assistant_message", {"content": answer})
        self.finish(aid)
        ctx = SimpleNamespace(rt=rt, sid=self.sid, root=self.e.root, cfg=rt.cfg, store=store, is_sub=False)

        def check(closed=True):
            return reading.check_reply(ctx, answer, [], {"read_file"}, set(), "args", report_only=closed)

        with patch.object(fs, "_sees", return_value=True):
            self.assertIsNone(check(False)[1])
            with patch.object(store, "tool_setting", return_value="ask"):
                self.assertEqual(check()[:3], (answer, None, None))
            body, call, note, meta = check()
            self.assertEqual((body, note), ("", None))
            self.assertEqual(call, {"name": "read_file", "args": {"path": names[2]}, "id": None})
            self.assertEqual(meta, {"image_recheck": names[2]})
            store.add_event(self.sid, "assistant_message", {**meta, "content": ""})
            self.result(names[2], image=True, pages=1, view_pages=[1], source_version=readledger.version(path))
            hint, closed = delegation.guidance(ctx)
            self.assertTrue(closed)
            self.assertIn("逐位", hint)
            self.assertNotIn("3707809", hint)
            self.assertEqual(check()[:3], (answer, None, None))  # 确实不等长时保留原值，绝不填位。

    def test_photo_report_requires_correct_order_and_multiplicity(self):
        photo = "发货单.png"
        text = "逐份核对全文，每份文件一行，写出文件名，按出现顺序抄录所有编号。"
        self.store.add_event(self.sid, "user_message", {"text": text, "files": [photo]})
        aid = self.spawn()
        child = self.child(aid)
        self.result(photo, sid=child, image=True, pages=1, view_pages=[1])
        original = "发货单.png 022011、022012、022011"
        self.store.add_event(child, "assistant_message", {"content": original})
        self.finish(aid)

        def submit(line):
            return filecontext.review(self.e.rt, self.sid, line, {"read_file"})

        self.assertEqual(submit(original), (original, None, None))
        for changed in ("发货单.png 022011、022012", "发货单.png 022011、022011", "发货单.png 022011、022011、022012",
                        "发货单.png 022011、022012、022011、022011"):
            with self.subTest(changed=changed):
                _, note, meta = submit(changed)
                self.assertTrue(note)
                self.assertEqual(meta["recheck_at"][1], photo)
        # 员工亲自要求汇总、去重时不套用原序抄录规则。
        self.store.add_event(self.sid, "user_message", {"text": text + "编号去重。", "files": [photo]})
        aid = self.spawn()
        child = self.child(aid)
        self.result(photo, sid=child, image=True, pages=1, view_pages=[1])
        self.store.add_event(child, "assistant_message", {"content": original})
        self.finish(aid)
        self.assertIsNone(submit("发货单.png 022011、022012")[1])

    def test_variable_id_lengths_are_not_a_reason_to_guess_or_reread_everything(self):
        paths = ["a.png", "b.png", "c.png"]
        rows = ["a.png 00401、00402、00403", "b.png 00404、00405、00406", "c.png 00407、00408、0049"]
        test = visualnotes._single_outlier
        self.assertEqual(test("\n".join(rows), paths), paths[-1])
        self.assertIsNone(test("\n".join(rows[1:]), paths[1:]))
        self.assertIsNone(test("\n".join(rows).replace("00407", "0047"), paths))
        self.assertIsNone(test("\n".join(rows).replace("0049", "00049"), paths))
        self.assertIsNone(test("\n".join(rows).replace("0049", "0000049"), paths))
        self.assertIsNone(test("\n".join(rows).replace("00407、", ""), paths))
        self.assertIsNone(test("\n".join(rows), paths[:2] + ["x/c.png", "y/c.png"]))

    def test_a_failed_file_must_not_erase_the_other_verified_row_after_review(self):
        good, bad = "发货说明.txt", "附件.bmp"
        self.store.add_event(self.sid, "user_message", {
            "text": "逐份核对材料全文，按出现顺序抄录全部编号（CODE）原值。每份文件单独一行，写出文件名和所有编号。说明缺口。",
            "files":[good,bad]})
        body = "CODE 01   009875\nCODE 02   015514\nCODE 03   009875"
        self.result(good, offset=0, total_chars=len(body), text=body)
        self.result(bad, ok=False)
        def review(answer):
            return filecontext.review(self.e.rt, self.sid, answer, {"read_file"}, retries={"file_values"})
        for record in ("发货说明.txt：009875、015514、009875（已读完）",
                       "**发货说明.txt**：全文已读完。009875、015514、009875",
                       "发货说明.txt（已读完）：009875, 015514, 009875"):
            with self.subTest(record=record):
                shown,note,meta = review(record + "\n附件.bmp：读取失败\n全部读完。")
                self.assertIsNone(note)
                self.assertEqual(visualnotes._row_numbers(shown, good), ["009875","015514","009875"], shown)
                self.assertIn("附件.bmp", shown)
                self.assertNotIn("全部读完",shown)
        for wrong in ["009875、015514", "009875、009875、015514", "009875、015514、009875、009875"]:
            shown,note,meta = review(good + "：" + wrong + "（已读完）\n附件.bmp：读取失败\n全部读完。")
            self.assertTrue(note or (meta or {}).get("file_warning"))
            self.assertNotIn("全部读完",shown)
        shown,_,_ = review(good + "：009875、015514、009875（已读完）\n附件.bmp：999999\n全部读完。")
        self.assertNotIn("999999",shown)

    def test_full_length_and_code_count_do_not_remove_verified_child_rows_when_a_neighbor_failed(self):
        good, broken = "上传/交接说明.txt", "上传/损坏.bmp"
        source = "CODE 01   009875\n" + "包装与数量已复核\n" * 1800 + "CODE 02   015514\nCODE 03   009875\n"
        aid = self.spawn()
        sid = self.child(aid, meta={"parent_action_id": aid, "auto_files": [good, broken]})
        self.store.add_event(sid, "user_message", {
            "text": ("请逐份核对这批材料的全文。每份材料有若干交接码（CODE），请按出现顺序抄录原值。"
                     "每份文件单独一行，写出含后缀的文件名和所有交接码。最后说明是否已全部读完和缺口。"),
            "files": [good, broken]})
        for pos in range(0, len(source), 6000):
            self.result(good, sid=sid, offset=pos, total_chars=len(source), text=source[pos:pos+6000])
        self.result(broken, sid=sid, ok=False)
        signed = "交接说明.txt：CODE 01 009875、CODE 02 015514、CODE 03 009875"
        variants = [signed + "（共 3 个交接码）", signed + "（全文 %d 字符已全部读完）" % len(source),
                    signed + " 已读完（共 %d 字符）" % len(source),
                    signed + "（已读完，offset 0 → 6000 → 12000）",
                    "交接说明.txt（共 3 个交接码）：009875、015514、009875"]
        for row in variants:
            with self.subTest(row=row):
                answer = "**核对结果**\n\n" + row + "\n\n损坏.bmp：读取失败，无法核实。\n全部读完。"
                shown, note, meta = filecontext.review(self.e.rt, sid, answer, {"read_file"}, retries={"file_values"})
                self.assertIsNone(note)
                self.assertEqual(visualnotes._row_numbers(shown, good), ["009875","015514","009875"], shown)
                self.assertIn("损坏.bmp", shown)
                self.assertNotIn("全部读完", shown)
                self.assertNotIn("共 3 个交接码", shown)
                self.assertNotIn("offset", shown)
        ans = "  " + signed + "（共 3 个交接码）\n损坏.bmp：读取失败。\n全部读完。"
        shown, _, _ = filecontext.review(self.e.rt, sid, ans, {"read_file"}, retries={"file_values"})
        self.assertEqual(visualnotes._row_numbers(shown, good), ["009875", "015514", "009875"])
        for row in (signed.replace("015514","005514"), signed + " 928322", signed + "（仅供示例）",
                    signed + " 存疑", signed + " 损坏.bmp"):
            self.assertFalse(visualnotes._verified_rows(row + " 已读完（共 22133 字符）", [good, broken], [broken],
                                                        {good:["009875","015514","009875"]}, {}))


    def test_never_restore_unchecked_or_ambiguous_rows(self):
        good, bad = "报表.txt", "存根.bmp"
        verified = {good:["001231","004563"]}
        row = "报表.txt：001231、004563（已读完）"
        check = visualnotes._verified_rows
        self.assertEqual(check(row,[good,bad],[bad],verified,{}),{row:"报表.txt：001231、004563"})
        for text in (row.replace("004563","001231"), row.replace("001231、",""), row + " 存根.bmp",
                     row + " 仅示例", row.replace("：","：009999、"), "来源说明 " + row):
            self.assertFalse(check(text,[good,bad],[bad],verified,{}))
        self.assertFalse(check(row,[good,bad],[bad],verified,{good:{1:1}}))
        self.assertFalse(check(row,[good,bad],[good],verified,{}))
        self.assertFalse(check(row,[good,bad,"其他/"+good],[bad],verified,{}))

    def test_qualified_summary_does_not_hide_another_unverified_file(self):
        body = "甲.png：097321\n乙.png：763002\n丙.png：损坏\n仅丙.png 无法核实，其余无缺口。"
        shown = filecontext._qualified(body, ["乙.png", "丙.png"])
        self.assertIn("097321", shown)
        self.assertIn("乙.png", shown)
        self.assertNotIn("763002", shown)
        self.assertNotIn("仅丙.png", shown)
        self.assertNotIn("其余无缺口", shown)

    def test_failed_inventory_does_not_say_omitted_rows_were_transcribed(self):
        body = ("甲.txt 001234\n乙.tsv 112233\n丙.bmp 无法打开\n"
                "丁.tif（已全部抄录，因篇幅此处不逐一列出，如需完整清单可单独提供）\n"
                "- 20 份文件中，交接码已按出现顺序抄录。\n"
                "- **1 份未能核实：丙.bmp**，原因为图片格式无法识别。\n")
        gaps = ["乙.tsv", "丙.bmp", "丁.tif"]
        shown = filecontext._qualified(body, gaps)
        for phrase in ("已全部抄录", "已按出现顺序抄录", "1 份未能核实", "不逐一列出", "112233"):
            self.assertNotIn(phrase, shown)
        for phrase in ("甲.txt 001234", "丁.tif", "丙.bmp", "图片格式无法识别"):
            self.assertIn(phrase, shown)
        self.assertEqual(shown, filecontext._qualified(shown, gaps))
        detached = "已全部抄录，因篇幅此处不逐一列出，如需完整清单可单独提供）"
        self.assertNotIn("不逐一列出", filecontext._qualified(body + detached, gaps))
        for phrase in ("已全部抄录", "交接码已按出现顺序抄录。", "所有文件均已抄录完毕"):
            self.assertTrue(filecontext._claimed(phrase))
        for phrase in ("其余交接码已抄录", "尚未全部抄录", "已抄录部分内容", "请按出现顺序抄录"):
            self.assertFalse(filecontext._claimed(phrase))

    def test_abandoned_or_flagged_visual_batch_is_not_verified_by_late_claim(self):
        start = self.request("一.png", "二.png")
        aid = self.spawn()
        child = self.child(aid)
        for path in ("一.png", "二.png"):
            self.result(path, sid=child, image=True)
            self.store.add_event(child, "assistant_message", {"content": "", "tool_calls": [{"name": "read_file"}]})
        self.store.add_event(child, "assistant_message", {"content": "一.png 123456\n二.png 666666",
                                                         "file_warning": "缺项", "tool_calls": []})
        self.finish(aid)
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertFalse(values)

    def test_scan_page_images_are_not_an_implicit_whole_document(self):
        self.request("扫描.pdf")
        self.result("扫描.pdf", pages=3, view_pages=[3], image=True)
        self.result("扫描.pdf#1-2", pages=3, page="1–2", view_pages=[1], image=True)
        self.assertIn("缺第 2 页", self.notice() or "")
        self.result("扫描.pdf#2", pages=3, page=2, view_pages=[2], image=True)
        self.assertIsNone(self.notice())

    def test_last_pages_are_visible_during_first_draft_but_old_rows_still_need_evidence(self):
        start = self.request("扫描.pdf")
        user = {"seq": start, "text": "逐份核对全文并按页抄录编号原值", "files": json.dumps(["扫描.pdf"])}
        numbers = [str(i * 111111) for i in range(1, 9)]
        for i in range(0, 8, 2):
            self.result("扫描.pdf", pages=8, image=True, view_pages=[i + 1, i + 2])
            if i != 6:
                self.store.add_event(self.sid, "assistant_message", {"content": "、".join(numbers[i:i+2])})
        def check(digits):
            return visualnotes.review(self.store, self.sid, user, "扫描.pdf " + "、".join(digits), ())
        self.assertIsNone(check(numbers))
        # 模型常在定稿开头先记末页，后面才是按文件汇总的完整一行。
        notes = "扫描.pdf（第 7 页）" + numbers[6] + "\n扫描.pdf（第 8 页）" + numbers[7]
        summary = "\n\n扫描.pdf " + "、".join(numbers)
        self.assertIsNone(visualnotes.review(self.store, self.sid, user, notes + summary, ()))
        for bad in (notes.replace(numbers[7], "999000") + summary, notes + summary.replace(numbers[0], "999000")):
            self.assertEqual(visualnotes.review(self.store, self.sid, user, bad, ())[2]["reason"], "image_values")
        for i in (0, 3, 5):
            wrong = numbers.copy()
            wrong[i] = "990099"
            self.assertEqual(check(wrong)[2]["reason"], "image_values")
        # 主模型汇总子报告时并没有亲眼看这些图。不能把末页留给主模型猜。
        self.store.add_event(self.sid, "assistant_message", {"content": "读完了"})
        self.assertEqual(check(numbers)[2]["reason"], "image_values")

    def test_one_line_per_file_retries_duplicate_whole_rows_not_page_notes(self):
        name = "附件/入库单.png"
        user = {"seq": self.request(name), "text": "逐份核对全文，按出现顺序抄录编号原值，每份文件一行写文件名。",
                "files": json.dumps([name])}
        self.result(name, pages=1, image=True, view_pages=[1])
        def check(reply, retries=()):
            return visualnotes.review(self.store, self.sid, user, reply, retries)
        row = "- **附件/入库单.png**：编号 001122、003344、001122。"
        notes = "- **附件/入库单.png**（第 1 页，共 1 页）：001122、003344、001122。\n\n逐份清单\n"
        self.assertIsNone(check(row))
        self.assertIsNone(check(notes.replace("、003344、001122", "") + row))
        self.assertIsNone(check("依据：" + notes + row))
        _, note, meta = check(notes + row)
        self.assertIn("重复", note)
        self.assertEqual(meta["reason"], "file_values")
        self.assertIn("file_warning", check(notes + row, ("file_values",))[2])
        self.assertIn("file_values", check(notes.replace("003344", "004455") + row)[2]["reason"])
        user["text"] = "逐份核对全文并按页抄录编号原值。"
        self.assertIsNone(check(notes + row))

    def test_unverified_child_cannot_leave_a_no_gaps_conclusion_in_its_report(self):
        missing = "扫描件.pdf"
        for claim in ("文本与扫描页图片逐页核对，无缺口。", "覆盖情况：不存在未核实项。",
                      "没有任何缺口。", "No gaps.", "无漏项。"):
            with self.subTest(claim=claim):
                self.assertTrue(filecontext._claimed(claim))
                adjusted = filecontext._qualified("原始记录.txt 110352\n扫描件.pdf 214788\n" + claim, [missing])
                self.assertIn("110352", adjusted)
                self.assertNotIn("214788", adjusted)
                self.assertNotIn(claim, adjusted)
        self.assertFalse(filecontext._claimed("其余 19 份均无缺口，另 1 份尚未核实。"))

    def test_scan_continuation_with_no_repeated_filename_belongs_to_the_delivered_pages(self):
        name = "上传/纸质凭证.pdf"
        start = self.request(name)
        user = {"seq": start, "text": "请逐份按出现顺序抄录编号原值，每份一行带文件名。",
                "files": json.dumps([name])}
        data = ["575776", "859345", "599199", "562182", "232361", "721157", "973924", "356385"]
        self.result(name, pages=8, image=True, view_pages=[1, 2],
                    images=["data:image/png;base64,YQ==", "data:image/png;base64,Yg=="])
        self.store.add_event(self.sid, "assistant_message", {
            "content": "第1页笔记：「上传/纸质凭证.pdf」第1页 — CODE 01 = 575776。\n"
                       "第2页：HANDOVER / FILE 14，CODE 02 = 859345。\n第99页：CODE 99 = 411111。\n"
                       "本轮耗时 322222 毫秒，继续。\n"})
        for i in range(2, 8):
            self.result(name, pages=8, image=True, view_pages=[i + 1])
            if i < 7:
                self.store.add_event(self.sid, "assistant_message", {
                    "content": "%s 第%d页 CODE %02d = %s" % (name, i+1, i+1, data[i])})
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values[name], set(data[:-1]))
        row = name + "：" + "、".join(data)
        self.assertIsNone(visualnotes.review(self.store, self.sid, user, row, ()))
        for invalid in ("411111", "322222"):
            verdict = visualnotes.review(self.store, self.sid, user, row.replace(data[1], invalid), ())
            self.assertEqual(verdict[2]["reason"], "image_values")

    def test_uncertainty_belongs_on_the_original_file_row(self):
        name = "上传/纸质凭证.pdf"
        user = {"seq": self.request(name), "text": "逐份按出现顺序抄录编号原值，每份文件一行写文件名。",
                "files": json.dumps([name])}
        self.result(name, pages=2, image=True, view_pages=[1, 2])
        row = "- 上传/纸质凭证.pdf：012345、021324"
        caveat = "第1页未能直接核实"
        def test(answer, retries=()):
            return visualnotes.review(self.store, self.sid, user, answer, retries)
        self.assertIsNone(test(row + "，" + caveat))
        self.assertIsNone(test(row + "\n- 上传/纸质凭证.pdf：未核实项：无。"))
        self.assertIsNone(test(row + "\n- 上传/纸质凭证.pdf：已查完，其余文件未核实。"))
        self.assertIsNone(test(row + "\n依据：上传/纸质凭证.pdf，" + caveat))
        split = row + "\n未核实部分\n- 上传/纸质凭证.pdf：" + caveat
        output = test(split)
        self.assertIsNotNone(output)
        _, prompt, info = output
        self.assertIn("保留", prompt)
        self.assertIn("存疑", prompt)
        self.assertEqual(info["files"], 1)
        fallback, _, meta = test(split, {info["reason"]})
        self.assertIn("未核实", meta["file_warning"])
        self.assertIn(caveat, fallback)

    def test_duplicate_list_in_multi_file_progress_paragraph(self):
        first, second = "调度清单.xml", "培训简报.pptx"
        user = {"seq": self.request(first, second),
                "text": "逐份按出现顺序抄录编号原值，每份文件一行写文件名。",
                "files": json.dumps([first, second])}
        self.result(first, pages=1, image=True, view_pages=[1])
        self.result(second, pages=1, image=True, view_pages=[1])
        rows = "- 调度清单.xml：163631、745004、905452\n- 培训简报.pptx：823282、159615、912217\n"
        def check(tail):
            return visualnotes.review(self.store, self.sid, user, rows + tail, ())
        self.assertIsNone(check("覆盖情况：调度清单.xml 和培训简报.pptx 均已读完。"))
        self.assertIsNone(check("依据：调度清单.xml 全文 163631、745004、905452。"))
        self.assertIsNone(check("覆盖情况：调度清单.xml 为 163631，培训简报.pptx 首项 823282。"))
        _, note, meta = check("覆盖情况：两份均已读完。调度清单.xml 全文含 163631、745004、905452。"
                              "培训简报.pptx 第 1 张 823282，第 2 张 159615，嵌图 912217。")
        self.assertIn("重复", note)
        self.assertEqual(meta, {"reason": "file_values", "files": 2})

    def test_image_recheck_neither_infers_length_nor_retries_uncertainty_forever(self):
        from types import SimpleNamespace
        self.request("证据.png", "明细.txt")
        self.store.add_event(self.sid, "assistant_message", {"content": "读证据"})
        self.result("证据.png", image=True, pages=1, view_pages=[1])
        ctx = SimpleNamespace(store=self.store, sid=self.sid, cfg={"approval_mode": "full"})
        calls = [{"name": "read_file", "arguments": {"path": "明细.txt"}}]
        check = visualnotes.before_next_batch
        short = "证据.png 编号 000023、4321"
        unsure = "证据.png 编号 000023、4321（图像模糊）"
        self.assertIsNone(check(ctx, short, calls, ()))
        self.assertIsNone(check(ctx, unsure, calls + [{"name": "write_file"}], ()))
        self.assertIsNone(check(ctx, unsure, calls, ("image_notes",)))
        note, meta = check(ctx, unsure, calls, ())
        self.assertTrue(meta["uncertain"])
        self.assertNotIn("4321", note)
        self.store.add_event(self.sid, "model_retry", meta)
        self.assertIsNone(check(ctx, unsure, calls, ()))  # 进程重启后仍只有一次

    def test_mixed_image_notes_do_not_borrow_numbers_after_another_file_format(self):
        img, csv = "出库.tif", "明细.csv"
        start = self.request(img, csv)
        self.result(csv, offset=0, total_chars=6, text="414359")
        self.result(img, pages=2, view_pages=[1, 2], image=True)
        self.store.add_event(self.sid, "assistant_message", {
            "content": "出库.tif 第1页 CODE 01=140518，第2页 CODE 02=820035；CSV 末段 CODE 03=414359。"})
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values[img], {"140518", "820035"})
        self.assertEqual(values[csv], {"414359"})
        alone = "出库.tif 第1页 140518；TIF 第2页 820035"
        self.assertEqual(list(visualnotes._batch_values({img}, alone))[0][1], ["140518", "820035"])
        other = "发票.png"
        body = "出库.tif 140518；CSV 末段 414359；发票.png 886622"
        marked = visualnotes._batch_values({img, other}, body, {csv})
        self.assertEqual({k: v for k, v, _ in marked}, {img: ["140518"], other: ["886622"]})

    def test_text_continued_after_scanned_pages_does_not_extend_the_page_values(self):
        image, text = "上传/移交单.tif", "上传/盘点明细.csv"
        for divider in ("。CSV 已见", "；CSV", ". CSV", "，CSV", "\nCSV", "\r\n- **CSV**", "。 csv"):
            with self.subTest(divider=divider):
                note = ("本批记录：上传/移交单.tif 第5页 CODE 05=833435，第6页 CODE 06=893396" + divider
                        + " CODE 01=154358、CODE 02=890135，继续续读。")
                [(name, numbers, details)] = list(visualnotes._batch_values({image}, note, {text},
                                                                             {image: {5, 6}}))
                self.assertEqual(numbers, ["833435", "893396"])
                pages = visualnotes._PageNotes()
                pages.observe(name, {"pages": 16, "view_pages": [5, 6]}, 2)
                pages.record(name, {5, 6}, numbers, details, {"code"})
                self.assertEqual(pages.notes[name], {5: ["833435"], 6: ["893396"]})

    def test_image_labels_without_the_values_recorded_for_this_file(self):
        a, b = "附件/档案甲.png", "附件/档案乙.png"
        user = {"seq": self.request(a, b), "text": "逐份核对全文，按出现顺序抄录序列号原值，每份文件一行写文件名。",
                "files": json.dumps([a, b])}
        for name in (a, b):
            self.result(name, pages=1, image=True, view_pages=[1])
        self.store.add_event(self.sid, "assistant_message", {
            "content": "档案甲.png 序列号 01=005388、序列号 02：193455。\n档案乙.png 批次 2025，序列号 01、序列号 02。"})
        def check(line, closing="全部读完。"):
            answer = f"档案甲.png：{line}\n档案乙.png：序列号 01、序列号 02。\n{closing}"
            return visualnotes.review(self.store, self.sid, user, answer, ())
        self.assertIsNone(check("005388、193455"))
        self.assertIsNone(check("无法核实序列号 01、序列号 02。", "尚未核实。"))
        bad = "序列号 01、序列号 02。"
        _, retry, meta = check(bad)
        self.assertIn("档案甲", retry)
        self.assertNotIn("档案乙", retry)
        self.assertEqual(meta["files"], 1)
        user["text"] += "只列出去重后的标签。"
        self.assertIsNone(check(bad))
        user["text"] = user["text"].split("只列")[0]
        self.result(a, pages=1, image=True, view_pages=[1], source_version="v2")
        self.assertIsNone(check(bad))

    def test_structured_read_offsets_do_not_become_copied_identifiers(self):
        name = "发货单.txt"
        start = self.request(name)
        user = {"seq": start, "text": "逐份核对全文并抄录编号原值", "files": json.dumps([name])}
        self.result(name, text="编号 112233\n编号 445566", offset=0, total_chars=19)
        proof = ("发货单.txt 112233、445566。依据：read_file 分块读取全文（total_chars 20358，"
                 "offset 0→2500→8013→13524→19035），对应 offset 0、2500、8013 的返回块。")
        self.assertIsNone(visualnotes.review(self.store, self.sid, user, proof, ()))
        extra = proof + "\n已全部读完。发货单.txt 全文（3298 字符）已读完。"
        self.assertIsNone(visualnotes.review(self.store, self.sid, user, extra, ()))
        for other in (proof.replace("112233", "008800"), proof + " 另一个编号 008800"):
            self.assertEqual(visualnotes.review(self.store, self.sid, user, other, ())[2]["reason"], "file_values")

    def test_omitted_reordered_or_repeated_values_for_explicit_rows_are_incomplete(self):
        name = "发货单.txt"
        start = self.request(name)
        text = "逐份核对全文，按出现顺序抄录所有序列号原值，每份文件单独一行，写出文件名。"
        user = {"seq": start, "text": text, "files": json.dumps([name])}
        rows = ["序列号 004400\n", "序列号 998877\n", "序列号 004400\n"]
        for i in [2, 1, 0, 1]:
            self.result(name, text=rows[i], offset=i * len(rows[0]), total_chars=len("".join(rows)))
        def check(values):
            return visualnotes.review(self.store, self.sid, user, name + " " + values + "\n已全部核对完毕。", ())
        self.assertIsNone(check("004400、998877、004400"))
        evidence = "（依据：第 1 行 004400，第 2 行 998877，第 3 行 004400）"
        self.assertIsNone(check("004400、998877、004400" + evidence))
        self.assertIsNotNone(check("004400、998877、004400" + evidence.replace("998877", "123456")))
        for bad in ("004400、998877", "004400、004400、998877", "004400、998877、004400、998877", "已经读完"):
            with self.subTest(bad=bad):
                self.assertEqual(check(bad)[2]["reason"], "file_values")
        user["text"] = text + "只列出去重后的结果。"
        self.assertIsNone(check("004400、998877"))

    def test_coverage_character_counts_do_not_supply_or_consume_a_field_with_the_same_digits(self):
        for stats in ("总字符数 103439", "字符总数：103439", "total_chars=103439"):
            with self.subTest(stats=stats):
                note = "清单.txt（" + stats + "，offset 100000 段 truncated=false）"
                self.assertEqual(visualnotes._row_numbers(note, "清单.txt"), [])
                fields = note + " CODE 01 103439、CODE 02 100000、CODE 03 103439"
                self.assertEqual(visualnotes._row_numbers(fields, "清单.txt"), ["103439", "100000", "103439"])

    def test_inline_source_must_support_the_list_and_never_supply_missing_codes(self):
        name = "检查记录.txt"
        raw = "CODE 01 624024\nCODE 02 757357\nCODE 03 552096\n"
        user = {"seq": self.request(name), "files": json.dumps([name]),
                "text": "请核对全文，按出现顺序抄录交接码（CODE）原值，每份一行写出文件名。"}
        self.result(name, text=raw, offset=0, total_chars=len(raw))
        row = "检查记录.txt：CODE 01 624024；CODE 02 757357；CODE 03 552096"
        source = "（该值取自正文〔图1〕嵌图，正文为「CODE 03」对应「552096」）"
        def check(body):
            return visualnotes.review(self.store, self.sid, user, body + "\n已全部读完。", ())
        self.assertIsNone(check(row))
        self.assertIsNone(check(row + source))
        self.assertIsNone(check(row + "（出处：757357、552096）"))
        for body in (row[:-6] + source, row[:-6] + "（依据：552096）", row + source.replace("552096", "552097"),
                     row + source.replace("03", "02"), row + "（来源：552096、757357）", row + "、552096"):
            with self.subTest(body=body):
                self.assertIsNotNone(check(body))

    def test_single_file_one_line_request_checks_omissions_even_after_a_summary(self):
        name = "月报.txt"
        text = "从头到尾完整读取附件全文，按出现顺序抄录每一个交接码（CODE）的原值。请用一行写出文件名和全部交接码。"
        start = self.store.add_event(self.sid, "user_message", {"text": text, "files": [name]})["seq"]
        raw = "CODE 01 334455\nCODE 02 778899\nCODE 03 334455\n"
        event = self.result(name, text=raw, offset=0, total_chars=len(raw))
        self.store.add_event(self.sid, "summary", {"text": "已浏览。", "upto_seq": event})
        user = {"seq": start, "files": json.dumps([name]), "text": text}
        def check(values):
            return visualnotes.review(self.store, self.sid, user, name + " " + values + "\n全部读完。", ())
        self.assertIsNone(check("334455、778899、334455"))
        self.assertIsNotNone(check("334455、778899"))
        hint = visualnotes.transcription_hint(self.store, self.sid, [name], 2000)
        self.assertIn("334455", hint)
        self.assertIn("778899", hint)
        user["text"] += "只列出去重后的内容。"
        self.assertIsNone(check("334455、778899"))

    def test_ordered_plain_text_transcription_without_a_filename_or_layout_request(self):
        name = "202603-归档.txt"
        task = "请按出现顺序抄录附件全文的所有交接码（CODE）原值。"
        user = {"seq": self.request(name), "text": task, "files": json.dumps([name])}
        raw = "CODE 01 011022\nCODE 02 799911\nCODE 03 011022\n"
        self.result(name, text=raw, offset=0, total_chars=len(raw))
        def review(answer):
            return visualnotes.review(self.store, self.sid, user, answer, ())
        self.assertIsNone(review("011022、799911、011022"))
        self.assertIsNone(review(name + "\n1. 011022\n2. 799911\n3. 011022"))
        self.assertIsNone(review("011022、799911、011022（来自第3行 011022）"))
        self.assertIsNotNone(review("011022、799911、011022（来自第3行 011023）"))
        self.assertIsNotNone(review("011022\n已全部读完，无遗漏。"))
        self.assertIsNotNone(review("011022、011022、799911"))
        for suffix in ("只列出去重后的项目。", "只取最后一个。", "同时计算数量。"):
            user["text"] = task + suffix
            self.assertIsNone(review("011022"))

    def test_unverified_gaps_remove_even_a_standalone_claim_of_verification(self):
        for text in ("完全核实。", "已全部核实。", "均核实无误。", "已完全确认。", "已全部确认无误。"):
            self.assertTrue(filecontext._claimed(text), text)
            self.assertNotIn(text, filecontext._qualified("清单.jpg 952703\n全部读完，" + text, ["清单.jpg"]))
        for text in ("未完全核实。", "不能完全确认。", "其余可读项均已核实。", "没有完全核实。", "仍需核实。"):
            self.assertFalse(filecontext._claimed(text), text)
            self.assertIn(text, filecontext._qualified(text))

    def test_searchable_pdf_uses_complete_ordered_text_including_split_fields(self):
        name = "交接凭证.pdf"
        text = "完整读取附件全文的所有页，按出现顺序抄录每页的交接码（CODE）原值。用一行写出文件名和全部交接码。"
        start = self.store.add_event(self.sid, "user_message", {"text": text, "files": [name]})["seq"]
        raw = "【第1页】\nCODE 001 001122\n\n【第2页】\nCODE 002 773311\n\n【第3页】\nCODE 003 001122"
        cuts = [0, raw.index("001122") + 4, raw.index("CODE 002") + 2, raw.index("773311"), len(raw)]
        for a, b in zip(cuts, cuts[1:]):
            seq = self.result(name, text=raw[a:b], offset=a, total_chars=len(raw), pages=3)
        self.store.add_event(self.sid, "summary", {"text": "已读。", "upto_seq": seq})
        user = {"seq": start, "files": json.dumps([name]), "text": text}
        def check(values):
            return visualnotes.review(self.store, self.sid, user, name + " " + values + "\n全部读完。", ())
        self.assertIsNone(check("001122、773311、001122"))
        for wrong in ("001122", "001122、773311", "001122、001122、773311"):
            self.assertIsNotNone(check(wrong))
        hint = visualnotes.transcription_hint(self.store, self.sid, [name], 2000)
        self.assertIn("001122,773311,001122", hint)

    def test_exact_one_field_per_pdf_page_is_rebuilt_after_finished_plan(self):
        name = "人事材料.pdf"
        task = ("从头到尾完整读取附件的所有页，按出现顺序抄录每页交接码（CODE）的原值。"
                "请用一行写出文件名和全部交接码。最后说明是否全部读完，有未能核实的部分请标出具体位置。")
        body = "【第1页】\nCODE 001 001122\n\n【第2页】\nCODE 002 773311\n\n【第3页】\nCODE 003 001122"
        answer = "文件 " + name + " 共 3 页，已从头到尾完整读取。按出现顺序抄录如下：\n\n001122, 773311"
        def plan(status):
            self.store.add_event(self.sid, "todo", {"items": [{"text": "核对原件", "status": status}]})
            self.result("", tool="todo_write")
        def attempt(text=body, extra="", finish=True, action=None, pages=3):
            self.store.add_event(self.sid, "user_message", {"text": task + extra, "files": [name]})
            plan("doing")
            cuts = (0, 5, 17, 34, len(text))
            for x, y in zip(cuts, cuts[1:]):
                end = self.result(name, text=text[x:y], offset=x, total_chars=len(text), pages=pages)
            self.store.add_event(self.sid, "summary", {"text": "已读。", "upto_seq": end})
            if finish:
                plan("done")
            if action:
                action()
            return filecontext.review(self.e.rt, self.sid, answer, {"read_file"}, retries={"file_values"})
        value, prompt, info = attempt()
        self.assertIsNone(prompt)
        self.assertEqual(value.splitlines()[0], '"人事材料.pdf" 001122，773311，001122')
        self.assertEqual(info["page_transcript"], 3)
        self.assertNotIn("未核实", value)
        self.assertIn("001122,773311,001122", visualnotes.scoped_hint(self.e.rt, self.sid))
        for opts in (dict(extra="还要对照签名。"), dict(extra="分号分隔。"), dict(pages=4),
                     dict(text=body.replace("【第2页】", "【第1页】")),
                     dict(text=body.replace("【第2页】\nCODE 002 773311", "CODE 002 773311\n【第2页】")),
                     dict(text=body.replace("CODE 002 773311", "CODE 002 未核实")),
                     dict(finish=False), dict(action=lambda: self.result("副本.txt", tool="write_file")),
                     dict(action=lambda: self.store.add_event(self.sid, "steer", {"text": "先别交付"}))):
            with self.subTest(**opts):
                other, _, meta = attempt(**opts)
                self.assertNotIn("page_transcript", meta or {})
        self.e.rt.cfg.update({"approval_mode": "manual"})
        self.assertNotIn("page_transcript", attempt()[2] or {})

    def test_single_pdf_summary_closes_only_after_one_verified_value_on_every_page(self):
        from agent import delegation
        from types import SimpleNamespace
        rt = self.e.rt
        ctx = SimpleNamespace(store=self.store, rt=rt, cfg=rt.cfg, sid=self.sid, is_sub=False)
        name = "人事材料.pdf"
        task = ("从头到尾完整读取所有页，按出现顺序抄录每页交接码（CODE）的原值。"
                "请用一行写出文件名和全部交接码。最后说明是否全部读完。")
        raw = "【第1页】\nCODE 001 001122\n\n【第2页】\nCODE 002 773311\n\n【第3页】\nCODE 003 001122"

        def attempt(text=raw, extra="", skipped=0, finish=True, plan=None, files=None, after=None, images=None):
            self.store.add_event(self.sid, "user_message", {"text": task + extra, "files": files or [name],
                                                            "images": images or []})
            end = self.result(name, text=text[:17], offset=0, pages=3, total_chars=len(text), next_offset=17, truncated=True)
            self.store.add_event(self.sid, "summary", {"text": "已查前段。", "upto_seq": end})
            if finish:
                self.result(name, text=text[17+skipped:], offset=17+skipped, pages=3, total_chars=len(text))
            if plan:
                self.store.add_event(self.sid, "todo", {"items": [{"text": "逐页核对", "status": plan}]})
                self.result("", tool="todo_write")
            if after:
                after()
            return delegation.guidance(ctx)

        for opts in ({}, {"plan": "done"}):
            hint, closed = attempt(**opts)
            self.assertTrue(closed)
            self.assertNotIn("001122", hint)
            self.assertIn("001122,773311,001122", delegation.report_hint(ctx, closed, set()))
            self.assertFalse(delegation.pending_read_plan(ctx))
        self.assertFalse(attempt(plan="doing")[1])
        self.assertIn("001122,773311,001122", delegation.pending_read_plan(ctx))
        self.assertEqual(self.store.one("SELECT count(*) AS n FROM events WHERE session_id=? AND type='todo'",
                                        (self.sid,))["n"], 2)
        for opts in (dict(skipped=1), dict(finish=False), dict(images=["data:image/png;base64,YQ=="]),
                     dict(extra="请重读交叉核验。"), dict(files=[name, "明细.txt"]),
                     dict(after=lambda: self.store.add_event(self.sid, "steer", {"text": "暂停"}))):
            with self.subTest(**opts):
                self.assertFalse(attempt(plan="doing", **opts)[1])
                self.assertFalse(delegation.pending_read_plan(ctx))
        for opts in (dict(extra="请重新读一遍再给结果。"), dict(extra="并对照签名。"), dict(extra="需二次复核。"),
                     dict(skipped=1), dict(finish=False), dict(plan="doing"), dict(files=[name, "清单.txt"]),
                     dict(images=["data:image/png;base64,YQ=="]),
                     dict(text=raw.replace("CODE 002 773311", "看不清")),
                     dict(text=raw.replace("【第2页】", "【第1页】")),
                     dict(after=lambda: self.store.add_event(self.sid, "steer", {"text": "先等等"})),
                     dict(after=lambda: self.result("清单.txt", tool="write_file"))):
            with self.subTest(**opts):
                self.assertFalse(attempt(**opts)[1])
        rt.cfg.update({"approval_mode": "manual"})
        self.assertFalse(attempt()[1])

    def test_numbered_text_closes_after_compaction_only_with_complete_unambiguous_records(self):
        from agent import delegation
        from types import SimpleNamespace
        ctx = SimpleNamespace(store=self.store, rt=self.e.rt, cfg=self.e.rt.cfg, sid=self.sid, is_sub=False)
        path = "上传/清单.txt"
        task = ("从头到尾完整读取附件全文，按出现顺序抄录每一个交接码（CODE）的原值。"
                "请用一行写出文件名和全部交接码。最后说明是否全部读完。")
        body = "CODE 01 001122\n正常\nCODE 02 773311\nCODE 03 001122"
        def attempt(raw=body, finish=True, extra="", skip=0, summary=True, steer=False):
            self.store.add_event(self.sid, "user_message", {"text": task + extra, "files": [path]})
            end = self.result(path, offset=0, text=raw[:10], total_chars=len(raw), next_offset=10, truncated=True)
            if summary:
                self.store.add_event(self.sid, "summary", {"text": "只找到 220033。", "upto_seq": end})
            if finish:
                self.result(path, offset=10 + skip, text=raw[10 + skip:], total_chars=len(raw), truncated=False)
            if steer:
                self.store.add_event(self.sid, "steer", {"text": "暂停"})
            return delegation.guidance(ctx)
        self.assertTrue(attempt()[1])
        self.assertIn("001122,773311,001122", delegation.report_hint(ctx, True, set()))
        for opts in (dict(skip=1), dict(finish=False), dict(steer=True), dict(summary=False),
                     dict(extra="请重新阅读进行二次复核。"), dict(extra="另外结合工龄做统计。"),
                     dict(raw=body.replace("CODE 03", "CODE 04")), dict(raw=body + "\nCODE 04 无法核实"),
                     dict(raw=body + "\n无关数字 998877"), dict(raw=body + "\nCODE 04 11")):
            with self.subTest(**opts):
                self.assertFalse(attempt(**opts)[1])

    def test_only_an_exact_detached_text_row_can_be_joined_after_compaction(self):
        path = "上传/清单.txt"
        task = ("完整读取附件全文，按出现顺序抄录每一个交接码（CODE）的原值。"
                "请用一行写出文件名和全部交接码。最后说明是否全部读完。")
        raw = "CODE 01 001122\n正文\nCODE 02 773311\nCODE 03 001122"
        values = "CODE 01 = 001122, CODE 02 = 773311, CODE 03 = 001122"
        heading = "**上传/清单.txt** — 全部交接码（按出现顺序）：\n\n"
        footer = "\n\n已全部读完，无未核实项。"

        def review(draft, skip=0, extra="", after=None, source=raw):
            self.store.add_event(self.sid, "user_message", {"text": task + extra, "files": [path]})
            end = self.result(path, offset=0, text=source[:10], total_chars=len(source))
            self.store.add_event(self.sid, "summary", {"text": "抄录了 999999。", "upto_seq": end})
            self.result(path, offset=10+skip, text=source[10+skip:], total_chars=len(source))
            if after:
                after()
            return filecontext.review(self.e.rt, self.sid, draft, {"read_file"}, retries={"recorded_values"})

        for line in (values, "001122、773311、001122"):
            answer, note, meta = review(heading + line + footer)
            self.assertIsNone(note)
            self.assertEqual(answer.splitlines()[0], '"上传/清单.txt" 001122，773311，001122')
            self.assertIn("已全部读完", answer)
            self.assertEqual(meta, {"field_transcript": 3})
        joined, _, meta = review(heading + values)
        self.assertEqual(meta, {"field_transcript": 3})
        self.assertIn("已读取全部正文", joined)
        for title_line in (heading + "尚缺其他编号\n", heading.replace("上传/", "无关/"),
                           heading.replace("清单", "新清单"), heading + "只有前两项\n"):
            with self.subTest(title=title_line):
                self.assertNotIn("field_transcript", review(title_line + values + footer)[2] or {})
        for line in (values.replace("773311", "999999"), values.replace("CODE 02", "CODE 03"),
                     values + "、001122", "001122、773311", "001122、001122、773311",
                     "001122、773311、001122？", "001122、773311、001122\n来源另列 999999",
                     values + "\n缺少第一段", values + "\nCODE 04 未能识别"):
            with self.subTest(line=line):
                self.assertNotIn("field_transcript", review(heading + line + footer)[2] or {})
        for opts in (dict(skip=1), dict(extra="另外做统计。"), dict(source=raw + "\n额外数字 556677"),
                     dict(source=raw + "\nCODE 04 未能识别"), dict(source=raw + "\nCODE 04 199"),
                     dict(source=raw.replace("CODE 02","CODE 01")), dict(source=raw.replace("CODE 03","CODE 04")),
                     dict(after=lambda: self.store.add_event(self.sid, "steer", {"text": "先停下"}))):
            with self.subTest(**opts):
                self.assertNotIn("field_transcript", review(heading + values + footer, **opts)[2] or {})

    def test_missing_label_on_one_pdf_page_cannot_pass_as_a_complete_list(self):
        name = "培训记录.pdf"
        task = "完整读取附件的所有页，按出现顺序抄录每页交接码的原值。用一行写出文件名和全部交接码。最后说明是否全部读完。"
        for hole in ("无编号", "交接码 未核实", "CODE 002 不清楚"):
            text = "【第1页】\n交接码 111222\n【第2页】\n%s\n【第3页】\n交接码 211223" % hole
            self.store.add_event(self.sid, "user_message", {"text": task, "files": [name]})
            self.result(name, text=text, offset=0, total_chars=len(text), pages=3)
            draft = name + " 111222、211223\n已从头到尾完整读取。全部核实无误。"
            reply, _, info = filecontext.review(self.e.rt, self.sid, draft, {"read_file"}, retries={"file_values"})
            self.assertIn("第2页", (info or {}).get("file_warning", ""))
            self.assertIn("111222，第2页未核实，211223", reply)
            self.assertNotIn("全部核实", reply)
            self.assertNotIn("已从头到尾", reply)

    def test_detached_incomplete_list_does_not_keep_the_completion_in_its_heading(self):
        for claim in ("已从头到尾完整读取。", "已完整读取。", "已从头到尾读取。", "已完整阅读。"):
            self.assertTrue(filecontext._claimed(claim), claim)
            self.assertNotIn(claim, filecontext._qualified("凭证.pdf 共 3 页，" + claim + "\n001122, 773311", ["凭证.pdf"]))
        for caveat in ("尚未完整读取。", "无法从头到尾完整读取。", "请完整读取。", "不代表已完整读取。"):
            self.assertFalse(filecontext._claimed(caveat), caveat)

    def test_failed_inventory_does_not_keep_a_completion_statement_with_a_character_count(self):
        rows = "清单.txt\n001122, 773311"
        for claim in ("已从头到尾完整读取全部正文", "已从头到尾完整读取", "已读取全文", "已完整阅读所有页"):
            for tail in ("（共 103,439 字符，末批 truncated=false）。", " (103,439 字符)。", "。"):
                with self.subTest(claim=claim, tail=tail):
                    shown = filecontext._qualified(rows + "\n" + claim + tail, ["清单.txt"])
                    self.assertNotIn(claim, shown)
                    self.assertNotIn("439 字符", shown)
                    self.assertNotIn("truncated", shown)
                    self.assertIn("001122, 773311", shown)
        for text in ("尚未完整读取全部正文。", "已读取全文的一部分。", "我会完整阅读所有页。", "已读取全部正文中的节选。"):
            self.assertFalse(filecontext._claimed(text), text)
            self.assertIn(text, filecontext._qualified(text))
        self.assertIn("核对失败", filecontext._qualified("已读取全文，核对失败，编号 883399。"))

    def test_split_field_evidence_needs_adjacent_ranges_and_complete_lines(self):
        raw = "CODE 01 001122\nCODE 02 773311\n"
        def collect(chunks):
            ordered = {}
            list(visualnotes._ordered_values(chunks, {"code"}, "附件.txt", ordered))
            return ordered.get("附件.txt")
        for i in range(1, len(raw)):
            self.assertEqual(collect([(0, raw[:i]), (i, raw[i:])]), ["001122", "773311"], i)
        self.assertIsNone(collect([(0, raw[:11]), (12, raw[11:])]))
        self.assertIsNone(collect([(0, "并非"), (2, raw)]))
        self.assertIsNone(collect([(0, raw[:-1]), (len(raw)-1, " 疑似有误")]))
        self.assertIsNone(collect([(0, raw + "金额 445566")]))

    def test_one_unreadable_file_does_not_disable_checks_on_the_rest(self):
        self.request("已读.txt", "另一份.txt", "破损.bmp")
        for path, num in [("已读.txt", "009912"), ("另一份.txt", "818181")]:
            raw = "编号 " + num
            self.result(path, text=raw, offset=0, total_chars=len(raw))
        self.result("破损.bmp", ok=False, error="无法解码")
        def check(num, retries=()):
            report = f"已读.txt {num}\n另一份.txt 818181\n破损.bmp 无法读取，未核实。"
            return filecontext.review(self.e.rt, self.sid, report, {"read_file"}, retries=retries)
        self.assertIsNone(check("009912")[1])
        _, note, meta = check("009921")
        self.assertEqual(meta["reason"], "file_values")
        self.assertIn("已读.txt", note)
        self.assertNotIn("破损.bmp", note)
        self.assertNotIn("另一份.txt", note)
        warning, note, meta = check("009921", ("file_values",))
        self.assertIsNone(note)
        self.assertIn("已读.txt", meta["file_warning"])
        self.assertIn("未核实", warning)

    def test_claims_in_tables_and_an_invented_number_for_an_unreadable_file_are_withheld(self):
        self.request("已读.txt", "破损.bmp")
        self.result("已读.txt", text="编号 009912", offset=0, total_chars=9)
        self.result("破损.bmp", ok=False, error="无法解码")
        for report in ("已读.txt 009912\n破损.bmp 525252（未能核实）",
                       "| 文件 | 编号和状态 |\n| --- | --- |\n| 已读.txt | 009912 |\n"
                       "| 破损.bmp | 525252 |\n| 总结 | 已全部读完，无遗漏 |"):
            body, note, meta = filecontext.review(self.e.rt, self.sid, report, {"read_file"})
            self.assertIsNone(note)
            self.assertIn("009912", body)
            self.assertIn("破损.bmp", body)
            self.assertNotIn("525252", body)
            self.assertNotIn("已全部读完", body)
            self.assertNotIn("无遗漏", body)

    def test_numbers_on_amount_and_date_rows_do_not_become_missing_codes(self):
        name = "合同.md"
        start = self.request(name)
        user = {"seq": start, "text": "逐份核对全文，按出现顺序抄录所有编号原值，每份文件单独一行，写出文件名。",
                "files": json.dumps([name])}
        raw = "日期 2026 年\n编号 554433\n金额 775533 元\n"
        self.result(name, text=raw, offset=0, total_chars=len(raw))
        self.assertIsNone(visualnotes.review(self.store, self.sid, user, name + " 554433", ()))

    def test_file_summary_must_not_distribute_a_figure_to_every_other_row(self):
        names = ["上传/一.csv", "上传/二.json", "上传/三.png"]
        start = self.request(*names)
        user = {"seq": start, "text": "逐份核对全文，按出现顺序抄录所有编号原值，每份文件单独一行，写出文件名。",
                "files": json.dumps(names)}
        self.result(names[0], text="编号 121212", offset=0, total_chars=9)
        self.result(names[1], text="编号 232323", offset=0, total_chars=9)
        self.result(names[2], image=True)
        answer = ("- 上传/一.csv 121212\n| 二.json | 232323 |\n三.png 959595\n"
                  "已全部读完。一.csv 全文（offset 0 至 10354）已读完，二.json 内容和三.png 图片中编号 959595 均已核对。")
        self.assertIsNone(visualnotes.review(self.store, self.sid, user, answer, ()))
        bad = answer.replace("二.json | 232323", "二.json | 959595")
        self.assertEqual(visualnotes.review(self.store, self.sid, user, bad, ())[2]["reason"], "file_values")

    def test_repaired_embedding_range_does_not_leave_stale_next_path(self):
        self.request("正文.docx")
        self.result("正文.docx", text="正文", offset=0, total_chars=2, pictures=4, view_pictures=[1], image=True)
        self.result("正文.docx#图2-4", pictures=4, view_pictures=[2], image=True, next_path="正文.docx#图3-4")
        self.result("正文.docx#图4", pictures=4, view_pictures=[4], image=True)
        self.assertIn("#图3", self.notice())
        self.result("正文.docx#图3", pictures=4, view_pictures=[3], image=True)
        self.assertIsNone(self.notice())
        self.assertNotIn("再读", self.progress())

    def test_embedded_images_alone_cannot_certify_document_text(self):
        self.request("正文.docx")
        self.result("正文.docx", pictures=2, view_pictures=[1, 2], shown="1–2", image=2)
        self.assertIn("正文.docx", self.notice() or "")
        self.result("正文.docx", text="正文", offset=0, total_chars=2, pictures=2)
        self.assertIsNone(self.notice())

    def test_labelled_image_values_in_one_child_are_per_file(self):
        start = self.request("甲.png", "乙.png")
        aid = self.spawn()
        child = self.child(aid)
        self.result("甲.png", sid=child, image=True)
        self.result("乙.png", sid=child, image=True)
        self.store.add_event(child, "assistant_message", {"content": "甲.png 654321\n乙.png 123456"})
        self.finish(aid)
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["甲.png"], {"654321"})
        self.assertEqual(values["乙.png"], {"123456"})

    def test_unlabelled_missing_image_values_are_not_filled_by_a_labelled_text_file(self):
        start = self.request("收据.png", "明细.txt", "签字.png")
        self.result("明细.txt", offset=0, total_chars=6, text="556677")
        self.result("收据.png", image=True)
        self.store.add_event(self.sid, "assistant_message", {"content": "收据.png 看不清\n明细.txt 556677"})
        self.result("签字.png", image=True)
        self.store.add_event(self.sid, "assistant_message", {"content": "签字.png 991100；明细.txt 556677"})
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertFalse(values["收据.png"])
        self.assertEqual(values["签字.png"], {"991100"})

    def test_single_image_in_mixed_reply_cannot_borrow_another_files_values(self):
        start = self.request("收据.png", "明细.txt")
        aid = self.spawn()
        child = self.child(aid)
        self.result("明细.txt", sid=child, offset=0, total_chars=6, text="556677")
        self.result("收据.png", sid=child, image=True)
        self.store.add_event(child, "assistant_message", {"content": "明细.txt 556677\n收据.png 991100"})
        self.finish(aid)
        values, _, _ = visualnotes._records(self.store, self.sid, start)
        self.assertEqual(values["收据.png"], {"991100"})
        self.assertEqual(values["明细.txt"], {"556677"})

    def _transcription(self, *paths, extra=""):
        text = "逐份核对全文，按出现顺序抄录每个编号的原值，每份文件单独一行，写出文件名。" + extra
        seq = self.store.add_event(self.sid, "user_message", {"text": text, "files": list(paths)})["seq"]
        return {"seq": seq, "files": json.dumps(paths), "text": text}

    def test_group_final_recalls_verified_text_even_before_summary(self):
        from types import SimpleNamespace
        from agent import delegation
        files = ["上传/订单.tsv", "上传/无法打开.bmp"]
        user = self._transcription(*files)
        action = self.spawn()
        child = self.child(action, meta={"parent_action_id": action, "auto_files": files})
        self.store.add_event(child, "user_message", {"text": "本组任务\n" + user["text"], "files": files})
        raw = "序号\t编号\n编号 01\t000111\n编号 02\t002222\n编号 03\t000111"
        points = [0, 25, 31, len(raw)]
        for lo, hi in zip(points, points[1:]):
            self.result(files[0], sid=child, text=raw[lo:hi], offset=lo, total_chars=len(raw))
        bad = self.store.add_action(child, 1, "broken", "read_file", {"path": files[1]}, "read", "failed")
        self.store.add_event(child, "tool_result", {"tool": "read_file", "action_id": bad["id"],
                                                    "call_id": "broken", "ok": False, "content": "图片损坏"})

        def hint(sid):
            ctx = SimpleNamespace(rt=self.e.rt, sid=sid, is_sub=sid == child,
                                  read_scope=files if sid == child else None)
            return delegation.report_hint(ctx, True, ())

        seq = "000111,002222,000111"
        self.assertIn(seq, hint(child))
        self.assertNotIn(seq, hint(self.sid))
        draft = "订单.tsv 000111,000111\n无法打开.bmp 图片损坏"
        self.assertEqual(filecontext.review(self.e.rt, child, draft, {"read_file"})[2]["reason"], "recorded_values")
        self.finish(action)
        self.assertIn(seq, hint(self.sid))
        self.assertNotIn("无法打开.bmp", hint(self.sid))
        self.assertFalse(visualnotes.scoped_hint(self.e.rt, self.sid, whole_document=True))
        self.assertEqual(filecontext.review(self.e.rt, self.sid, draft, {"read_file"})[2]["reason"], "recorded_values")
        shown, note, meta = filecontext.review(self.e.rt, self.sid, draft, {"read_file"}, retries={"recorded_values"})
        self.assertFalse(note)
        self.assertIn("file_warning", meta)
        self.assertNotIn("000111", shown)
        self.store.add_event(self.sid, "steer", {"text": "只看图片"})
        self.assertNotIn(seq, hint(self.sid))

    def test_group_text_hint_cannot_infer_missing_or_conflicting_parts(self):
        text = "编号 01\t000111\n编号 02\t002222\n编号 03\t000111"
        files = ["申领.tsv", "附表.txt"]
        for scenario in ("gap", "conflict", "filtered", "other_task", "other_field", "version"):
            with self.subTest(scenario=scenario):
                task = self._transcription(*files, extra="只保留去重后的值" if scenario == "filtered" else "")
                action = self.spawn()
                sid = self.child(action, meta={"parent_action_id": action, "auto_files": files})
                self.store.add_event(sid, "user_message", {"text": task["text"], "files": files})
                body = text + ("\n金额 188800" if scenario == "other_field" else "")
                self.result(files[0], sid=sid, text=body[:26], offset=0, total_chars=len(body), source_version="v1")
                offset = 27 if scenario == "gap" else 20
                last = body[offset:]
                self.result(files[0], sid=sid, text=("9" + last[1:]) if scenario == "conflict" else last,
                            offset=offset, total_chars=len(body), source_version="v2" if scenario == "version" else "v1")
                self.finish(action)
                if scenario == "other_task":
                    self._transcription(*files)
                self.assertFalse(visualnotes.scoped_hint(self.e.rt, self.sid))

    def test_mixed_split_headings_are_checked_on_their_own_line_even_with_a_broken_file(self):
        files = ["上传/交接.txt", "上传/采购.xlsx", "上传/损坏.bmp"]
        self._transcription(*files)
        a = "编号 01 007011\n编号 02 007011"
        b = "【工作表 区域1】\n编号 01\t230091\n【工作表 区域2】\n编号 02\t400021"
        for name, body in zip(files, (a, b)):
            self.result(name, text=body, offset=0, total_chars=len(body))
        self.result(files[-1], ok=False)
        draft = ("已按原要求逐份核对全部 3 份材料。\n**交接.txt**\n编号 01: 007011, 编号 02: 007011\n\n"
                 "**采购.xlsx**\n工作表「区域1」编号 01: 230091\n工作表「区域2」编号 02: 400021\n"
                 "**损坏.bmp**\n未能核实（文件无法打开）")
        def check(body):
            return filecontext.review(self.e.rt, self.sid, body, {"read_file"}, retries={"file_values"})
        text, note, meta = check(draft)
        self.assertIsNone(note)
        self.assertIsNone(meta)
        self.assertNotIn("核对全部", text)
        self.assertIn("**交接.txt** 编号 01: 007011, 编号 02: 007011", text)
        self.assertIn("**采购.xlsx** 工作表「区域1」编号 01: 230091 工作表「区域2」编号 02: 400021", text)
        self.assertIn("**损坏.bmp** 未能核实（文件无法打开）", text)
        bullets = ("**交接.txt**\n编号（按出现顺序）：007011、007011\n\n"
                   "**采购.xlsx**\n- 工作表「区域1」：230091\n- 工作表「区域2」：400021\n\n"
                   "**损坏.bmp**\n未能核实（文件无法打开）")
        joined, note, meta = check(bullets)
        self.assertIsNone(meta)
        self.assertIsNone(note)
        self.assertIn("**交接.txt** 编号（按出现顺序）：007011、007011", joined)
        self.assertIn("**采购.xlsx** - 工作表「区域1」：230091 - 工作表「区域2」：400021", joined)
        for wrong in (draft.replace("400021", "400022"), draft.replace(", 编号 02: 007011", ""),
                      draft.replace("编号 02: 400021", "编号 02: 400021？")):
            shown, _, warning = check(wrong)
            self.assertIn("file_warning", warning)
            self.assertNotIn("核对全部", shown)
            self.assertIn("损坏.bmp", shown)

    def test_file_headings_do_not_mix_ambiguous_names_unrelated_citations_or_conditional_tasks(self):
        task = self._transcription("甲.txt", "乙.txt")
        body = "**甲.txt**\n000123,000123\n**乙.txt**\n004510,009810"
        self.assertEqual(visualnotes.join_file_rows(task, body, {}),
                         "**甲.txt** 000123,000123\n**乙.txt** 004510,009810")
        for extra in (" 只取最后一个。", " 用 JSON 格式。", " 每项需要解释。"):
            self.assertEqual(visualnotes.join_file_rows(dict(task, text=task["text"] + extra), body, {}), body)
        for change in (["一/甲.txt", "二/甲.txt"], ["甲.txt"], ["甲.txt", "长甲.txt"]):
            user = dict(task, files=json.dumps(change))
            self.assertEqual(visualnotes.join_file_rows(user, body, {}), body)
        for bad in ("出处：000123,000123", "000123,000123？", "000123,000123\n000123", "未核实 000123",
                    "120000,000123\n**甲.txt**\n000123,000123"):
            updated = visualnotes.join_file_rows(task, body.replace("000123,000123", bad), {})
            self.assertIn("**甲.txt**\n" + bad, updated)

    def test_compacted_text_child_recovers_wrong_equal_length_list_only_from_local_source(self):
        from agent import readledger
        task = ("逐份核对全文，按出现顺序抄录所有交接码（CODE）的原值。"
                "每份文件单独一行，写出文件名和交接码。最后说明是否已全部读完。")
        source = "CODE 01 001122\nCODE 02 773311\nCODE 03 004560\nCODE 04 001122\n"
        wrong = "清单.txt 001122、004560、001122、001122\n已全部读完。"

        def check(*, body=source, extra="", skip=0, changed=False, local=True, stamped=True, linked=True,
                  summary=True, steer=False, done=True, retry=True, jump=False, same=True, draft=wrong):
            name = "上传/清单.txt"
            disk = self.e.write(name, body)
            version = readledger.version(disk)
            self.store.add_event(self.sid, "user_message", {"text": task + extra, "files": [name, "乙.jpg"]})
            aid = self.spawn()
            sid = self.child(aid, meta={"parent_action_id": aid, "auto_files": [name]})
            self.store.add_event(sid, "user_message", {"text": task + extra, "files": [name]})
            for offset, end in [(0, 19), (19 + skip, len(body))]:
                data = dict(path=name, offset=offset, text=body[offset:end], total_chars=len(body),
                            truncated=end < len(body) or not done)
                if data["truncated"]:
                    data["next_offset"] = end + int(jump)
                call = "read" + str(offset)
                action = self.store.add_action(sid, 1, call, "read_file", {"path": name, "offset": offset},
                                               "read", "done")
                result = dict(tool="read_file", ok=True, source_local=local, content=json.dumps(data))
                if stamped:
                    result["source_version"] = version if same or offset else "old"
                if linked:
                    result.update(action_id=action["id"], call_id=call)
                seq = self.store.add_event(sid, "tool_result", result)["seq"]
                if summary and offset == 0:
                    self.store.add_event(sid, "summary", {"text": "错误摘要 CODE 02 004560", "upto_seq": seq})
            if changed:
                self.e.write(name, body + "CODE 05 999999\n")
            if steer:
                self.store.add_event(sid, "steer", {"text": "暂停"})
            if retry:
                self.store.add_event(sid, "model_retry", {"reason": "recorded_values"})
            result = filecontext.review(self.e.rt, sid, draft, {"read_file"},
                                        retries={"recorded_values"} if retry else set())
            with open(disk, encoding="utf-8") as original:
                self.assertEqual(original.read(), body + ("CODE 05 999999\n" if changed else ""))
            return result

        answer, note, meta = check()
        self.assertIsNone(note)
        self.assertEqual(meta, {"field_transcript": 4})
        self.assertIn("001122，773311，004560，001122", answer.splitlines()[0])
        self.assertIn("正文", answer)
        self.assertNotIn("全部读完", answer)
        self.assertEqual(check(retry=False)[2]["reason"], "recorded_values")
        # 总数、顺序和内容都正确，但子报告误把第二项归给首段。另一处出处和疑问必须保留。
        line = "清单.txt 001122、773311、004560、001122\n\n"
        note = "CODE 01–02 来自此前读取（offset 0–19）"
        tail = "，CODE 03–04 在本轮续读区间（offset 19–60）。仍需确认签字。"
        corrected, ask, meta = check(draft=line + note + tail)
        self.assertIsNone(ask)
        self.assertEqual(meta, {"source_range_conflict": True})
        self.assertEqual(corrected, line + note.split("（")[0] + "（所注字符范围与正文不符，已撤下）" + tail)
        self.assertEqual(check(draft=corrected), (corrected, None, None))
        # 同一个值在首末位置出现，不能凭字符串存在就认可最后一项的错误出处。
        repeated = "CODE 04 来源为原文（offset 0–19）。"
        self.assertNotIn("offset 0–19", check(draft=line + repeated)[0])
        for keep in ("CODE 01–02 来自此前读取（offset 0–29）", "CODE 01–02 不在（offset 0–19）",
                     "CODE 01–02 来自其他文件（offset 0–19）", "CODE 01–02 来自原文（offset 0–19)",
                     "CODE 04 来源为原文（offset 53–59）", "编号 01–02 来自此前读取（offset 0–19）"):
            self.assertEqual(check(draft=line + keep), (line + keep, None, None))
        for opt in (dict(extra="同时注明字符偏移。"), dict(summary=False), dict(local=False), dict(stamped=False),
                    dict(linked=False), dict(changed=True), dict(done=False), dict(skip=1), dict(steer=True)):
            with self.subTest(opt=opt):
                out, _, info = check(draft=line + note + tail, **opt)
                self.assertNotIn("source_range_conflict", info or {})
                self.assertNotIn("已撤下", out)
        for args in (dict(skip=1), dict(changed=True), dict(summary=False), dict(steer=True), dict(done=False),
                     dict(local=False), dict(stamped=False), dict(linked=False), dict(jump=True), dict(same=False),
                     dict(extra="另做统计。"), dict(extra="如果缺失就停下。"), dict(extra="另附三句解释。"),
                     dict(body=source.replace("CODE 02", "CODE 01")), dict(body=source + "CODE 05 未能核实\n"),
                     dict(body=source + "金额 778899"), dict(body=source + "上面是作废示例。"),
                     dict(body=source[:15] + "第一条作废。\n" + source[15:])):
            with self.subTest(args=args):
                self.assertNotIn("field_transcript", check(**args)[2] or {})

    def test_one_file_child_can_report_a_detached_row_with_space_separated_positions(self):
        name = "上传/列表.txt"
        task = self._transcription(name, "其他.bmp", extra="交接码（CODE）。")
        aid = self.spawn()
        sid = self.child(aid, meta={"parent_action_id": aid, "auto_files": [name]})
        self.store.add_event(sid, "user_message", {"text": task["text"], "files": [name]})
        body = "CODE 01 001122\nCODE 02 773311\nCODE 03 001122\n"
        self.result(name, sid=sid, text=body[:13], offset=0, total_chars=len(body))
        self.result(name, sid=sid, text=body[13:], offset=13, total_chars=len(body))
        header = "**上传/列表.txt**"
        footer = "\n\n全文共 %d 字符，共 3 组，每组各含一个 CODE。" % len(body)
        def check(row):
            return filecontext.review(self.e.rt, sid, header + "\n" + row + footer, {"read_file"},
                                      retries={"recorded_values"})
        row = "CODE 01 001122, CODE 02 773311, CODE 03 001122"
        self.assertEqual(check(row), (header + " " + row + footer, None, None))
        for bad in (row.replace("02 ", "03 "), row.replace("02 ", "04 "), row.replace("773311", "018822"),
                    row + "？", row.replace(", CODE 03 001122", ""), row.replace("CODE 02", "单号 02"),
                    row + "，来源另有 778899"):
            with self.subTest(bad=bad):
                self.assertIn("file_warning", check(bad)[2] or {})

    def test_workbook_sheet_lines_mixed_with_inline_rows_keep_sheet_names_and_repeated_ids(self):
        task = self._transcription("上传/甲.txt", "上传/乙.xlsx")
        intro = "**上传/甲.txt** 编号 055020\n\n**上传/乙.xlsx**\n编号（按工作表顺序）："
        sheets = ['- 工作表"区域1"：001122', '- 工作表"区域2"：001122']
        body = intro + "\n" + "\n".join(sheets)
        joined = visualnotes.join_file_rows(task, body, {})
        self.assertEqual(joined, intro.replace(".xlsx**\n", ".xlsx** ") + " " + " ".join(sheets))
        for new in (body + "？", body.replace("区域1", "区域123456"), body.replace("区域2", "存疑"),
                    body.replace("区域1", "作废"),
                    body.replace("001122", "作废 001122"), body.replace("编号（", "金额（")):
            self.assertEqual(visualnotes.join_file_rows(task, new, {}), new)

    def test_ordered_flat_lists_and_legacy_text_do_not_accept_missing_items_or_a_name_alone(self):
        cases = {"清单.json": '{"编号":["005520","000112","005520"]}',
                 "数据.xml": "<批次><编号>005520</编号><编号>000112</编号><编号>005520</编号></批次>",
                 "清单.yaml": '编号:\n  - "005520"\n  - "000112"\n  - "005520"',
                 "记录.odt": "编号 01 005520\n编号 02 000112\n编号 03 005520",
                 "记录.rtf": "编号 01 005520\n编号 02 000112\n编号 03 005520"}
        user = self._transcription(*cases)
        for file, value in cases.items():
            self.result(file, offset=0, text=value, total_chars=len(value))
        codes = "005520 000112 005520"
        valid = "\n".join(name + " " + codes for name in cases)
        def check(body):
            return visualnotes.review(self.store, self.sid, user, body, {"file_values"})
        self.assertIsNone(check(valid))
        for name in cases:
            for wrong in ("已核对", "005520 005520", "000112 005520 005520", codes + " 005520"):
                with self.subTest(name=name, wrong=wrong):
                    rejected = check(valid.replace(name + " " + codes, name + " " + wrong))
                    self.assertTrue(rejected)
                    self.assertIn(name, rejected[2]["file_warning"])

    def test_flat_lists_do_not_turn_other_keys_comments_or_truncated_data_into_a_transcript(self):
        for name, text in (("资料.json", '{"金额":["001122","009900"]}'),
                           ("资料.json", '{"编号":["001122"],"编号":["009900"]}'),
                           ("资料.json", '{"编号":["001122","009900"],"状态":"作废"}'),
                           ("资料.json", '{"编号":["001122","009900"'),
                           ("资料.xml", '<批次><编号>001122</编号><其他>009900</其他></批次>'),
                           ("资料.xml", '<!DOCTYPE x><批次><编号>001122</编号><编号>009900</编号></批次>'),
                           ("资料.yml", '编号:\n - "001122"\n - "009900" # 作废'),
                           ("资料.yml", '编号:\n - "001122"\n金额:\n - "009900"')):
            rows = {}
            list(visualnotes._ordered_values([(0, text)], {"编号"}, name, rows))
            self.assertFalse(rows, text)

    def test_parent_cannot_replace_a_signed_photo_or_embedded_image_row_with_just_the_name(self):
        for name in ("甲.png", "甲.docx", "甲.pptx"):
            user = self._transcription(name, "丙.txt")
            aid = self.spawn()
            sub = self.child(aid)
            body = "编号 01 001122\n编号 02 000112"
            if name.endswith(".png"):
                self.result(name, sid=sub, pages=1, view_pages=[1], image=True)
            else:
                self.result(name, sid=sub, offset=0, total_chars=len(body), text=body,
                            pictures=1, view_pictures=[1], image=True)
            row = name + " 001122 000112 001122"
            self.store.add_event(sub, "assistant_message", {"content": row})
            self.finish(aid)
            self.result("丙.txt", offset=0, total_chars=6, text="777777")
            def check(line):
                return visualnotes.review(self.store, self.sid, user, line + "\n丙.txt 777777", {"file_values"})
            self.assertIsNone(check(row))
            for bad in ("已核对", "001122 000112", "000112 001122 001122", "001122 000112 001122 001122"):
                with self.subTest(name=name, bad=bad):
                    rejected = check(name + " " + bad)
                    self.assertTrue(rejected)
                    self.assertIn(name, rejected[2]["file_warning"])

    def test_delegated_workbook_recap_requires_matching_sheets_order_count_and_source(self):
        files = ["上传/采购.xlsx", "上传/说明.txt"]
        task = self._transcription(*files)
        aid = self.spawn()
        child = self.child(aid, meta={"parent_action_id": aid, "auto_files": files})
        seq = self.store.add_event(child, "user_message", {"text": task["text"], "files": files})["seq"]
        values = ["002601", "005680", "002601"]
        book = "\n\n".join(f"【工作表 区域{i}】\n编号 {i:02}\t{n}" for i, n in enumerate(values, 1))
        other = "编号 661122"
        self.result(files[0], sid=child, text=book, offset=0, total_chars=len(book))
        self.result(files[1], sid=child, text=other, offset=0, total_chars=len(other))
        head = "说明.txt 661122\n\n**上传/采购.xlsx**"
        detail = '；'.join(f'工作表"区域{i}"编号 {i:02}：{n}' for i, n in enumerate(values, 1))
        recap = "编号（按出现顺序）：" + "、".join(values)
        draft = "\n".join((head, detail, recap))
        result = head + " " + recap
        self.assertEqual(filecontext.review(self.e.rt, child, draft, {"read_file"}), (result, None, None))
        self.assertEqual(visualnotes._row_numbers(result, files[0]), values)

        def join(body, gaps=(), parent=child):
            return visualnotes.join_file_rows(dict(task, parent_id=parent, seq=seq), body, gaps,
                                             store=self.store, sid=child)

        self.assertEqual(join(draft, parent=None), draft)
        self.assertEqual(join(draft, files[:1]), draft)
        # 小模型在每张表都标注了字段名时，汇总行有时只写“按出现顺序”。
        short = draft.replace("编号（按出现顺序）", "（按出现顺序）")
        self.assertEqual(join(short), result)
        self.assertEqual(filecontext.review(self.e.rt, child, short, {"read_file"}), (result, None, None))
        for changed in (short.replace("区域1", "区域2"), short.replace("编号 02", "编号 01"),
                        short.replace("005680", "005681", 1), short.replace("、005680", ""),
                        short.replace("按出现顺序", "可能"), short + "、005680",
                        short.replace(detail, ""), short.replace("编号 02", "序列号 02"),
                        short.replace("编号 01", "编号 01？"), short.replace("区域3", "待核区域3"),
                        draft.replace("区域2", "区域4"), draft.replace("区域2", "区域1"),
                        draft.replace("编号 02", "编号 03"), draft.replace("编号 02", "货号 02"),
                        draft.replace("005680", "008866"), draft.replace("005680", "008866", 1),
                        draft.replace("、005680", ""), draft + "、002601", draft + "？",
                        draft.replace("按出现顺序", "可能是"), draft + "\n" + recap,
                        draft.replace("区域1", "待核区域1"), draft.replace("002601", "02601"),
                        draft.replace("编号 01", "编号 01？"), draft.replace("、005680、002601", "、002601、005680")):
            with self.subTest(changed=changed):
                self.assertEqual(join(changed), changed)
                _, _, issue = filecontext.review(self.e.rt, child, changed, {"read_file"}, retries={"recorded_values"})
                self.assertIn("采购.xlsx", issue["file_warning"])

        inline = head + "\n编号（按出现顺序）：" + "、".join(
            f"{v}（工作表 区域{i}）" for i, v in enumerate(values, 1))
        bullets = "\n".join(f'- 工作表"区域{i}"：编号 {i:02} → {v}' for i, v in enumerate(values, 1))
        prefixed = head + "\n" + recap.replace("、", ", ") + "\n" + bullets
        for source in (inline, prefixed):
            fixed = filecontext.review(self.e.rt, child, source, {"read_file"})
            self.assertEqual(fixed, (result, None, None))
            for wrong in (source.replace("区域1", "区域8"), source.replace("区域1", "区域2"),
                          source.replace("002601", "002611"), source.replace("区域2", "疑似区域2"),
                          source + "？", source + "\n" + recap, source.replace("005680", "002601", 1)):
                with self.subTest(source=wrong):
                    self.assertEqual(join(wrong), wrong)
                    _, _, warning = filecontext.review(self.e.rt, child, wrong, {"read_file"}, retries={"recorded_values"})
                    self.assertIn("采购.xlsx", warning["file_warning"])

        # 生成的行彼此完全相符时，仍须确认最新回执的工作表、字段序号、原值及完整性。
        for source, more in (
                (book, {"truncated": True}),
                (book.replace("编号 02", "编号 08"), {}),
                (book.replace("005680", "009988"), {}),
                (book.replace("区域1", "区域X"), {}),
                (book + "\n编号 04\t002601", {})):
            with self.subTest(source=source, more=more):
                self.result(files[0], sid=child, text=source, offset=0, total_chars=len(source), **more)
                self.assertEqual(join(draft), draft)
        self.result(files[0], sid=child, text=book, offset=0, total_chars=len(book))
        self.assertEqual(join(draft), result)

    def test_workbook_bullets_retry_the_verified_row_before_reopening_the_workbook(self):
        files = ["上传/采购.xlsx", "上传/汇总.json"]
        task = self._transcription(*files)
        aid = self.spawn()
        child = self.child(aid, meta={"parent_action_id": aid, "auto_files": files})
        self.store.add_event(child, "user_message", {"text": "按组核对\n" + task["text"], "files": files})
        values = ["002601", "005680", "002601"]
        book = "\n\n".join(f"【工作表 区域{i}】\n编号 {i:02}\t{n}" for i, n in enumerate(values, 1))
        other = '{"编号": "884455"}'
        self.result(files[0], sid=child, text=book, offset=0, total_chars=len(book))
        self.result(files[1], sid=child, text=other, offset=0, total_chars=len(other))
        draft = ("汇总.json 884455\n采购.xlsx — 共 3 个工作表，\n"
                 "- 工作表「区域1」编号 01：002601\n- 工作表「区域2」编号 02：005680\n"
                 "- 工作表「区域3」编号 03：002601\n未发现缺口。")
        row = ",".join(values)
        self.assertIn(row, visualnotes.scoped_hint(self.e.rt, child, files))
        _, note, meta = filecontext.review(self.e.rt, child, draft, {"read_file"})
        self.assertEqual(meta["reason"], "recorded_values")
        self.assertIn("一行", note)
        self.assertNotIn("调用 read_file", note)
        corrected = "汇总.json 884455\n采购.xlsx " + row
        self.assertEqual(filecontext.review(self.e.rt, child, corrected, {"read_file"}, retries={"recorded_values"}),
                         (corrected, None, None))
        shown, _, warning = filecontext.review(self.e.rt, child, draft, {"read_file"}, retries={"recorded_values"})
        self.assertIn("file_warning", warning)
        self.assertNotIn("未发现缺口", shown)
        self.finish(aid)
        self.assertIn(row, visualnotes.scoped_hint(self.e.rt, self.sid))
        self.assertNotIn("884455", visualnotes.scoped_hint(self.e.rt, self.sid))

    def test_workbook_row_requires_actual_full_text_without_other_numeric_columns(self):
        files = ["甲.xlsx", "乙.json"]
        for scenario in ("partial", "other_field", "inspect_only", "ask", "extra_work"):
            with self.subTest(scenario=scenario):
                task = self._transcription(*files, extra="计算金额" if scenario == "extra_work" else "")
                aid = self.spawn()
                child = self.child(aid, meta={"parent_action_id": aid, "auto_files": files})
                self.store.add_event(child, "user_message", {"text": task["text"], "files": files})
                book = "【工作表 报销】\n编号 01\t123450\n编号 02\t123451\n"
                if scenario == "other_field":
                    book += "金额\t999900"
                if scenario == "inspect_only":
                    self.result(files[0], sid=child, tool="excel_inspect", sheets=[{"name": "报销", "rows": 120,
                        "columns": ["编号"], "sample": [["123450"], ["123451"]]}])
                else:
                    self.result(files[0], sid=child, text=book, offset=0, total_chars=len(book)+(scenario=="partial"),
                                truncated=scenario=="partial")
                from unittest.mock import patch
                setting = "ask" if scenario == "ask" else "allow"
                with patch.object(self.store, "tool_setting", return_value=setting):
                    self.assertFalse(visualnotes.scoped_hint(self.e.rt, child, files))

    def _scan_note(self, page, value, pages=3, version="v1", name="多页.tif"):
        self.result(name + "#" + str(page), pages=pages, view_pages=[page], page=page,
                    image=True, source_version=version)
        if value is not None:
            self.store.add_event(self.sid, "assistant_message", {
                "content": f"{name} 第{page}页，编号 = {value}。", "tool_calls": [{"name": "read_file"}]})

    def test_summary_rolls_completed_page_ranges_up_without_hiding_other_attachments(self):
        self.request("明细.csv", "多页.tif", "另件.txt")
        self.result("明细.csv", text="内容", offset=0, total_chars=2)
        self.result("另件.txt", text="甲", offset=0, total_chars=2, truncated=True)
        for n in range(1, 65):
            self._scan_note(n, None, 64)
        summary = filecontext.with_progress("摘要", self.store, self.sid, self.store.last_seq(), 330)
        self.assertIn("明细.csv", summary)
        self.assertIn("另件.txt", summary)
        self.assertIn("offset=1", summary)
        self.assertIn("已返回全部 64 页", summary)
        self.assertEqual(summary.count("多页.tif#"), 1)
        self.assertIn("多页.tif#64", summary)

    def test_transcription_after_summary_recalls_order_and_preserves_leading_zeros_and_duplicates(self):
        paths = ("明细.csv", "多页.tif", "单页.png")
        self._transcription(*paths)
        raw = "编号,008819\n编号,002613\n编号,008819\n"
        for offset in (10, 0, 20, 10):
            self.result(paths[0], text=raw[offset:offset+10], offset=offset, total_chars=len(raw))
        self._scan_note(1, "000035、编号 = 000057", 1, name=paths[2])
        for n in (2, 1, 2):
            self._scan_note(n, "142257。继续核对表格剩余部分" if n == 1 else "000040")
        self.store.add_event(self.sid, "summary", {"text": "明细只有 999999。", "upto_seq": self.store.last_seq()})
        self._scan_note(3, None)
        hint = visualnotes.transcription_hint(self.store, self.sid, paths, 1024)
        self.assertIn("008819,002613,008819", hint)
        self.assertIn("000035,000057", hint)
        self.assertIn("142257,000040", hint)
        self.assertIn("第 3 页", hint)
        self.assertNotIn("999999", hint)
        self.assertNotIn("data:image", hint)
        self.assertFalse(visualnotes.transcription_hint(self.store, self.sid, paths, 80))
        self.assertFalse(visualnotes.transcription_hint(self.store, self.sid, paths[1:], 1024))
        self.store.add_event(self.sid, "steer", {"text": "更改要求"})
        self.assertFalse(visualnotes.transcription_hint(self.store, self.sid, paths, 1024))

    def test_office_labels_survive_summary_only_for_explicit_ordered_copy(self):
        paths = ("登记.docx", "交接.xlsx")
        prompt = "逐份核对全文，列出每个交接码（CODE），保留原值和顺序。每份一行，先写文件名。"
        word = "〔页眉〕CODE 01 001122\n\n人力资源部 CODE 02 003344\n\n| CODE 03 001122 |\n\n〔页脚〕CODE 04 002200"
        sheet = "工作表 交接表\nA-01\tCODE 01 003355\nB-02\t\tCODE 02 009900"

        def record(a=word, b=sheet, text=prompt):
            self.store.add_event(self.sid, "user_message", {"text": text, "files": list(paths)})
            for path, content in zip(paths, (a, b)):
                self.result(path, text=content, offset=0, total_chars=len(content))
            self.store.add_event(self.sid, "summary", {"text": "错记了 999999", "upto_seq": self.store.last_seq()})
            return visualnotes.transcription_hint(self.store, self.sid, paths, 1024)

        recalled = record()
        self.assertIn("001122,003344,001122,002200", recalled)
        self.assertIn("003355,009900", recalled)
        self.assertNotIn("999999", recalled)
        self.assertNotIn("人力资源部", recalled)
        answer = "登记.docx 001122 003344 002200\n交接.xlsx 009900 003355"
        user = filecontext.employee_request(self.store, self.sid, self.store.last_seq() + 1)
        self.assertIsNotNone(visualnotes.review(self.store, self.sid, user, answer, ()))
        self.assertIsNone(visualnotes.review(self.store, self.sid, user,
            "登记.docx 001122 003344 001122 002200\n交接.xlsx 003355 009900", ()))
        self.assertFalse(record(text=prompt + "只保留去重后的值"))
        self.assertFalse(record(text=prompt.replace("保留原值和顺序", "只做统计")))
        self.assertFalse(record(word.replace("人力资源部", "可能"), sheet + "\n金额 870000"))
        self.assertFalse(record(word.replace("人力资源部", "作废"), sheet.replace("B-02", "不确定")))
        self.assertFalse(record(word + "\n签发 2026-01-01", sheet.replace("009900", "009900 待核对")))

    def test_page_records_are_never_inferred_from_gaps_conflicts_or_superseded_sources(self):
        for scenario in ("version", "gap", "conflict", "uncertain", "filter", "new_turn"):
            with self.subTest(scenario=scenario):
                self._transcription("多页.tif", extra="只列出去重后的结果" if scenario == "filter" else "")
                self._scan_note(1, "222222" + ("，不确定" if scenario == "uncertain" else ""))
                self.store.add_event(self.sid, "summary", {"text": "旧摘要 666666", "upto_seq": self.store.last_seq()})
                if scenario == "conflict":
                    self._scan_note(1, "111111")
                if scenario != "gap":
                    self._scan_note(2, "333333", version="v2" if scenario == "version" else "v1")
                self._scan_note(3, "444444")
                if scenario == "new_turn":
                    self._transcription("多页.tif")
                self.assertFalse(visualnotes.transcription_hint(self.store, self.sid, ("多页.tif",), 900))

    def test_single_scan_retry_is_limited_to_read_only_work_in_the_current_turn(self):
        for condition in ("plain", "steer", "todo", "write", "error", "multi", "manual"):
            with self.subTest(condition=condition):
                paths = ["多页.tif"] + (["其他.pdf"] if condition == "multi" else [])
                self._transcription(*paths)
                self._scan_note(1, "011001")
                self._scan_note(2, "011002")
                self._scan_note(3, None)
                if condition in ("steer", "todo"):
                    self.store.add_event(self.sid, condition, {"text": "还要做表"})
                if condition == "write":
                    self.result("新表.xlsx", tool="excel_write")
                if condition == "error":
                    self.result("无效.txt", ok=False)
                if condition == "manual":
                    self.e.rt.cfg.update({"approval_mode": "manual"})
                hint = visualnotes.scoped_hint(self.e.rt, self.sid)
                if condition == "plain":
                    self.assertIn("011001,011002", hint)
                    self.assertIn("第 3 页", hint)
                else:
                    self.assertFalse(hint)

    def test_evicted_images_do_not_need_a_generated_summary_for_evidence_recall(self):
        self._transcription("多页.tif")
        self._scan_note(1, "110013")
        self._scan_note(2, "110014")
        self._scan_note(3, None)
        note = visualnotes.transcription_hint(self.store, self.sid, ("多页.tif",), 900)
        self.assertIn("110013,110014", note)
        self.assertIn("第 3 页", note)

    def test_multipage_notes_must_match_the_pages_in_the_batch_and_leave_the_visible_tail_open(self):
        path = "整批.tif"
        def batch(nums):
            self.store.add_event(self.sid, "tool_result", {
                "tool": "read_file", "ok": True, "image": "one", "images": ["one", "two"],
                "content": json.dumps({"path": path, "pages": 4, "view_pages": nums, "page": f"{nums[0]}–{nums[1]}"})})
        for note, valid in (("第2页，编号 = 003344，第1页，编号 = 001122", True),
                            ("第1页，编号 = 001122\n第2页，编号 = 003344", True),
                            ("编号 = 001122，编号 = 003344", False),
                            ("第1页，编号 = 001122，第4页，编号 = 003344", False),
                            ("第1页，编号 = 001122，第1页，编号 = 003344", False)):
            with self.subTest(note=note):
                self._transcription(path)
                batch([1, 2])
                self.store.add_event(self.sid, "assistant_message", {
                    "content": path + " " + note, "tool_calls": [{"name": "read_file"}]})
                self.store.add_event(self.sid, "summary", {"text": "摘要仅提到第一页", "upto_seq": self.store.last_seq()})
                batch([3, 4])
                recalled = visualnotes.transcription_hint(self.store, self.sid, (path,), 900)
                if valid:
                    self.assertIn("001122,003344", recalled)
                    self.assertIn("第 3–4 页", recalled)
                else:
                    self.assertFalse(recalled)

    def test_different_page_or_uncertain_recheck_cannot_become_a_confirmed_row(self):
        for doubtful in ("多页.tif 第 2 页，编号 = 110013。", "多页.tif 第 1 页，编号 = 110013，疑似看错。"):
            with self.subTest(doubtful=doubtful):
                self._transcription("多页.tif")
                if "疑似" in doubtful:
                    self._scan_note(1, "110013")
                self._scan_note(1, None)
                self.store.add_event(self.sid, "assistant_message", {
                    "content": doubtful, "tool_calls": [{"name": "read_file"}]})
                self._scan_note(2, "110014")
                self._scan_note(3, "110015")
                self.store.add_event(self.sid, "summary", {"text": "摘要", "upto_seq": self.store.last_seq()})
                self.assertFalse(visualnotes.transcription_hint(self.store, self.sid, ("多页.tif",), 900))

    def test_signed_middle_batch_cannot_be_replaced_by_repeating_another_number(self):
        # 第 1 批有自由笔记。第 2 批有明确页码和字段。最后一批仍在当前请求中。
        path = "凭证.pdf"
        user = self._transcription(path)

        def batch(first, last, body=None):
            self.store.add_event(self.sid, "tool_result", {
                "tool": "read_file", "ok": True, "image": "first", "images": ["image"] * (last - first + 1),
                "source_version": "v1", "content": json.dumps({"path": path, "pages": 8,
                                                               "view_pages": list(range(first, last+1))})})
            if body:
                self.store.add_event(self.sid, "assistant_message",
                                     {"content": path + " " + body, "tool_calls": [{"name": "read_file"}]})

        batch(1, 2, "第1页原值 100001，第2页原值 100002。")
        batch(3, 6, "第3页 编号 = 100003；第4页 编号 = 100003；第5页 编号 = 100005；第6页 编号 = 100006")
        batch(7, 8)
        def check(fields):
            answer = path + " 100001，100002，" + fields + "，100007，100008\n全部读完。"
            return visualnotes.review(self.store, self.sid, user, answer, (), allow_retry=False)

        self.assertIsNone(check("100003，100003，100005，100006"))
        for middle in ("100003，100003，100005，100005", "100003，100005，100006",
                       "100003，100003，100006，100005"):
            with self.subTest(middle=middle):
                review = check(middle)
                self.assertIsNotNone(review)
                self.assertIn(path, review[2]["file_warning"])
                self.assertNotIn("全部读完", review[0])

    def test_abbreviated_or_reordered_scan_must_not_pass_when_every_page_has_an_explicit_note(self):
        user = self._transcription("多页.tif")
        for n, value in enumerate(["001100", "001111", "001100"], 1):
            self._scan_note(n, value)
        def check(line):
            return visualnotes.review(self.store, self.sid, user, "多页.tif " + line + "\n全部读完。", ())
        self.assertIsNone(check("001100、001111、001100"))
        for line in ("001100", "001111、001100、001100", "001100、001111"):
            with self.subTest(line=line):
                self.assertIsNotNone(check(line))

    def test_page_completion_does_not_hide_another_real_filename_with_hash(self):
        self.request("扫描.pdf", "扫描.pdf#另件.txt")
        self.result("扫描.pdf#另件.txt", offset=0, text="甲", total_chars=2, truncated=True)
        self.result("扫描.pdf#1", pages=1, page=1, image=True, view_pages=[1])
        self.assertIn("扫描.pdf#另件.txt", self.notice() or "")
        self.assertIn("offset=1", self.notice() or "")

    def test_page_result_outside_the_requested_range_cannot_fill_the_gap(self):
        self.request("扫描.pdf")
        self.result("扫描.pdf#1", pages=2, page=1, image=True, view_pages=[1])
        self.result("扫描.pdf#1", pages=2, page=2, image=True, view_pages=[2])
        self.assertIn("缺第 2 页", self.notice() or "")
