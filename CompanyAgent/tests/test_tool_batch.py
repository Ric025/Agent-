"""同一回复内的并发只读、独占操作的边界、回执及恢复。"""
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

from helpers import Case, HAS_LG, LG_SKIP, wait_until
from test_subagents import tc
from agent import tools


def read(path):
    return "read_file", {"path": path}


class Batch(Case):
    lg = False

    def make(self, *calls, **settings):
        e = (self.lg_env if self.lg else self.env)([tc(*calls), {"content": "结束"}], **settings)
        for i in range(6):
            e.write("%d.txt" % i, "交接编号 %d" % i)
        return e

    def run_calls(self, e, handler):
        with patch.object(tools.REGISTRY["read_file"], "handler", handler):
            sid = e.start("按顺序执行操作")
            self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(e.status(sid), "done")
        return sid

    def test_concurrent_reads_bounded_ordered_and_isolated(self):
        names = ["%d.txt" % i for i in range(6)]
        e = self.make(*map(read, names), tools={"max_parallel": 3})
        original = tools.REGISTRY["read_file"].handler
        barrier, lock = threading.Barrier(3, timeout=1.5), threading.Lock()
        seen, done, active = {}, [], set()
        peak = 0

        def reader(ctx, path, **kwargs):
            nonlocal peak
            with lock:
                active.add(path)
                peak = max(peak, len(active))
                seen[path] = (ctx.call_id, ctx.action_id)
            try:
                if int(path[0]) < 3 and not barrier.broken:
                    barrier.wait()
                if path.startswith("0"):
                    time.sleep(.08)
                return original(ctx, path, **kwargs)
            finally:
                with lock:
                    active.remove(path)
                    done.append((path, ctx.call_id, ctx.action_id))

        sid = self.run_calls(e, reader)
        self.assertEqual(peak, 3)
        self.assertNotEqual(done[0][0], "0.txt")
        self.assertEqual(len(done), 6)
        self.assertEqual({k: (c, a) for k, c, a in done}, seen)
        receipts = e.results(sid)
        self.assertEqual([json.loads(p["content"])["path"] for p in receipts], names)
        self.assertEqual([(p["call_id"], p["action_id"]) for p in receipts], [seen[n] for n in names])
        self.assertTrue(all(p.get("source_version") and p.get("ok") for p in receipts))
        self.assertEqual(len({p["action_id"] for p in receipts}), 6)

    def test_write_barrier_and_duplicate_file(self):
        e = self.make(read("0.txt"), read("1.txt"), ("write_file", {"path": "z.txt", "content": "新内容"}),
                      read("z.txt"), read("./z.txt"), read("2.txt"))
        original = tools.REGISTRY["read_file"].handler
        lock, active, violations = threading.Lock(), set(), []

        def reader(ctx, path, **kwargs):
            p = os.path.realpath(os.path.join(ctx.root, path))
            with lock:
                if p in active or os.path.exists(os.path.join(ctx.root, "z.txt")) == (path in ("0.txt", "1.txt")):
                    violations.append(path)
                active.add(p)
            try:
                time.sleep(.03)
                return original(ctx, path, **kwargs)
            finally:
                with lock:
                    if path in ("0.txt", "1.txt") and os.path.exists(os.path.join(ctx.root, "z.txt")):
                        violations.append(path)
                    active.discard(p)

        sid = self.run_calls(e, reader)
        self.assertEqual(violations, [])
        self.assertEqual([p["tool"] for p in e.results(sid)], ["read_file"]*2 + ["write_file"] + ["read_file"]*3)
        for p in e.results(sid)[3:5]:
            self.assertIn("新内容", p["content"])

    def test_free_slot_starts_next_read_before_slow_head_but_commits_in_order(self):
        names = [f"{i}.txt" for i in range(5)]
        e = self.make(*map(read, names), tools={"max_parallel": 2})
        original = tools.REGISTRY["read_file"].handler
        third, release = threading.Event(), threading.Event()

        def reader(ctx, path, **kwargs):
            if path == "0.txt":
                release.wait(6)
            elif path == "2.txt":
                third.set()
            return original(ctx, path, **kwargs)

        with patch.object(tools.REGISTRY["read_file"], "handler", reader):
            sid = e.start("逐项读取材料")
            try:
                self.assertTrue(third.wait(3), "第二个读取已经结束，空闲名额应继续处理第三份")
                self.assertEqual(e.results(sid), [])
            finally:
                release.set()
                self.assertTrue(e.rt.wait_idle(sid, 9))
        self.assertEqual([json.loads(p["content"])["path"] for p in e.results(sid)], names)

    def test_exclusive_with_manual_approval(self):
        e = self.make(read("0.txt"), read("1.txt"), mode="manual")
        sid = e.start("分别查看")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        self.assertNotIn("tool_started", e.types(sid))
        deadline = time.monotonic() + 12
        while True:
            self.assertLess(time.monotonic(), deadline)
            pending = e.rt.store.one("SELECT id FROM actions WHERE session_id=? AND state='awaiting'", (sid,))
            if pending:
                e.rt.decide(pending["id"], False)
            elif e.rt.wait_idle(sid, .1):
                break
        self.assertFalse(any(p["ok"] for p in e.results(sid)))
        self.assertNotIn("tool_started", e.types(sid))

    def test_pause_blocks_later_waves_and_resume_keeps_queue(self):
        from agent import cancellation
        e = self.make(*(read(f"{i}.txt") for i in range(6)), tools={"max_parallel": 2})
        first, started = threading.Barrier(2, timeout=4), threading.Event()
        original = tools.REGISTRY["read_file"].handler
        entered = []

        def waiting(ctx, **kwargs):
            entered.append(kwargs["path"])
            first.wait()
            started.set()
            until = time.monotonic() + 4
            while time.monotonic() < until:
                cancellation.checkpoint()
                time.sleep(.01)
            return original(ctx, **kwargs)

        with patch.object(tools.REGISTRY["read_file"], "handler", waiting):
            sid = e.start("按要求读取")
            self.assertTrue(started.wait(5))
            for message in ("待办甲", "待办乙"):
                self.assertTrue(e.rt.submit(sid, message)["queued"])
            e.rt.control(sid, "pause")
            self.assertTrue(e.rt.wait_idle(sid, 3))
        self.assertCountEqual(entered, ["0.txt", "1.txt"])
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.rt.mq.count(sid), 2)
        e.rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: not e.rt.mq.count(sid) and e.rt.wait_idle(sid, .1), 9))
        self.assertEqual([r["ok"] for r in e.results(sid)], [True]*6)
        self.assertEqual([m["payload"]["text"] for m in e.events(sid, ("user_message",))],
                         ["按要求读取", "待办甲", "待办乙"])

    def test_setting_revoked_before_later_wave(self):
        e = self.make(*(read(f"{i}.txt") for i in range(4)), tools={"max_parallel": 2})
        original = tools.REGISTRY["read_file"].handler
        entered = []
        ready, release = threading.Event(), threading.Event()

        def waiting(ctx, **kwargs):
            entered.append(kwargs["path"])
            if len(entered) == 2:
                ready.set()
            release.wait(5)
            return original(ctx, **kwargs)

        with patch.object(tools.REGISTRY["read_file"], "handler", waiting):
            sid = e.start("按要求读取")
            try:
                self.assertTrue(ready.wait(4))
                e.rt.set_tool_setting("read_file", "deny")
            finally:
                release.set()
            self.assertTrue(e.rt.wait_idle(sid, 9))
        self.assertCountEqual(entered, ["0.txt", "1.txt"])
        self.assertEqual([r["code"] for r in e.results(sid)], ["ok", "ok", "disabled", "disabled"])

    def test_pause_does_not_commit_an_out_of_order_result_ahead_of_missing_first(self):
        from agent import cancellation
        names = [f"{i}.txt" for i in range(3)]
        e = self.make(*map(read, names), tools={"max_parallel": 2})
        original = tools.REGISTRY["read_file"].handler
        second = threading.Event()

        def reader(ctx, path, **kwargs):
            if path == names[0]:
                until = time.monotonic() + 5
                while time.monotonic() < until:
                    cancellation.checkpoint()
                    time.sleep(.01)
            data = original(ctx, path, **kwargs)
            if path == names[1]:
                second.set()
            return data

        with patch.object(tools.REGISTRY["read_file"], "handler", reader):
            sid = e.start("按清单读取")
            self.assertTrue(second.wait(4))
            e.rt.control(sid, "pause")
            self.assertTrue(e.rt.wait_idle(sid, 5))
        self.assertEqual(e.status(sid), "paused")
        self.assertFalse(e.results(sid))
        e.rt.control(sid, "resume")
        self.assertTrue(e.rt.wait_idle(sid, 9))
        results = e.results(sid)
        self.assertEqual([json.loads(p["content"])["path"] for p in results], names)
        self.assertEqual(len({p["action_id"] for p in results}), len(names))

    def test_one_bad_result_cannot_drop_later_read(self):
        e = self.make(read("0.txt"), read("1.txt"), read("2.txt"))
        original = tools.REGISTRY["read_file"].handler

        def reader(ctx, path, **kwargs):
            if path == "1.txt":
                raise tools.ToolError("合成错误")
            return original(ctx, path, **kwargs)

        sid = self.run_calls(e, reader)
        self.assertEqual([p["ok"] for p in e.results(sid)], [True, False, True])
        self.assertIn("交接编号 2", e.results(sid)[-1]["content"])


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphBatch(Batch):
    lg = True
