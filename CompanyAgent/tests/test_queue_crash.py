"""在实际进程退出边界验证排队持久性。子进程只使用临时账本和脚本模型。"""
from __future__ import annotations
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from helpers import Env, HAS_LG, LG_SKIP, wait_until


def interrupted_worker(home, kernel, boundary):
    armed = threading.Event()

    def first(messages, tools):
        if not armed.wait(15):
            raise RuntimeError('没有就绪的退出位置')
        if boundary == 'assistant_tool':
            return {'content': '', 'tool_calls': [('write_file', {'path': 'result.txt', 'content': '写好'})]}
        if boundary == 'steer':
            return {'content': '', 'tool_calls': [('list_dir', {'path': '.'})]}
        return {'content': '第一轮完成'}

    e = Env(home=os.path.join(home, 'data'), root=os.path.join(home, 'ws'), kernel=kernel, script=[first],
            chat={'busy_input': 'steer' if boundary == 'steer' else 'queue'})
    sid = e.start('A')
    Path(home, 'sid').write_text(sid)
    assert wait_until(lambda: bool(e.mock.calls), 10)
    second = e.rt.submit(sid, 'B')
    assert second['queued']
    if boundary != 'steer':
        assert e.rt.submit(sid, 'C')['queued']
    if boundary in ('ledger', 'now'):
        add_event = e.rt.store.add_event

        def stop_before_event(sid, kind, payload, revision=None):
            if kind == 'user_message' and payload['text'] == 'B':
                os._exit(73)
            return add_event(sid, kind, payload, revision)

        e.rt.store.add_event = stop_before_event
        if boundary == 'now':
            e.rt.mq.send_now(sid, second['id'])
    elif boundary == 'steer':
        set_action = e.rt.store.set_action

        def stop_before_result(aid, state, result=None):
            if state == 'done':
                os._exit(73)
            return set_action(aid, state, result)

        e.rt.store.set_action = stop_before_result
    elif boundary in ('assistant', 'assistant_tool'):
        emit = e.rt.emit

        def stop_after_reply(sid, kind, payload, *args, **kwargs):
            event = emit(sid, kind, payload, *args, **kwargs)
            if kind == 'assistant_message':
                os._exit(73)
            return event

        e.rt.emit = stop_after_reply
    elif boundary == 'start':
        start = e.rt._start

        def stop_before_start(sid):
            if e.events(sid, ('user_message',))[-1]['payload']['text'] == 'B':
                os._exit(73)
            return start(sid)

        e.rt._start = stop_before_start
    else:
        from agent.lg.host import Runner
        invoke = Runner.invoke

        def stop_before_graph_write(runner, inp):
            if isinstance(inp, dict) and any(m.content == 'B' for m in inp.get('messages', [])):
                os._exit(73)
            return invoke(runner, inp)

        Runner.invoke = stop_before_graph_write
    armed.set()
    threading.Event().wait(15)
    raise RuntimeError('没有经过预期的进程退出位置')


class QueueCrash(unittest.TestCase):
    def check_boundary(self, kernel, boundary, *, lose_checkpoints=False):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, COMPANYAGENT_SITE='', TMPDIR=home)
            result = subprocess.run([sys.executable, __file__, 'crash', home, kernel, boundary],
                                    env=env, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 73, result.stderr.decode(errors='replace'))
            sid = Path(home, 'sid').read_text()
            if lose_checkpoints:
                # 临时目录中的进程已退出。只保留会话账本，模拟图数据库未随备份恢复。
                for file in Path(home, 'data').glob('checkpoints.db*'):
                    file.unlink()

            def answer(messages, tools):
                text = [m['content'] for m in messages if m['role'] == 'user'][-1]
                return {'content': '处理 ' + text}

            e = Env(home=os.path.join(home, 'data'), root=os.path.join(home, 'ws'), kernel=kernel, script=[answer] * 3)
            try:
                e.rt.recover()
                self.assertEqual(e.mock.calls, [])
                before = [x['payload']['text'] for x in e.events(sid, ('user_message',))]
                queued = [i['text'] for i in e.rt.mq.items(sid)]
                expected = ['A', 'B'] if boundary == 'steer' else ['A', 'B', 'C']
                self.assertEqual(before + queued, expected)
                if 'B' in before:
                    self.assertEqual(e.status(sid), 'paused')
                e.rt.control(sid, 'resume')

                def replies():
                    return [x['payload']['content'] for x in e.events(sid, ('assistant_message',))
                            if not x['payload'].get('tool_calls')]

                self.assertTrue(wait_until(lambda: e.status(sid) == 'done' and not e.rt.mq.count(sid)
                                           and len(replies()) >= len(expected), 8), (replies(), e.status(sid)))
                first = '处理 A' if boundary in ('now', 'steer', 'assistant_tool') else '第一轮完成'
                self.assertEqual(replies(), [first] + ['处理 ' + t for t in expected[1:]])
                self.assertEqual([x['payload']['text'] for x in e.events(sid, ('user_message',))], expected)
                if boundary == 'assistant_tool':
                    self.assertTrue(Path(e.root, 'result.txt').is_file(),
                                    (e.results(sid), e.rt.store.actions(sid), e.mock.calls[0][-1]))
                    self.assertEqual(e.read('result.txt'), '写好')
                    self.assertEqual(e.mock.calls[0][-1]['role'], 'tool')
                    planned = [ev for ev in e.events(sid, ('assistant_message',)) if ev['payload']['tool_calls']]
                    self.assertEqual(len(planned), 1)
                    self.assertEqual(len(e.events(sid, ('artifact',))), 1)
                if boundary == 'steer':
                    self.assertEqual(len(e.rt.store.actions(sid)), 1)
                    self.assertEqual(e.rt.store.actions(sid)[0]['state'], 'unknown')
            finally:
                e.close()

    def test_steer_before_action_commit(self):
        self.check_boundary('builtin', 'steer')

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_steer_before_action_commit(self):
        self.check_boundary('langgraph', 'steer')

    def test_send_now_before_commit(self):
        self.check_boundary('builtin', 'now')

    def test_builtin_dequeue(self):
        self.check_boundary('builtin', 'ledger')

    def test_builtin_before_worker(self):
        self.check_boundary('builtin', 'start')

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_dequeue(self):
        self.check_boundary('langgraph', 'ledger')

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_before_worker(self):
        self.check_boundary('langgraph', 'start')

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_crash_after_tool_plan(self):
        self.check_boundary('langgraph', 'assistant_tool')

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_crash_before_graph_keeps_tool_plan_from_ledger(self):
        self.check_boundary('langgraph', 'assistant_tool', lose_checkpoints=True)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_crash_before_graph_keeps_final_reply_from_ledger(self):
        self.check_boundary('langgraph', 'assistant', lose_checkpoints=True)

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_crash_after_reply(self):
        self.check_boundary('langgraph', 'assistant')

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_before_checkpoint_input(self):
        self.check_boundary('langgraph', 'graph')


if __name__ == '__main__':
    if len(sys.argv) == 5 and sys.argv[1] == 'crash':
        interrupted_worker(*sys.argv[2:])
    else:
        unittest.main()
