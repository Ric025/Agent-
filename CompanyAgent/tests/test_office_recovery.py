"""真实强杀 Office 工具父进程，检查本地回执、原件和两条排队消息。COM 调用使用离线替身。"""
from __future__ import annotations

import json
import multiprocessing as mp
import tempfile
import threading
import unittest
from pathlib import Path

from docx import Document
from openpyxl import load_workbook

from agent import desktop
from agent.tools import fs
from helpers import Case, Env, HAS_LG, LG_SKIP, SLOW, wait_until
from native_fixtures import OfficeStub
from test_desktop_office import doc, excel, word

QUEUED = ["排队甲", "排队乙"]


def _queue(rt, sid):
    return [(row["id"], row["text"]) for row in rt.mq.items(sid)]


def _cut(pipe, temp, kernel, boundary, original, spreadsheet):
    tempfile.tempdir = temp
    bridge = OfficeStub()
    desktop.register(bridge.driver)
    script = [word(action="append", path="清单.docx", text="追加一次")]
    if spreadsheet:
        script = [excel(action="create", path="核对.xlsx", rows=[["0012", 65], ["0079", 23], ["合计", "=SUM(B1:B2)"]])]
    elif not original:
        script.insert(0, word(action="create", path="清单.docx", text="初稿"))
    e = Env(script, kernel=kernel, mode="full", model={"retries": 0, "caps": {"tools": True}})
    rt, sid = e.rt, e.new_session()
    if original:
        doc(Path(e.root) / "清单.docx", "初稿")
    blocked = threading.Event()
    def cut(point):
        if boundary == point and (spreadsheet or bridge.calls[-1]["action"] == "append"):
            blocked.set()
            threading.Event().wait(120 * SLOW)
    bridge.before = lambda job: cut("working")
    publish, record, emit = fs.publish, rt.mq.record_action_result, rt.emit
    def before_publish(*args, **kwargs):
        cut("installed")
        return publish(*args, **kwargs)
    def before_result(*args, **kwargs):
        cut("registered")
        return record(*args, **kwargs)
    def before_event(sid, kind, *args, **kwargs):
        if kind == "artifact":
            cut("inserted")
        return emit(sid, kind, *args, **kwargs)
    fs.publish = before_publish
    rt.mq.record_action_result = before_result
    rt.emit = before_event
    rt.submit(sid, "请核对本轮文件")
    if original:
        if not wait_until(lambda: rt.store.actions(sid, states=("awaiting",)), 15):
            raise AssertionError("未收到原件审批")
        rt.decide(rt.store.actions(sid)[0]["id"], True)
    if not blocked.wait(20 * SLOW):
        raise AssertionError("未到达崩溃位置")
    for msg in QUEUED:
        if not rt.submit(sid, msg)["queued"]:
            raise AssertionError("插话未排队")
    work = str(Path(bridge.calls[-1]["output"]).parent)
    pipe.send((e.home, e.root, sid, rt.store.actions(sid)[-1]["id"], _queue(rt, sid), work))
    threading.Event().wait(120 * SLOW)


