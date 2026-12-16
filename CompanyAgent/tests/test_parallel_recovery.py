"""并行读件在预算用尽、进程退出和结果写回边界上的恢复回归。仅使用临时目录及 MockLLM。"""
from __future__ import annotations

import io
import json
import multiprocessing
import os
import re
import signal
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import Case, Env, HAS_LG, LG_SKIP, SLOW, wait_until
from agent.doctext import view_url
from agent.llm import MockLLM
from test_doctext import NEED_PIL, image_parts, png
from test_subagents import text_of


REQUEST = "请逐份核对这批材料的全文，每份单独一行，带文件名，抄录编号原值。"
FILES = ["材料%02d.txt" % i for i in range(1, 7)]
PICTURE = "材料01.png"
DOCUMENT = "材料01.docx"
PICTURE_CODES = {PICTURE: ["610001"], DOCUMENT: ["610001", "720003"]}
QUEUED = ["排队甲", "排队乙"]
ANSWER = "\n".join(name + " " + str(610001 + i) for i, name in enumerate(FILES))
REPORTED = ("parent_answer", "before_delivery", "after_delivery")


def children(rt, sid):
    return sorted((s for s in rt.store.sessions(kind="sub") if s["parent_id"] == sid),
                  key=lambda s: s["meta"]["child_index"])


def queue(rt, sid):
    return [(it["id"], it["text"]) for it in rt.mq.items(sid)]


class Reader:
    """只从收到的工具结果拿编号。首组第一次答复之前可停住，让两条消息稳定进入队列。"""

    def __init__(self, hold=False):
        self.ready = threading.Event()
        self.release = threading.Event()
        self.groups = []
        if not hold:
            self.release.set()

    def __call__(self, messages, tools):
        users = [text_of(m["content"]) for m in messages if m["role"] == "user"]
        if users[-1] in QUEUED:
            return {"content": "收到" + users[-1][-1]}
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if "本组" not in users[0]:
            lines = [line for r in results for child in r.get("reports", []) for line in child["report"].splitlines()]
            return {"content": "\n".join(sorted(lines)) or "没有分组结果"}
        group = [f for f in FILES + list(PICTURE_CODES) if f in users[0]]
        self.groups.append(group)
        if FILES[0] in group and not self.release.is_set():
            self.ready.set()
            if not self.release.wait(20 * SLOW):
                return {"error": "测试没有放行首组"}
        rows = []
        for name in group:
            if name in PICTURE_CODES:
                codes = PICTURE_CODES[name]
                expected = [view_url(png(text=code)) for code in codes]
                seen = [url for _, url in image_parts(messages)] == expected
                rows.append(name + " " + (" ".join(codes) if seen else "没有收到原图"))
                continue
            chunks = [r for r in results if r.get("path") == name]
            if chunks and chunks[-1].get("next_offset"):
                return {"tool_calls": [("read_file", {"path": name, "offset": chunks[-1]["next_offset"]})]}
            text = "".join(r.get("text", "") for r in chunks)
            rows.append(name + " " + " ".join(re.findall(r"\d{6}", text)))
        return {"content": "\n".join(rows)}


