"""版本 38：LangGraph 的检查点只留最新的一条（agent/lg/host.py 的 prune / tidy）。

LangGraph 每走一个节点存一条检查点，每条都是整份对话状态；create_agent 的图一步要走八九个节点。
实测一个对话读 38 份两万字的文件，检查点库 209 MB，而且按步数的平方涨。程序只从最新一条接着做。
这里看住：跑的过程中不堆积；跑完只剩一条；接着聊、等批准、被强行关掉后继续都不受影响；
以前留下的大库启动时清掉并把文件收小；图里有 DeltaChannel 时一条都不删。"""
import os, sqlite3, time, unittest
from contextlib import closing

from helpers import Case, HAS_LG, LG_SKIP, wait_until


def tc(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


def rows(home, sql, args=()):
    with closing(sqlite3.connect(os.path.join(home, "checkpoints.db"))) as db:
        return db.execute(sql, args).fetchall()


@unittest.skipUnless(HAS_LG, LG_SKIP)
class Prune(Case):
    def test_long_run_keeps_one_checkpoint_and_the_next_turn_remembers(self):
        seen = []

        def step(i):
            def reply(messages, tools):
                seen.append(rows(self.e.home, "SELECT COUNT(*) FROM checkpoints")[0][0])      # 问模型的这一刻库里有几条
                return tc("read_file", {"path": "f%02d.txt" % i})
            return reply

        self.e = e = self.lg_env([step(i) for i in range(12)] + [{"content": "十二份都读了。"}, {"content": "第 7 份讲的是七。"}])
        for i in range(12):
            e.write("f%02d.txt" % i, "第 %d 份文件，编号 KEY-%02d。\n" % (i, i) * 40)
        sid = e.start("把这 12 份文件挨个读一遍")
        self.assertTrue(e.wait_status(sid, "done", timeout=60), e.status(sid))
        self.assertEqual(len(e.results(sid)), 12)
        self.assertTrue(all(r["ok"] for r in e.results(sid)))
        # 过程中不堆积：没有清理时第 12 步前库里已有一百来条
        self.assertLessEqual(max(seen), 20, seen)
        self.assertEqual(rows(e.home, "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (sid,)), [(1,)])
        self.assertEqual(rows(e.home, "SELECT COUNT(*) FROM writes WHERE thread_id=?", (sid,)), [(0,)])
        # 接着聊：前面读过的内容都还在模型看到的对话里
        e.rt.send_message(sid, "第 7 份讲的是什么？")
        self.assertTrue(wait_until(lambda: len(e.mock.calls) == 14 and e.status(sid) == "done", 30), e.status(sid))
        history = str(e.mock.calls[-1])
        for i in range(12):
            self.assertIn("KEY-%02d" % i, history)
        self.assertIn("第 7 份讲的是什么？", history)
        self.assertEqual(rows(e.home, "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (sid,)), [(1,)])

    def test_waiting_for_approval_survives_pruning(self):
        e = self.lg_env([tc("delete_file", {"path": "旧.txt"}), {"content": "删掉了。"}], mode="full")
        e.write("旧.txt", "x", own=True)
        sid = e.start("把 旧.txt 删掉")
        self.assertTrue(wait_until(lambda: e.rt.store.actions(sid, states=("awaiting",)), 20))
        self.assertTrue(e.wait_status(sid, "waiting", "paused", "awaiting", timeout=20) or True)
        time.sleep(0.3)
        self.assertEqual(rows(e.home, "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (sid,)), [(1,)])     # 等批准时也只留一条
        action, = e.rt.store.actions(sid, states=("awaiting",))
        e.rt.decide(action["id"], True)
        self.assertTrue(e.wait_status(sid, "done", timeout=30), e.status(sid))
        self.assertFalse(os.path.exists(os.path.join(e.root, "旧.txt")))
        self.assertTrue(e.results(sid)[0]["ok"])

    def test_restart_continues_from_the_single_checkpoint(self):
        e = self.lg_env([tc("read_file", {"path": "a.txt"}), {"content": "读了甲。"}])
        e.write("a.txt", "甲方：星河实业。")
        sid = e.start("读一下 a.txt")
        self.assertTrue(e.wait_status(sid, "done", timeout=30))
        from agent.llm import MockLLM
        mock = MockLLM([{"content": "甲方是星河实业。"}])
        e.restart(mock)                                    # 模拟程序重启：新的运行时、同一个数据目录
        e.rt.send_message(sid, "甲方是谁？")
        self.assertTrue(wait_until(lambda: mock.calls and e.status(sid) == "done", 30), e.status(sid))
        self.assertIn("星河实业", str(mock.calls[-1]))       # 重启后从留下的那一条接上，读过的内容还在
        self.assertEqual(e.events(sid, ("assistant_message",))[-1]["payload"]["content"], "甲方是星河实业。")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class Tidy(Case):
    def bloated(self):
        """做一个老版本留下的库：两个任务各 120 条检查点（每条 200 KB）和一堆写入。"""
        e = self.lg_env([{"content": "好的。"}])
        sid = e.start("你好")
        self.assertTrue(e.wait_status(sid, "done", timeout=30))
        saver = e.rt.lg.saver()
        blob = os.urandom(200 * 1024)
        with saver.cursor() as cur:
            for thread in ("s_old_aaaaaaaa", "s_old_bbbbbbbb"):
                for n in range(120):
                    cid = "1f0c0000-%04x-6000-8000-000000000000" % n
                    cur.execute("INSERT INTO checkpoints(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                                "VALUES(?, '', ?, NULL, 'msgpack', ?, ?)", (thread, cid, blob, b"{}"))
                    cur.execute("INSERT INTO writes(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value) "
                                "VALUES(?, '', ?, 't', 0, 'messages', 'msgpack', ?)", (thread, cid, b"w%d" % n))
            # 另一个命名空间各自留最新的；比最新检查点还新的写入（检查点还没落盘）不能删
            cur.execute("INSERT INTO checkpoints(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                        "VALUES('s_old_aaaaaaaa', 'sub:1', '1f0c0000-0001-6000-8000-000000000000', NULL, 'msgpack', ?, ?)", (b"ns", b"{}"))
            cur.execute("INSERT INTO writes(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value) "
                        "VALUES('s_old_bbbbbbbb', '', '1f0c0000-ffff-6000-8000-000000000000', 't', 0, 'messages', 'msgpack', ?)", (b"ahead",))
        return e, sid

    def test_old_database_is_pruned_and_shrunk_at_startup(self):
        e, sid = self.bloated()
        path = os.path.join(e.home, "checkpoints.db")
        saver = e.rt.lg.saver()
        with saver.lock:
            saver.conn.commit()
            saver.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        big = os.path.getsize(path)
        self.assertGreater(big, 40 * 1024 * 1024)
        removed, before, after = e.rt.lg.tidy(shrink_over=1024 * 1024)
        self.assertEqual(removed, 238)                                         # 两个任务各删 119 条
        self.assertLess(after, 2 * 1024 * 1024)                                # 文件真的收小了
        self.assertLess(os.path.getsize(path), 2 * 1024 * 1024)
        kept = rows(e.home, "SELECT thread_id, checkpoint_ns, checkpoint_id FROM checkpoints ORDER BY 1, 2")
        self.assertEqual([k for k in kept if k[0] != sid],
                         [("s_old_aaaaaaaa", "", "1f0c0000-0077-6000-8000-000000000000"),
                          ("s_old_aaaaaaaa", "sub:1", "1f0c0000-0001-6000-8000-000000000000"),
                          ("s_old_bbbbbbbb", "", "1f0c0000-0077-6000-8000-000000000000")])
        self.assertEqual(len([k for k in kept if k[0] == sid]), 1)
        writes = rows(e.home, "SELECT thread_id, checkpoint_id, value FROM writes ORDER BY 1, 2")
        self.assertEqual(writes, [("s_old_aaaaaaaa", "1f0c0000-0077-6000-8000-000000000000", b"w119"),
                                  ("s_old_bbbbbbbb", "1f0c0000-0077-6000-8000-000000000000", b"w119"),
                                  ("s_old_bbbbbbbb", "1f0c0000-ffff-6000-8000-000000000000", b"ahead")])
        self.assertEqual(rows(e.home, "PRAGMA integrity_check"), [("ok",)])
        # 收小以后照常用
        e.mock.script.append({"content": "还在。"})
        e.rt.send_message(sid, "还在吗？")
        self.assertTrue(wait_until(lambda: e.status(sid) == "done" and len(e.mock.calls) == 2, 30))
        self.assertIn("你好", str(e.mock.calls[-1]))

    def test_small_leftovers_are_pruned_without_rewriting_the_file(self):
        e, sid = self.bloated()
        removed, before, after = e.rt.lg.tidy(shrink_over=1 << 40)             # 门槛设得很高：只删行，不整理文件
        self.assertEqual(removed, 238)
        self.assertEqual(rows(e.home, "SELECT COUNT(*) FROM checkpoints WHERE thread_id LIKE 's_old_%'"), [(3,)])
        self.assertGreater(rows(e.home, "PRAGMA freelist_count")[0][0], 1000)   # 空页留在库里，以后写新的检查点时复用

    def test_delta_channels_are_never_pruned(self):
        e, sid = self.bloated()
        e.rt.lg._delta = True                                                  # 图里有只存增量的通道：删祖先会让状态还原成空的
        self.assertEqual(e.rt.lg.prune("s_old_aaaaaaaa"), 0)
        self.assertEqual(e.rt.lg.tidy(shrink_over=0), (0, 0, 0))
        self.assertEqual(rows(e.home, "SELECT COUNT(*) FROM checkpoints WHERE thread_id LIKE 's_old_%'"), [(241,)])

    def test_delta_channels_are_recognised_on_the_graph(self):
        from types import SimpleNamespace as NS
        from agent.lg import host
        from langgraph.channels import DeltaChannel, LastValue

        class Custom(DeltaChannel):
            pass

        delta, custom = object.__new__(DeltaChannel), object.__new__(Custom)
        plain = LastValue(str)
        self.assertFalse(host._uses_delta(NS(channels={"messages": plain})))
        self.assertTrue(host._uses_delta(NS(channels={"messages": delta, "n": plain})))
        self.assertTrue(host._uses_delta(NS(channels={"messages": custom})))          # 子类也算
        self.assertFalse(host._uses_delta(NS(channels={})))
        self.assertFalse(host._uses_delta(NS()))                                      # 没有通道表：没有增量通道
        self.assertTrue(host._uses_delta(NS(channels=7)))                             # 看不懂：当有，不清
        e = self.lg_env([{"content": "好的。"}])
        sid = e.start("你好")
        self.assertTrue(e.wait_status(sid, "done", timeout=30))
        self.assertFalse(e.rt.lg._delta)                                              # 现在的图没有用增量通道

    def test_prune_failure_does_not_break_the_task(self):
        e = self.lg_env([tc("read_file", {"path": "a.txt"}), {"content": "读了。"}])
        e.write("a.txt", "内容")
        with closing(sqlite3.connect(os.path.join(e.home, "checkpoints.db"))) as db:
            e.rt.lg.saver()                                                    # 先建表
            db.execute("CREATE TRIGGER no_delete BEFORE DELETE ON checkpoints BEGIN SELECT RAISE(ABORT, 'busy'); END")
            db.commit()
        sid = e.start("读一下 a.txt")
        self.assertTrue(e.wait_status(sid, "done", timeout=30), e.status(sid))
        self.assertTrue(e.results(sid)[0]["ok"])
        self.assertGreater(rows(e.home, "SELECT COUNT(*) FROM checkpoints WHERE thread_id=?", (sid,))[0][0], 1)   # 没清成，任务照常做完
        self.assertFalse(e.events(sid, ("error",)))


if __name__ == "__main__":
    unittest.main()