class Restart(Case):
    kernel = "builtin"

    def exercise(self, stage, *, original=False, edit=False, spreadsheet=False, repeat=False):
        with tempfile.TemporaryDirectory(prefix="ca-office-restart-") as temp:
            pool = mp.get_context("spawn")
            parent, child = pool.Pipe(duplex=False)
            proc = pool.Process(target=_cut, args=(child, temp, self.kernel, stage, original, spreadsheet))
            proc.start()
            child.close()
            try:
                self.assertTrue(parent.poll(40 * SLOW), "没有到达强杀点")
                home, root, sid, aid, queued, scratch = parent.recv()
            finally:
                if proc.is_alive():
                    proc.kill()
                proc.join(10)
                parent.close()
            self.assertFalse(proc.is_alive())
            bridge = OfficeStub()
            desktop.register(bridge.driver)
            script = [{"content": "请核对结果。" if edit else "本次核对结束。"},
                      {"content": "收到甲"}, {"content": "收到乙"}]
            if repeat:
                script.insert(0, word(action="append", path="清单.docx", text="追加一次"))
            e = self.env(script, home=home, root=root, kernel=self.kernel, mode="full",
                         model={"retries": 0, "caps": {"tools": True}})
            rt = e.rt
            try:
                scratch = Path(scratch)
                # mq 落工具结果前，工具函数已退出，正常清理已完成。更早的强杀由启动恢复清理。
                self.assertEqual(scratch.is_dir(), stage != "registered")
                self.assertTrue(scratch.is_relative_to(Path(home)))
                unrelated = scratch / "员工文档.txt"
                if edit:
                    unrelated.write_text("保留", encoding="utf-8")
                self.assertIn(sid, rt.recover())
                self.assertFalse(any(scratch.glob("input.*")))
                self.assertFalse(any(scratch.glob("output.*")))
                if edit:
                    self.assertEqual(unrelated.read_text(encoding="utf-8"), "保留")
                else:
                    self.assertFalse(scratch.exists())
                self.assertEqual(e.status(sid), "paused")
                self.assertIn(sid, [s["id"] for s in rt.recoverable_sessions()])
                self.assertEqual(_queue(rt, sid), queued)
                self.assertEqual([q[1] for q in queued], QUEUED)
                self.assertFalse(bridge.calls)
                path = Path(root) / "清单.docx"
                if edit:
                    doc(path, "员工刚刚修改")
                rt.control(sid, "resume")
                self.assertTrue(wait_until(lambda: not rt.mq.count(sid) or e.status(sid) in ("failed", "paused"), 20))
                self.assertTrue(rt.wait_idle(sid, 25))
                self.assertEqual(e.status(sid), "done", rt.store.session(sid)["meta"])
                self.assertFalse(_queue(rt, sid))
                self.assertEqual([x["payload"]["text"] for x in e.events(sid, ("user_message",))][1:], QUEUED)
                self.assertEqual([x["payload"]["content"] for x in e.events(sid, ("assistant_message",))
                                  if not x["payload"].get("tool_calls")][-2:], ["收到甲", "收到乙"])
                matched = [r for r in e.results(sid) if r.get("action_id") == aid]
                self.assertEqual(len(matched), 1)
                if edit:
                    self.assertFalse(matched[0]["ok"])
                    self.assertFalse(bridge.calls)
                    self.assertEqual(Document(path).paragraphs[0].text, "员工刚刚修改")
                    self.assertEqual(rt.store.action(aid)["state"], "unknown")
                    return
                self.assertTrue(matched[0]["ok"], matched)
                data = json.loads(matched[0]["content"])
                self.assertTrue(data["verified"] and data["reopened"])
                self.assertEqual(rt.store.action(aid)["state"], "done")
                self.assertEqual(len(bridge.calls), int(stage == "working"))
                self.assertEqual(len(e.events(sid, ("approval_requested",))), int(original))
                expected = 1 if spreadsheet or original else 2
                self.assertEqual(len(e.events(sid, ("artifact",))), expected)
                artifacts = rt.store.q("SELECT * FROM artifacts WHERE session_id=?", (sid,))
                self.assertEqual(len(artifacts), expected)
                self.assertEqual(data["version"], expected)
                if original:
                    self.assertIsNone(artifacts[0]["hash"])
                if spreadsheet:
                    self.assertEqual(data["values"][-1], ["合计", 88])
                    wb = load_workbook(Path(root) / "核对.xlsx")
                    self.assertEqual(wb.active["B3"].value, "=SUM(B1:B2)")
                    wb.close()
                else:
                    self.assertEqual([p.text for p in Document(path).paragraphs], ["初稿", "追加一次"])
            finally:
                e.close()
                desktop.unregister(bridge.driver)

    def test_before_office_reenters_only_staged_work(self):
        self.exercise("working")

    def test_after_install_recovers_exact_receipt_without_repeating_append(self):
        self.exercise("installed")

    def test_after_insert_restores_only_missing_event_and_rejects_repeated_append(self):
        self.exercise("inserted", repeat=True)

    def test_after_publish_does_not_duplicate_artifact_or_repeat_same_call(self):
        self.exercise("registered", repeat=True)

    def test_same_filename_with_new_bytes_does_not_count_as_success(self):
        self.exercise("installed", edit=True)

    def test_approved_original_never_becomes_agent_owned(self):
        self.exercise("installed", original=True)

    def test_change_during_downtime_revokes_reexecution(self):
        self.exercise("working", original=True, edit=True)

    def test_excel_reconciles_without_second_write(self):
        self.exercise("installed", spreadsheet=True)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LangGraphRestart(Restart):
    kernel = "langgraph"