def run_until_cut(pipe, temp, kernel, boundary):
    """在真实持久化动作之间挂起工作线程，父进程收到信号后直接杀掉整个运行时。"""
    tempfile.tempdir = temp  # 强杀后由父进程连同 Env 的临时文件一起清理。
    image_case = boundary.startswith("image_")
    media = DOCUMENT if boundary == "image_book" else PICTURE
    files = [media] + FILES[1:] if image_case else FILES
    reader = Reader(hold=not image_case)
    # 明确走分组分支，以便在子任务提交的各个边界结束进程。
    e = Env([reader] * 20, mode="full", kernel=kernel, model={"retries": 0, "caps": {"vision": True}},
            subagents={"strategy": "groups"})
    for i, name in enumerate(files):
        if name == PICTURE:
            (Path(e.root) / name).write_bytes(png(text="610001"))
        elif name == DOCUMENT:
            import docx
            doc = docx.Document()
            for code in PICTURE_CODES[name]:
                doc.add_picture(io.BytesIO(png(text=code)))
            doc.save(Path(e.root) / name)
        else:
            e.write(name, "编号 " + str(610001 + i))
    rt, sid = e.rt, e.new_session()
    emit, record = rt.emit, rt.mq.record_action_result
    blocked = threading.Event()

    def cut():
        blocked.set()
        threading.Event().wait(60 * SLOW)

    def emit_event(session, kind, payload, *args, **kwargs):
        event = emit(session, kind, payload, *args, **kwargs)
        if boundary == "child_answer" and session != sid and kind == "assistant_message" and not payload.get("tool_calls"):
            if FILES[0] in payload.get("content", ""):
                cut()
        if boundary == "parent_result" and session == sid and kind == "tool_result":
            cut()
        if boundary == "parent_answer" and session == sid and kind == "assistant_message" and not payload.get("tool_calls"):
            cut()
        if boundary == "image_result" and kind == "tool_result" and payload.get("image"):
            cut()
        return event

    def record_result(ctx, action_id, *args, **kwargs):
        if ctx.sid == sid and boundary == "before_commit":
            cut()
        text = record(ctx, action_id, *args, **kwargs)
        if ctx.sid == sid and boundary == "after_commit":
            cut()
        if boundary in ("image_action", "image_book") and ctx.is_sub and rt.store.action(action_id)["args"].get("path") == media:
            cut()
        return text

    if boundary == "before_delivery":
        # 已执行 DELETE，仍在 _deliver 的事务里，崩溃后第一条应留在队列。
        add = rt.store.add_event

        def add_event(session, kind, payload, *args, **kwargs):
            if session == sid and kind == "user_message" and payload.get("text") == QUEUED[0]:
                cut()
            return add(session, kind, payload, *args, **kwargs)

        rt.store.add_event = add_event
    elif boundary == "after_delivery":
        # 队首已交接为正式 user_message，新一轮线程尚未启动。
        publish = rt._publish_stored

        def publish_event(event):
            if (event["session_id"] == sid and event["type"] == "user_message"
                    and event["payload"].get("text") == QUEUED[0]):
                cut()
            return publish(event)

        rt._publish_stored = publish_event

    rt.emit = emit_event
    rt.mq.record_action_result = record_result
    rt.submit(sid, REQUEST, files=files)
    if not (blocked if image_case else reader.ready).wait(12 * SLOW):
        raise RuntimeError("首组没有到达预定步骤")
    for msg in QUEUED:
        if not rt.submit(sid, msg)["queued"]:
            raise RuntimeError("消息没有排队")
    queued = queue(rt, sid)
    if not wait_until(lambda: sum(s["status"] == "done" for s in children(rt, sid)) == 2, 12):
        raise RuntimeError("另外两组没有完成")
    reader.release.set()
    if not blocked.wait(12 * SLOW):
        raise RuntimeError("没有到达中断点 " + boundary)
    pipe.send((e.home, e.root, sid, queued))
    pipe.recv()


