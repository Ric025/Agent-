"""在并发回执和组合程序的真实落盘边界结束进程。两条排队消息必须按原 ID 和顺序交付。"""
import json
import multiprocessing
import os
from pathlib import Path
import signal
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent import tools
from helpers import Case, Env, HAS_LG, LG_SKIP, SLOW, wait_until
from test_subagents import tc
from test_program_tools import PARALLEL, OUTPUT
from test_parallel_recovery import queue, QUEUED
from test_tool_batch import read


def crash(pipe, tmp, kernel, stage):
    tempfile.tempdir = tmp
    direct = stage == "batch"
    calls = tc(*map(read, ["甲.txt", "乙.txt", "丙.txt"])) if direct else tc(("run_code", {"code": PARALLEL+OUTPUT}))
    e = Env([calls], mode="full", kernel=kernel)
    for name in ("甲", "乙", "丙"):
        e.write(name+".txt", "记录" + name)
    if stage in ("approval", "source", "disabled"):
        e.rt.set_tool_setting("write_file", "ask")

    entered = threading.Event()
    record = e.rt.mq.record_action_result

    def cut():
        entered.set()
        threading.Event().wait(40*SLOW)

    def at_receipt(ctx, aid, *args, **kwargs):
        action = ctx.store.action(aid)
        kind = action["tool"]
        if kind == "write_file" and stage == "uncertain":
            cut()
        if kind == "run_code" and stage == "parent":
            cut()
        value = record(ctx, aid, *args, **kwargs)
        if (kind == "write_file" and stage == "committed") or (kind == "read_file" and direct):
            cut()
        return value

    e.rt.mq.record_action_result = at_receipt
    sid = e.start("整理材料")
    if stage in ("approval", "source", "disabled"):
        assert e.wait_status(sid, "waiting_approval")
        assert wait_until(lambda: e.rt.store.actions(sid, "awaiting"), 8)
    else:
        assert entered.wait(15*SLOW)
    for msg in QUEUED:
        assert e.rt.submit(sid, msg)["queued"]
    pipe.send((e.home, e.root, sid, queue(e.rt, sid)))
    threading.Event().wait(40*SLOW)


class Restart(Case):
    kernel = "builtin"

    def exercise(self, stage):
        tmp = tempfile.TemporaryDirectory(prefix="ca_dispatch_recovery_")
        self.addCleanup(tmp.cleanup)
        mp = multiprocessing.get_context("spawn")
        parent, child = mp.Pipe()
        process = mp.Process(target=crash, args=(child, tmp.name, self.kernel, stage))
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(30*SLOW))
            home, root, sid, queued = parent.recv()
        finally:
            if process.is_alive():
                process.kill()
            process.join(10*SLOW)
            parent.close()
        self.assertNotIn(process.exitcode, (None, 0))
        if os.name != "nt":
            self.assertEqual(process.exitcode, -signal.SIGKILL)
        process.close()

        e = self.env([{"content":"已核实"}]*6, mode="full", kernel=self.kernel, home=home, root=root)
        e.rt.recover()
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(queue(e.rt, sid), queued)
        self.assertEqual([(s["id"], s["queue_count"]) for s in e.rt.recoverable_sessions()], [(sid, 2)])
        self.assertEqual(e.mock.calls, [])
        results = e.results(sid)
        reads = [a for a in e.rt.store.actions(sid) if a["tool"] == "read_file"]
        self.assertEqual(len(reads), 3 if stage == "batch" else 2)
        self.assertEqual(len(results), 0 if stage == "batch" else (3 if stage == "parent" else 2))
        if stage == "source":
            e.write("甲.txt", "换了原件")
        if stage == "disabled":
            e.rt.set_tool_setting("write_file", "deny")
        read_again, wrote = [], []
        get, put = (tools.REGISTRY[k].handler for k in ("read_file", "write_file"))

        def track(ctx, **kwargs):
            read_again.append(kwargs["path"])
            return get(ctx, **kwargs)

        def record(ctx, **kwargs):
            wrote.append(kwargs["path"])
            return put(ctx, **kwargs)

        with patch.object(tools.REGISTRY["read_file"], "handler", track), \
                patch.object(tools.REGISTRY["write_file"], "handler", record):
            e.rt.control(sid, "resume")
            if stage == "approval":
                self.assertTrue(e.wait_status(sid, "waiting_approval"))
                a, = e.rt.store.actions(sid, "awaiting")
                e.rt.decide(a["id"], True)
            self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) and e.rt.wait_idle(sid, .1), 15))
        self.assertEqual(e.status(sid), "done", e.rt.store.session(sid)["meta"])
        self.assertEqual(queue(e.rt, sid), [])
        self.assertEqual([t["payload"]["text"] for t in e.events(sid, ("user_message",))], ["整理材料", *QUEUED])
        self.assertEqual(e.rt.store.actions(sid, "awaiting"), [])
        self.assertEqual(len({r["call_id"] for r in e.results(sid)}), len(e.results(sid)))
        if stage == "batch":
            self.assertCountEqual(read_again, ["乙.txt", "丙.txt"])
            self.assertEqual([p["ok"] for p in e.results(sid)], [True]*3)
            self.assertEqual([json.loads(p["content"])["path"] for p in e.results(sid)], ["甲.txt","乙.txt","丙.txt"])
        else:
            self.assertEqual(read_again, [])
            self.assertEqual(wrote, ["结果.txt"] if stage == "approval" else [])
            if stage in ("source", "disabled"):
                self.assertFalse(Path(root, "结果.txt").exists())
                self.assertFalse(e.results(sid)[-1]["ok"])
            else:
                self.assertEqual(e.read("结果.txt"), "记录甲/记录乙")
                self.assertEqual(len(e.events(sid, ("artifact",))), 1)
                self.assertEqual(e.results(sid)[-1]["code"], "unknown_result" if stage == "uncertain" else "ok")

    def test_batch_committed_before_event(self):
        self.exercise("batch")

    def test_approval(self):
        self.exercise("approval")

    def test_disabled_after_restart(self):
        self.exercise("disabled")

    def test_source_replaced_after_restart(self):
        self.exercise("source")

    def test_write_running_unknown_not_retried(self):
        self.exercise("uncertain")

    def test_write_committed_before_event(self):
        self.exercise("committed")

    def test_outer_still_running_after_child(self):
        self.exercise("parent")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphRestart(Restart):
    kernel = "langgraph"
