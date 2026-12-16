"""已结束的对话可以归档。归档只改本地列表，不影响任务内容和恢复。"""
from helpers import ApiCase


class Archive(ApiCase):
    script = ["已继续。"]

    def setUp(self):
        super().setUp()
        self.rt = self.e.rt
        self.sid = self.rt.store.add_session(self.e.ws["id"], "已完成", mode="hspace",
                                              meta={"tags": ["制度"]})["id"]
        self.rt.store.set_session(self.sid, status="done")

    def archive(self, active=True, **extra):
        return self.req("PATCH", "/api/sessions/" + self.sid, dict(archived=active, **extra))

    def test_reversible_without_touching_history_or_scope(self):
        self.rt.emit(self.sid, "user_message", {"text": "合成年度总结"})
        before = self.rt.store.events(self.sid)
        for flag in (True, True, False, False):
            code, row = self.archive(flag)
            self.assertEqual(code, 200)
            self.assertEqual(bool(row["meta"].get("archived")), flag)
            self.assertEqual(row["title"], "已完成")
            self.assertEqual(row["meta"]["tags"], ["制度"])
            self.assertEqual(self.rt.store.events(self.sid), before)
        self.assertEqual(self.archive()[0], 200)
        self.rt.submit(self.sid, "继续整理下一期。")
        self.assertTrue(self.rt.wait_idle(self.sid, 10))
        self.assertNotIn("archived", self.rt.store.session(self.sid)["meta"])

    def test_active_recoverable_pending_and_queued_remain_visible(self):
        for status in ("running", "paused", "waiting_input", "waiting_approval", "failed"):
            with self.subTest(status=status):
                self.rt.store.set_session(self.sid, status=status)
                self.assertEqual(self.archive()[0], 409)
        self.rt.store.set_session(self.sid, status="done", meta={"handoff_seq": 123})
        self.assertEqual(self.archive()[0], 409)
        self.rt.store.set_session(self.sid, meta={})
        with self.rt.cv:
            self.rt.mq.add(self.sid, "保留这一条")
        self.assertEqual(self.archive()[0], 409)
        self.assertNotIn("archived", self.rt.store.session(self.sid)["meta"])
        self.assertEqual(self.rt.mq.count(self.sid), 1)
        self.assertIn(self.sid, [s["id"] for s in self.req("GET", "/api/sessions?recoverable=1")[1]])

    def test_even_a_stale_status_cannot_hide_an_approval(self):
        self.rt.store.add_action(self.sid, 1, "approval", "write_file", {}, "create", state="awaiting")
        self.assertEqual(self.archive()[0], 409)
        self.assertEqual(len(self.rt.store.actions(self.sid, states=("awaiting",))), 1)

    def test_search_includes_title_only_without_leaking_across_modes_or_projects(self):
        from urllib.parse import quote
        from agent.tools import history
        store = self.rt.store
        wid = self.e.ws["id"]
        other = store.add_workspace("其他", self.e.tmp)["id"]
        for w, mode in ((wid, "cariai"), (other, "hspace")):
            store.add_session(w, "HR-12 归档", mode=mode)
        store.add_session(wid, "HR-12 归档", kind="sub", parent_id=self.sid, mode="hspace")
        store.set_session(self.sid, title="HR-12 归档")
        self.assertEqual(self.archive()[0], 200)
        url = "/api/search?q=%s&workspace=%s&mode=hspace" % (quote("hr-12"), wid)
        hits = self.req("GET", url)[1]["hits"]
        self.assertEqual([r["session_id"] for r in hits], [self.sid])
        self.assertEqual(hits[0]["matches"], [])
        self.assertEqual(history.search(store, wid, "HR-12"), [])
        self.rt.emit(self.sid, "user_message", {"text": "查看 HR-12 的文件"})
        hits = self.req("GET", url)[1]["hits"]
        self.assertEqual(len(hits), 1)
        self.assertIn("查看", hits[0]["matches"][0]["snippet"])

    def test_reject_ambiguous_or_non_task_requests(self):
        self.assertEqual(self.archive("false")[0], 400)
        self.assertEqual(self.archive(True, title="别改标题")[0], 400)
        self.assertEqual(self.archive(True, tags=[])[0], 400)
        self.assertEqual(self.rt.store.session(self.sid)["meta"], {"tags": ["制度"]})
        self.sid = self.rt.store.add_session(self.e.ws["id"], kind="sub", parent_id=self.sid)["id"]
        self.assertEqual(self.archive()[0], 400)