class ParallelRecovery(Case):
    kernel = "builtin"

    def check_finished(self, e, sid, aid, prior, original_reads, expected=ANSWER, additional_reads=0,
                       request=REQUEST, unit="files"):
        # 两条消息在上一轮线程正式结束后分别启动。只等一次 idle 会在两个轮次之间提前返回。
        self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) or e.status(sid) in ("failed", "paused"), 20))
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done", e.rt.store.session(sid)["meta"])
        self.assertEqual(queue(e.rt, sid), [])
        self.assertFalse(e.rt.recoverable_sessions())
        actions = e.rt.store.actions(sid)
        self.assertEqual([(a["id"], a["tool"], a["state"]) for a in actions], [(aid, "spawn_agent", "done")])
        self.assertEqual([(r.get("action_id"), r.get("ok")) for r in e.results(sid)], [(aid, True)])
        subs = children(e.rt, sid)
        self.assertEqual([s["id"] for s in subs], list(prior))
        self.assertEqual([s["status"] for s in subs], ["done"] * len(prior))
        reports = json.loads(e.results(sid)[0]["content"])["reports"]
        self.assertEqual([r["status"] for r in reports], ["done"] * len(prior))
        self.assertEqual([r[unit] for r in reports], [s["meta"]["auto_" + unit] for s in subs])
        read_ids = []
        for sub in subs:
            child = sub["id"]
            if prior[child] is not None:
                self.assertEqual(e.events(child), prior[child], "已完成子会话被重新执行")
            self.assertEqual(sub["meta"]["parent_action_id"], aid)
            self.assertEqual(len(e.events(child, ("user_message",))), 1)
            results = e.results(child)
            ids = [r["action_id"] for r in results]
            self.assertCountEqual(ids, [a["id"] for a in e.rt.store.actions(child)])
            self.assertTrue(all(r["ok"] for r in results))
            read_ids.extend(ids)
        self.assertTrue(set(original_reads) <= set(read_ids))
        self.assertEqual(len(read_ids), len(set(read_ids)))
        self.assertEqual(len(read_ids), len(original_reads) + additional_reads)
        timeline = [ev["payload"].get("text" if ev["type"] == "user_message" else "content")
                    for ev in e.events(sid, ("user_message", "assistant_message")) if not ev["payload"].get("tool_calls")]
        if callable(expected):
            expected(timeline[1])
            expected = timeline[1]
        self.assertEqual(timeline, [request, expected, QUEUED[0], "收到甲", QUEUED[1], "收到乙"])

    def row_retry_after_restart(self, stage, *, small_window=False):
        from realmodel import case_intake
        request, items = case_intake.generate(seed=223, count=80)
        rows = ["{index}. {ticket} {branch} {category}".format(**item) for item in items]
        held, release, restarted = threading.Event(), threading.Event(), threading.Event()
        replay = []

        def answer(messages, tools):
            users = [text_of(m["content"]) for m in messages if m["role"] == "user"]
            if users[-1] in QUEUED:
                return {"content": "收到" + users[-1][-1]}
            parent = any(m["role"] == "tool" for m in messages)
            source = users[0]
            if small_window and parent:
                call = next(m for m in messages if m.get("tool_calls"))["tool_calls"][0]
                args = json.loads(call["function"]["arguments"])
                source = "\n".join(args["tasks"])
            group = [i for i, item in enumerate(items) if item["text"] in source]
            if not group or tools:
                return {"error": "没有分到正确的条目，或收到意外的工具定义"}
            bad = (parent if stage == "parent" else not parent and 0 in group)
            if restarted.is_set():
                replay.append(group)
            elif bad:
                held.set()
                release.wait(15 * SLOW)
                group.pop(0)
            return {"content": "\n".join(rows[i] for i in group)}

        env = self.lg_env if self.kernel == "langgraph" else self.env
        e = env([answer] * 25, mode="full")
        if small_window:
            from agent import tools
            e.cfg.update({"model": {"context_window": 16384, "max_output": 4096}})
            for name in tools.REGISTRY.keys() - {"spawn_agent"}:
                e.rt.store.set_tool_setting(name, "deny")
        sid = e.new_session()
        e.rt.submit(sid, request)
        try:
            self.assertTrue(held.wait(15 * SLOW))
            for msg in QUEUED:
                self.assertTrue(e.rt.submit(sid, msg)["queued"])
            queued = queue(e.rt, sid)
        finally:
            release.set()
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "paused")
        subs = children(e.rt, sid)
        self.assertEqual(len(subs), 8)
        prior = {s["id"]: e.events(s["id"]) if s["status"] == "done" else None for s in subs}
        self.assertEqual(sum(v is not None for v in prior.values()), 8 if stage == "parent" else 7)
        if small_window:
            pending = e.events(sid, ("summary",))[-1]["payload"]
            self.assertTrue(pending["item_active"])
            self.assertEqual(pending["item_batches"], 0)
            self.assertEqual(pending["upto_seq"], e.events(sid, ("user_message",))[0]["seq"])
        aid = e.rt.store.actions(sid)[0]["id"]
        self.check_calls(e.mock)
        restarted.set()
        e.restart(mock=MockLLM([answer] * 20))
        e.rt.recover()
        self.assertFalse(e.mock.calls)
        self.assertEqual(queue(e.rt, sid), queued)
        e.rt.control(sid, "resume")
        self.check_finished(e, sid, aid, prior, [], expected="\n".join(rows), request=request, unit="items")
        self.assertEqual(replay, ([list(range(10))] if stage == "child" else []) + [list(range(80))])

    def test_restart_rechecks_only_the_group_with_a_missing_item(self):
        self.row_retry_after_restart("child")

    def test_restart_rechecks_only_the_parent_when_reports_are_complete(self):
        self.row_retry_after_restart("parent")

    def test_restart_during_small_window_aggregation_keeps_rows_reports_and_queue(self):
        self.row_retry_after_restart("parent", small_window=True)

    def test_stop_inside_child_parser_keeps_uncommitted_read_for_same_action_after_restart(self):
        self.parser_restart(shutdown=False)

    def test_shutdown_during_child_read_keeps_uncommitted_action_and_queue(self):
        self.parser_restart(shutdown=True)

    def parser_restart(self, *, shutdown):
        from unittest.mock import patch
        from agent import cancellation, tools
        e = self.env([Reader()]*32, mode="full", kernel=self.kernel, subagents={"strategy": "groups"},
                     budgets={"tool_result_chars": 6000})
        for i, name in enumerate(FILES):
            e.write(name, ("交" * 10800 if i == 0 else "") + "编号 " + str(610001 + i))
        tool = tools.REGISTRY["read_file"]
        original = tool.handler
        blocked, release = threading.Event(), threading.Event()
        interrupted = []

        def read(ctx, **args):
            if args["path"] == FILES[0] and args.get("offset") == 5000:
                interrupted.append((ctx.sid, ctx.action_id, ctx.call_id))
                blocked.set()
                if not wait_until(lambda: release.is_set() or ctx.rt.closing, 15):
                    raise RuntimeError("没有等到停止")
                cancellation.checkpoint()
            return original(ctx, **args)

        sid = e.new_session()
        with patch.object(tool, "handler", read):
            try:
                e.rt.submit(sid, REQUEST, files=FILES)
                self.assertTrue(blocked.wait(10 * SLOW))
                for msg in QUEUED:
                    self.assertTrue(e.rt.submit(sid, msg)["queued"])
                queued = queue(e.rt, sid)
                if shutdown:
                    e.restart(mock=MockLLM([Reader()]*32))
                    e.rt.recover()
                else:
                    e.rt.control(sid, "pause")
            finally:
                release.set()
            self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "paused")
        child, aid, call_id = interrupted[0]
        self.assertFalse(any(r["call_id"] == call_id for r in e.results(child)))
        self.assertIn(e.rt.store.action(aid)["state"], ("running", "approved") if shutdown else ("approved",))
        subs = children(e.rt, sid)
        prior = {s["id"]: e.events(s["id"]) if s["status"] == "done" else None for s in subs}
        parent = e.rt.store.actions(sid)[0]["id"]
        saved = [r["action_id"] for s in subs for r in e.results(s["id"])]
        if not shutdown:
            self.check_calls(e.mock)
            e.restart(mock=MockLLM([Reader()]*32))
            e.rt.recover()
        self.assertFalse(e.mock.calls)
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(queue(e.rt, sid), queued)
        e.rt.control(sid, "resume")
        self.check_finished(e, sid, parent, prior, saved, additional_reads=8-len(saved))
        self.assertEqual([(r["action_id"], r["ok"]) for r in e.results(child) if r["call_id"] == call_id],
                         [(aid, True)])

    def budget_case(self, restart, steps=2):
        reader = Reader(hold=True)
        env = self.lg_env if self.kernel == "langgraph" else self.env
        e = env([reader] * 30, mode="full", budgets={"sub_agent_steps": steps, "tool_result_chars": 6000})
        for i, name in enumerate(FILES):
            e.write(name, ("交" * 10800 if i == 0 else "") + "编号 " + str(610001 + i))
        sid = e.new_session()
        e.rt.submit(sid, REQUEST, files=FILES)
        if steps == 1:
            # 自动投递的首轮 read_file 就占一步，第一轮三个组都没有机会问模型。
            self.assertTrue(e.rt.wait_idle(sid, 20))
            self.assertEqual(e.status(sid), "paused")
            self.assertEqual([s["status"] for s in children(e.rt, sid)], ["paused"] * 3)
            self.assertEqual(len(e.mock.calls), 0)
            e.rt.control(sid, "resume")
        try:
            self.assertTrue(reader.ready.wait(12 * SLOW))
            for msg in QUEUED:
                self.assertTrue(e.rt.submit(sid, msg)["queued"])
            queued = queue(e.rt, sid)
        finally:
            reader.release.set()
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(queue(e.rt, sid), queued)
        self.assertFalse(e.results(sid))
        aid = e.rt.store.actions(sid)[0]["id"]
        subs = children(e.rt, sid)
        self.assertCountEqual([s["status"] for s in subs], ["done", "done", "paused"])
        pending = next(s for s in subs if s["status"] == "paused")
        self.assertEqual(pending["meta"]["reason"], "步数用尽")
        notices = [v["payload"]["text"] for v in e.events(sid, ("notice",)) if "2/3" in v["payload"].get("text", "")]
        self.assertTrue(notices)
        self.assertIn("第 %d 组" % (pending["meta"]["child_index"] + 1), notices[-1])
        self.assertIn("步数上限", notices[-1])
        self.assertIn("继续", notices[-1])
        prior = {s["id"]: e.events(s["id"]) if s["status"] == "done" else None for s in subs}
        reads = [r["action_id"] for s in subs for r in e.results(s["id"])]
        self.assertEqual(len(reads), 7)
        after = Reader()
        if restart:
            self.check_calls(e.mock)
            e.restart(mock=MockLLM([after] * 20))
            e.rt.recover()
            self.assertFalse(e.mock.calls)
        else:
            e.mock.script = [after] * 20
        self.assertEqual(queue(e.rt, sid), queued)
        e.rt.control(sid, "resume")
        if steps == 1:
            # 本次只够读完最后一段。再次重启后只差模型提交结论。
            self.assertTrue(e.rt.wait_idle(sid, 20))
            self.assertEqual(e.status(sid), "paused")
            self.assertEqual(e.status(pending["id"]), "paused")
            self.assertEqual(after.groups, [pending["meta"]["auto_files"]])
            self.assertEqual(queue(e.rt, sid), queued)
            self.assertFalse(e.results(sid))
            self.check_calls(e.mock)
            e.restart(mock=MockLLM([after] * 20))
            e.rt.recover()
            e.rt.control(sid, "resume")
        self.check_finished(e, sid, aid, prior, reads, additional_reads=1)
        self.assertEqual(after.groups, [pending["meta"]["auto_files"]] * 2)
        offsets = [a["args"].get("offset", 0) for a in e.rt.store.actions(pending["id"])
                   if a["args"].get("path") == FILES[0]]
        self.assertEqual(offsets, [0, 5000, 10000])

    def test_subagent_step_budget_resumes_in_process(self):
        self.budget_case(False)

    def test_subagent_step_budget_resumes_after_restart(self):
        self.budget_case(True)

    def test_one_step_budget_survives_repeated_resumes_and_restarts(self):
        self.budget_case(True, steps=1)

    def crash_case(self, boundary, replace_after_kill=False):
        temp = tempfile.TemporaryDirectory(prefix="ca_parallel_crash_")
        self.addCleanup(temp.cleanup)
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=run_until_cut, args=(child, temp.name, self.kernel, boundary))
        proc.start()
        child.close()
        try:
            self.assertTrue(parent.poll(45 * SLOW), "没有等到中断点 " + boundary)
            home, root, sid, queued = parent.recv()
        finally:
            if proc.is_alive():
                proc.kill()
            proc.join(10 * SLOW)
            parent.close()
        self.assertNotIn(proc.exitcode, (None, 0))
        if os.name != "nt":
            self.assertEqual(proc.exitcode, -signal.SIGKILL)
        proc.close()

        if replace_after_kill:
            new = Path(root) / "改版.tmp"
            new.write_text("员工的新版本 999999", encoding="utf-8")
            new.replace(Path(root) / FILES[0])

        reader = Reader()
        e = self.env([reader] * 20, mode="full", kernel=self.kernel, home=home, root=root)
        delivered = boundary == "after_delivery"
        remaining = queued[1:] if delivered else queued
        self.assertEqual(e.status(sid), "done" if boundary == "before_delivery" else "running")
        self.assertEqual(queue(e.rt, sid), remaining)
        self.assertEqual([msg for _, msg in queued], QUEUED)
        self.assertEqual(len(e.events(sid, ("user_message",))), 1 + int(delivered))
        action, = e.rt.store.actions(sid)
        committed = boundary in ("after_commit", "parent_result") + REPORTED
        self.assertEqual(action["state"], "done" if committed else "running")
        self.assertEqual(len(e.results(sid)), int(boundary in ("parent_result",) + REPORTED))
        subs = children(e.rt, sid)
        image_case = boundary.startswith("image_")
        self.assertEqual([s["status"] for s in subs],
                         ["running" if image_case or boundary == "child_answer" else "done", "done", "done"])
        prior = {s["id"]: e.events(s["id"]) if s["status"] == "done" else None for s in subs}
        answers = {s["id"]: e.events(s["id"], ("assistant_message",)) for s in subs}
        reads = [a["id"] for s in subs for a in e.rt.store.actions(s["id"]) if a["state"] == "done"]
        self.assertEqual(len(reads), 6)
        pending_image = boundary in ("image_action", "image_book")
        self.assertEqual(sum(len(e.results(s["id"])) for s in subs), 5 if pending_image else 6)
        expected = ANSWER
        if replace_after_kill:
            def verify_current(body):
                self.assertIn(FILES[0], body)
                self.assertIn("版本", body)
                self.assertNotIn("610001", body)
                self.assertNotIn("999999", body)
                for line in ANSWER.splitlines()[1:]:
                    self.assertIn(line, body)
                self.assertEqual((Path(root) / FILES[0]).read_text(encoding="utf-8"), "员工的新版本 999999")
            expected = verify_current
        if image_case:
            media = DOCUMENT if boundary == "image_book" else PICTURE
            urls = [view_url(png(text=code)) for code in PICTURE_CODES[media]]
            expected = ANSWER.replace(FILES[0] + " 610001", media + " " + " ".join(PICTURE_CODES[media]))
            image_child = subs[0]["id"]
            image_action, = e.rt.store.actions(image_child)
            fields = image_action["result"].get("extra") or {}
            if pending_image:
                self.assertEqual(fields.get("image"), urls[0])
                if len(urls) > 1:
                    self.assertEqual(fields.get("images"), urls)
            else:
                self.assertFalse({"image", "images"}.intersection(fields))
        e.rt.recover()
        self.assertEqual(e.status(sid), "done" if boundary == "before_delivery" else "paused")
        self.assertFalse(e.mock.calls)
        self.assertEqual(queue(e.rt, sid), remaining)
        self.assertEqual([(s["id"], s["queue_count"]) for s in e.rt.recoverable_sessions()], [(sid, len(remaining))])
        e.rt.control(sid, "resume")
        self.check_finished(e, sid, action["id"], prior, reads, expected)
        if image_case:
            receipt, = e.results(image_child)
            self.assertEqual(receipt["image"], urls[0])
            self.assertEqual(receipt.get("images") or [receipt["image"]], urls)
            fields = e.rt.store.action(image_action["id"])["result"].get("extra") or {}
            self.assertFalse({"image", "images"}.intersection(fields), "事件已写好，动作不应再保留第二份图片")
            self.assertEqual(reader.groups, [[media]])
            answers.pop(image_child)
        else:
            self.assertEqual(reader.groups, [], "已经写下答复的子任务重新请求模型")
        self.assertEqual(len(e.mock.calls), 3 + int(image_case) - int(boundary in REPORTED))
        for child_id, events in answers.items():
            self.assertEqual(e.events(child_id, ("assistant_message",)), events)

    def test_restart_does_not_credit_or_reread_replaced_material_and_drains_queue(self):
        self.crash_case("parent_result", replace_after_kill=True)

    def test_kill_after_child_answer_before_status_done(self):
        self.crash_case("child_answer")

    def test_kill_before_parent_action_commit(self):
        self.crash_case("before_commit")

    def test_kill_after_parent_action_before_result_event(self):
        self.crash_case("after_commit")

    def test_kill_after_parent_result_before_report(self):
        self.crash_case("parent_result")

    def test_kill_after_parent_answer_before_status_done(self):
        self.crash_case("parent_answer")

    def test_kill_during_first_queued_message_delivery(self):
        for boundary in ("before_delivery", "after_delivery"):
            with self.subTest(boundary=boundary):
                self.crash_case(boundary)

    @NEED_PIL
    def test_kill_after_child_image_action_before_result_event(self):
        self.crash_case("image_action")

    @NEED_PIL
    def test_kill_after_child_multi_image_action_preserves_order_and_releases_copy(self):
        self.crash_case("image_book")

    @NEED_PIL
    def test_kill_after_child_image_result_before_model_request(self):
        self.crash_case("image_result")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGParallelRecovery(ParallelRecovery):
    kernel = "langgraph"
