"""版本 37：程序在"工具结果已落下、这一步的检查点还没写完"时被强行关掉，重启后点继续要能接着做，
不能报"停在了一条 tool 消息之后"让人再点一次（agent/lg/host.py 的 Runner.step）。

这里只测这一个岔路口：图里看不到下一步、最后一条是工具结果时，先让图自己接着走一次；还在原地才停下来报错。
整条路（真的关掉程序再继续）由 tests/test_resume_ui.py 在浏览器里走。"""
import unittest
from types import SimpleNamespace as NS

from helpers import HAS_LG, LG_SKIP


@unittest.skipUnless(HAS_LG, LG_SKIP)
class Nudge(unittest.TestCase):
    def runner(self, messages, checkpoint="1f0c-a"):
        from agent.lg import host
        emitted, invoked = [], []
        r = object.__new__(host.Runner)
        r.sid = "s_e7c41b90aa52"
        r.rt = NS(closing=False, emit=lambda sid, kind, payload: emitted.append((kind, payload)))
        r.lv = NS(cancel=False, pause=False)
        r.store = NS(events=lambda *a, **k: [])
        r.kernel = NS(fed=0, legacy_fed=0, unfed=lambda: [], reconcile=lambda msgs: [])
        r.config = {"configurable": {"thread_id": r.sid}}
        state = {"checkpoint": checkpoint}
        r.graph = NS(get_state=lambda cfg: NS(values={"messages": list(messages), "ledger_user_seq": 3}, next=(), tasks=(),
                                              interrupts=(), config={"configurable": {"checkpoint_id": state["checkpoint"]}}))
        r._last, r._same, r._nudged = None, 0, None
        r.invoke = lambda inp: invoked.append(inp)          # 真的 invoke 回 None，表示"回到 step 开头再看"
        return r, emitted, invoked, state

    def conversation(self):
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
        call = {"name": "list_dir", "args": {"path": "."}, "id": "call_7"}
        return [HumanMessage(content="核对这批材料"), AIMessage(content="", tool_calls=[call]),
                ToolMessage(content='{"path":".","count":0,"items":[]}', tool_call_id="call_7", name="list_dir")]

    def test_trailing_tool_result_is_continued_once_before_giving_up(self):
        r, emitted, invoked, state = self.runner(self.conversation())
        self.assertIsNone(r.step())
        self.assertEqual((invoked, emitted), ([None], []))            # 让图接着走，不报错
        # 还在同一个检查点、同样的状态：不再推第二次，停下来让人看到
        self.assertEqual(r.step(), ("paused", "内核状态异常"))
        self.assertEqual(invoked, [None])
        self.assertEqual([k for k, _ in emitted], ["error"])
        self.assertIn("没有继续问模型", emitted[0][1]["text"])

    def test_a_later_interruption_at_a_new_checkpoint_gets_its_own_try(self):
        r, emitted, invoked, state = self.runner(self.conversation())
        self.assertIsNone(r.step())
        state["checkpoint"] = "1f0c-b"                                # 做了几步以后又在同样的空当被关掉
        self.assertIsNone(r.step())
        self.assertEqual((invoked, emitted), ([None, None], []))

    def test_finished_answer_is_still_done(self):
        from langchain_core.messages import AIMessage
        r, emitted, invoked, state = self.runner(self.conversation() + [AIMessage(content="已核对，没有文件。")])
        self.assertEqual(r.step(), ("done", None))
        self.assertEqual((invoked, emitted), ([], []))


if __name__ == "__main__":
    unittest.main()
