"""不同模型之间换台。只连接本机假服务，模拟公司内外边界及运行中修改配置。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent import capability, egress
from fake_openai import FakeOpenAI
from helpers import Env, HAS_LG, LG_SKIP
from test_capability import IMG, RealEnv


MARKER = "SYNTHETIC_USER_DATA_ONLY_738313"


def read_call():
    return 200, {"role": "assistant", "content": "", "_finish": "tool_calls", "tool_calls": [
        {"id": "read", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"tmp.txt"}'}}]}


def answer():
    return 200, {"role": "assistant", "content": "已处理。"}


class LocalPool(unittest.TestCase):
    kernel = "builtin"

    def server(self, name, **kwargs):
        srv = FakeOpenAI(name, model="model-" + name, **kwargs)
        self.addCleanup(srv.close)
        return srv

    def pool(self, *servers, retries=0):
        # RealEnv 会同步探测一次。避免第二轮后台探测和故障注入互相干扰。
        with patch.object(capability.Capabilities, "start"):
            env = RealEnv([s.endpoint() for s in servers], kernel=self.kernel,
                          model={"retries": retries, "timeout": 5, "local_ocr": False})
        self.addCleanup(env.close)
        self.assertEqual(env.rt.kernel_name, self.kernel)
        Path(env.root, "tmp.txt").write_text(MARKER, encoding="utf-8")
        return env, env.session()

    def outside(self, server):
        # 仍然使用 127.0.0.1。只替换内外网分类，是否允许发包交给实际策略判断。
        inside = egress.endpoint_inside
        classifier = patch.object(egress, "endpoint_inside",
                                  lambda ep, cfg=None: ep["base_url"] != server.base_url and inside(ep, cfg))
        classifier.start()
        self.addCleanup(classifier.stop)

    def check_shared_server_limit(self):
        a, b, c = (self.server(n) for n in ("busy", "outside", "standby"))
        env, sid = self.pool(a, b, c, retries=1)
        self.outside(b)
        seen = []
        initial = len(b.requests)

        def refuse(body):
            seen.append("busy")
            return 429, "PRIVATE_BODY_MUST_NOT_BE_LOGGED"

        def backup(body):
            seen.append("ok")
            return 200, {"role": "assistant", "content": "由备用模型答复"}

        a.retry_after = 60
        a.answer, c.answer = refuse, backup
        for task in (sid, env.session()):
            env.say(task, "模型应答测试")
            self.assertEqual(env.rt.store.session(task)["status"], "done")
            self.assertIn("由备用模型答复", str(env.rt.store.events(task, types=("assistant_message",))))
            self.assertNotIn("PRIVATE_BODY_MUST_NOT_BE_LOGGED", str(env.rt.store.events(task)))
        self.assertEqual(len(b.requests), initial)
        self.assertEqual(seen, ["busy", "ok", "ok"])

    def check_revoked(self):
        c = self.server("C")
        env, sid = self.pool(c)
        self.outside(c)
        env.cfg.update({"privacy": {"keep_inside": False}})
        queued = []

        def respond(body):
            if len(c.chats()) == 1:
                queued.append(env.rt.submit(sid, "下一条测试工作")["queued"])
                env.cfg.update({"privacy": {"keep_inside": True}})
                return read_call()
            return answer()

        c.answer = respond
        events = env.say(sid, "请读 tmp.txt")
        self.assertEqual(queued, [True])
        self.assertTrue(any(e["type"] == "tool_result" and MARKER in str(e["payload"]) for e in events))
        self.assertNotIn(MARKER, str(c.chats()))
        self.assertEqual(len(c.chats()), 1)
        self.assertEqual(env.rt.store.session(sid)["status"], "paused")
        self.assertEqual(env.rt.mq.count(sid), 1)


class EligiblePool(LocalPool):
    def test_local_demo_is_not_an_external_endpoint(self):
        env = Env([], endpoints=[])
        self.addCleanup(env.close)
        caps = env.rt.caps
        self.assertTrue(caps.summary()["tools"])
        self.assertFalse(caps.models()[0].get("outside"))
        self.assertEqual(caps.candidates(need_tools=True)[0], [0])
        self.assertFalse(egress.current_endpoint(caps.front(), env.cfg))

    def test_blocked_model_cannot_supply_vision_or_budget(self):
        c = self.server("C", vision=True, max_len=131072)
        a = self.server("A", vision=False, max_len=32768)
        env, _ = self.pool(c, a)
        self.outside(c)
        caps = env.rt.caps
        self.assertEqual(caps.candidates(need_vision=True)[0], [])
        self.assertFalse(caps.sees())
        self.assertFalse(caps.feature("image_input")["ok"])
        self.assertEqual(caps.window(), 32768)
        self.assertEqual(caps.summary()["context"], 32768)
        self.assertFalse(caps.summary()["vision"])
        self.assertTrue(caps.models()[0]["outside"])  # 设置页仍然要说明这台为何不可用。

    def test_prefer_another_fitting_model_on_failure(self):
        a = self.server("A", max_len=65536)
        b = self.server("B", vision=True, max_len=8192)
        c = self.server("C", max_len=65536)
        env, _ = self.pool(a, b, c)
        order, _ = env.rt.caps.candidates(size=16000)
        self.assertEqual(order[:2], [0, 2])


class BuiltinFailover(LocalPool):
    def test_skip_throttled_endpoint_across_sessions(self):
        self.check_shared_server_limit()

    def test_revoked_after_tool_request(self):
        self.check_revoked()

    def test_tool_mode_follows_endpoint(self):
        a, b = self.server("A"), self.server("B")
        env, sid = self.pool(a, b)
        a.answer = lambda body: (400, "tools unsupported") if body.get("tools") else (500, "boom")
        env.say(sid, "测试工具")
        self.assertTrue(a.chats()[0]["tools"])
        self.assertTrue(b.chats()[0].get("tools"))
        self.assertNotIn("response_format", b.chats()[0])

    def test_deleted_fallback_never_receives_paste(self):
        a, b = self.server("A"), self.server("B")
        env, sid = self.pool(a, b)

        def fail(body):
            env.cfg.update({"endpoints": [a.endpoint()]})
            return 500, "boom"

        a.answer = fail
        env.say(sid, "粘贴记录 " + MARKER)
        self.assertIn(MARKER, str(a.chats()))
        self.assertFalse(b.chats())
        self.assertEqual(env.rt.store.session(sid)["status"], "paused")


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphFailover(LocalPool):
    kernel = "langgraph"

    def test_skip_throttled_endpoint_across_sessions(self):
        self.check_shared_server_limit()

    def test_revoked_after_tool_request(self):
        self.check_revoked()

    def test_replaced_endpoint_at_same_position(self):
        c, a = self.server("C"), self.server("A")
        env, sid = self.pool(c)

        def replace(body):
            if len(c.chats()) == 1:
                env.cfg.update({"endpoints": [a.endpoint()]})
                return read_call()
            return answer()

        c.answer = replace
        env.say(sid, "请读 tmp.txt")
        self.assertEqual(len(c.chats()), 1)
        self.assertIn(MARKER, str(a.chats()))
        self.assertEqual(env.rt.store.session(sid)["status"], "done")

    def test_revoke_before_middleware_retry(self):
        c = self.server("C")
        env, sid = self.pool(c, retries=1)
        self.outside(c)
        env.cfg.update({"privacy": {"keep_inside": False}})

        def fail(body):
            env.cfg.update({"privacy": {"keep_inside": True}})
            return 500, "boom"

        c.answer = fail
        env.say(sid, "粘贴记录 " + MARKER)
        self.assertEqual(len(c.chats()), 1)
        self.assertEqual(env.rt.store.session(sid)["status"], "paused")

    def test_history_image_omitted_for_text_fallback(self):
        a = self.server("A", max_len=65536)
        b = self.server("B", vision=True, max_len=8192)
        env, sid = self.pool(a, b)
        b.answer = lambda body: read_call() if len(b.chats()) == 1 else (500, "boom")
        env.say(sid, "请看图并读 tmp.txt", [IMG])
        self.assertTrue(capability.has_images(b.chats()[0]["messages"]))
        self.assertIn(MARKER, str(a.chats()))
        self.assertFalse(any(capability.has_images(r["messages"]) for r in a.chats()))
        self.assertEqual(env.rt.store.session(sid)["status"], "done")

    def test_overflow_belongs_to_fallback(self):
        a = self.server("A", max_len=65536)
        b = self.server("B", vision=True, max_len=8192, limit_tokens=4096, limit_chars=15)
        env, sid = self.pool(a, b)
        a.fail_chat = 100
        env.say(sid, "请简短地给出一个关于城市风景的建议。" * 3)
        self.assertGreater(b.overflows, 0)
        self.assertEqual(env.rt.caps.context_of(a.endpoint()), 65536)
        self.assertEqual(env.rt.caps.context_of(b.endpoint()), 4096)
        self.assertEqual(len(a.chats()), 1)
        limits = [body.get("max_completion_tokens", body.get("max_tokens")) for body in b.chats()]
        self.assertLess(limits[-1], limits[0])

    def test_unreported_image_limit_learned_from_actual_batch(self):
        a = self.server("A", max_len=65536)
        b = self.server("B", vision=True, max_len=16384)
        env, sid = self.pool(a, b)
        pictures = [capability.data_url(capability.png(20, 20, lambda x, y: (k, 10, 80))) for k in range(10)]
        counts, seen = [], set()

        def reject_batch(body):
            count = capability.count_images(body["messages"])
            counts.append(count)
            if count > 1:
                return 400, "Too many images"
            seen.update(p for p in pictures if p in str(body["messages"]))
            return answer()

        b.answer = reject_batch
        env.say(sid, "读图", pictures)
        self.assertEqual(counts[:4], [10, 5, 2, 1])
        self.assertEqual(seen, set(pictures))
        self.assertEqual(env.rt.caps.image_limit(b.endpoint()), 1)
        self.assertEqual(env.rt.caps.image_limit(a.endpoint()), capability.IMAGE_LIMIT)
        self.assertFalse(a.chats())
        self.assertEqual(env.rt.store.session(sid)["status"], "done")

    def test_summary_limit_and_incomplete_response_on_wire(self):
        """两个真实 HTTP 客户端。故意让摘要截断一次，主对话仍应正常运行。"""
        from agent import context
        from agent.lg.kernel import TaskKernel
        srv = self.server("summary")
        env, sid = self.pool(srv)
        fixed = TaskKernel(env.rt.lg, sid).fixed_tokens()
        env.cfg.update({"model": {"context_window": fixed + 9000 + 1024 + 4096,
                                  "context_auto": False, "max_output": 4096}})
        summaries, normal = [], []

        def respond(body):
            if context.COMPRESS_PROMPT in str(body["messages"][0]["content"]):
                summaries.append(body)
                if len(summaries) == 1:
                    return 200, {"role": "assistant", "content": "BROKEN_SNIPPET", "_finish": "length"}
                return 200, {"role": "assistant", "content": "CLEAN_SUMMARY", "_finish": "stop"}
            normal.append(body)
            return 200, {"role": "assistant", "content": "本次答复" * 540}

        srv.answer = respond
        for i in range(12):
            env.say(sid, "合成问题 %s，" % i + "逐行核对以下记录。" * 155)
            if len(summaries) >= 3:
                break
        saved = env.rt.store.events(sid, types=("summary",))
        self.assertGreaterEqual(len(saved), 2)
        self.assertEqual(len(saved) + 1, len(summaries))
        self.assertNotIn("BROKEN_SNIPPET", str(saved) + str(normal))
        self.assertTrue(all("CLEAN_SUMMARY" in event["payload"]["text"] for event in saved))
        self.assertEqual(saved[0]["payload"]["attempts"], 2)
        self.assertEqual(saved[0]["payload"]["reason"], "length")
        self.assertEqual(saved[0]["payload"]["method"], "model")
        self.assertLess(len(str(summaries[1]["messages"])), len(str(summaries[0]["messages"])))
        self.assertTrue(all(not v.get("stream") and not v.get("tools") for v in summaries))
        limit = lambda v: v.get("max_completion_tokens") or v.get("max_tokens")
        self.assertEqual(limit(summaries[0]), context.SUMMARY_OUTPUT)
        self.assertGreater(limit(summaries[1]), limit(summaries[0]))
        self.assertLessEqual(limit(summaries[1]), 4096)
        self.assertEqual(limit(summaries[2]), limit(summaries[0]))
        self.assertEqual({limit(v) for v in normal}, {4096})
        self.assertEqual(env.rt.store.session(sid)["status"], "done")

    def test_manual_adapter_preserves_summary_finish_and_tool_metadata(self):
        from agent.lg.models import ChatAdapter
        from langchain_core.messages import AIMessage

        class Model:
            def invoke(self, messages, **kwargs):
                self.options = kwargs
                return AIMessage(content="incomplete", response_metadata={"finish_reason": "length"},
                                 tool_calls=[{"name": "read_file", "args": {}, "id": "a"}])

        model = Model()
        res = ChatAdapter(model).chat([{"role": "user", "content": "整理对话"}], max_tokens=800)
        self.assertEqual(res.finish, "length")
        self.assertTrue(res.tool_calls)
        self.assertEqual(model.options.get("max_tokens"), 800)

    def test_summary_uses_a_live_approved_route_and_obeys_its_own_output_limit(self):
        from agent import context
        from agent.lg.kernel import TaskKernel
        a, b, c = (self.server(n) for n in ("down", "outside", "live"))
        env, sid = self.pool(a, b, c)
        self.outside(b)
        fixed = TaskKernel(env.rt.lg, sid).fixed_tokens()
        env.cfg.update({"model": {"context_window": fixed + 7500 + 1024 + 4096, "context_auto": False,
                                  "max_output": 4096}, "endpoints": [a.endpoint(), b.endpoint(), c.endpoint(max_output=768)]})
        env.rt.caps.mark_alive(a.endpoint(), False)
        initial = [len(s.requests) for s in (a, b)]
        sent = []

        def respond(body):
            if context.COMPRESS_PROMPT in str(body["messages"][0]["content"]):
                sent.append(body)
                return 200, {"role": "assistant", "content": "来自当前可用模型"}
            return 200, {"role": "assistant", "content": "保留进度" * 500}

        c.answer = respond
        for i in range(12):
            env.say(sid, "合成问题 %s，" % i + "逐行核对以下记录。" * 158)
            if env.rt.store.events(sid, types=("summary",)):
                break
        self.assertTrue(env.rt.store.events(sid, types=("summary",)))
        self.assertEqual(initial, [len(s.requests) for s in (a, b)])
        self.assertTrue(sent)
        self.assertTrue(all(0 < (b.get("max_completion_tokens") or b.get("max_tokens")) <= 768 for b in sent))
        self.assertIn("来自当前可用模型", env.rt.store.events(sid, types=("summary",))[-1]["payload"]["text"])

    def test_stale_summary_client_rejects_rotated_credentials(self):
        from agent.lg import models
        from openai import APIConnectionError
        c = self.server("C")
        env, _ = self.pool(c)
        model = models.chat_openai(env.cfg, c.endpoint(), streaming=False)
        env.cfg.update({"endpoints": [c.endpoint(api_key="rotated-test-value")]})
        before = len(c.requests)
        with self.assertRaises((APIConnectionError, models.NoModel)):
            model.invoke(MARKER)
        self.assertEqual(len(c.requests), before)

    def test_summary_recovers_on_another_internal_endpoint_after_503(self):
        self.check_summary_recovery()

    def test_summary_skips_long_retry_after_on_primary_when_a_standby_can_fit(self):
        self.check_summary_recovery(retry_after=60)

    def check_summary_recovery(self, retry_after=None):
        from agent import context
        from agent.lg.kernel import TaskKernel
        a, b, c = [self.server(n) for n in ("busy", "private", "standby")]
        env, sid = self.pool(a, b, c, retries=1)
        a.retry_after = retry_after
        self.outside(b)
        env.cfg.update({"model": {"context_window": TaskKernel(env.rt.lg, sid).fixed_tokens() + 14000,
                                  "context_auto": False, "retries": 1, "max_output": 4096},
                        "endpoints": [a.endpoint(), b.endpoint(), c.endpoint(max_output=512)]})
        initial = len(b.requests)
        calls = []

        def server(name, body):
            if context.COMPRESS_PROMPT not in str(body["messages"][0]["content"]):
                return 200, {"role": "assistant", "content": "保留进度" * 525}
            calls.append((name, body.get("max_completion_tokens") or body.get("max_tokens")))
            if name == "a":
                return 503, "SERVER_PRIVATE_MESSAGE"
            return 200, {"role": "assistant", "content": "返回完整的交接"}

        a.answer, c.answer = lambda body: server("a", body), lambda body: server("c", body)
        for i in range(12):
            env.say(sid, "合成问题 %s，" % i + "逐行核对以下记录。" * 160)
            if summaries := env.rt.store.events(sid, types=("summary",)):
                break
        self.assertTrue(summaries)
        self.assertEqual(initial, len(b.requests))
        self.assertEqual(calls, [("a", 1500), ("c", 512)])
        p = summaries[0]["payload"]
        self.assertEqual((p["attempts"], p["endpoints_used"], p["method"], p["output_limit"]), (2, 2, "model", 512))
        self.assertIn("返回完整的交接", p["text"])
        self.assertNotIn("SERVER_PRIVATE_MESSAGE", str(p))

    def test_visual_model_without_native_tools_uses_only_its_own_json_channel(self):
        a = self.server("A", max_len=65536)
        b = self.server("B", vision=True, tools=False, max_len=8192)
        c = self.server("C", vision=True)
        env, sid = self.pool(a, b, c)
        self.outside(c)

        def json_only(body):
            if body.get("tools") or body.get("response_format") != {"type": "json_object"}:
                return 400, "native tools unsupported"
            result = {"tool": "read_file", "args": {"path": "tmp.txt"}}
            return 200, {"role": "assistant", "content": json.dumps(result)}

        b.answer = json_only
        events = env.say(sid, "先看图，再读 tmp.txt", [IMG])
        self.assertTrue(capability.has_images(b.chats()[0]["messages"]))
        self.assertEqual(b.chats()[0].get("response_format"), {"type": "json_object"})
        self.assertFalse(b.chats()[0].get("tools"))
        self.assertTrue(any(e["type"] == "tool_result" and MARKER in str(e["payload"]) for e in events))
        self.assertIn(MARKER, str(a.chats()))
        self.assertTrue(a.chats()[-1].get("tools"))
        self.assertFalse(capability.has_images(a.chats()[-1]["messages"]))
        self.assertFalse(c.chats())
        self.assertEqual(env.rt.store.session(sid)["status"], "done")

    def test_prose_with_json_example_is_not_a_tool_call(self):
        b = self.server("B", vision=True, tools=False)
        env, sid = self.pool(b)
        sample = '这是示例 {"tool":"read_file","args":{"path":"tmp.txt"}} 请勿执行。'
        b.answer = lambda body: (200, {"role": "assistant", "content": sample}) if len(b.chats()) == 1 else answer()
        events = env.say(sid, "只说明语法", [IMG])
        self.assertEqual(b.chats()[0].get("response_format"), {"type": "json_object"})
        self.assertFalse(any(e["type"] == "tool_started" for e in events))
        self.assertNotIn(MARKER, str(b.chats()))

    def test_scoped_kernel_cannot_gain_tools_by_switching_model(self):
        """只构造子任务内核的请求，不派发任务，也不执行任何模型返回的工具。"""
        from langchain.agents.middleware import ModelRequest
        from langchain_core.messages import HumanMessage, SystemMessage
        from agent.lg import models
        from agent.lg.kernel import TaskKernel

        a = self.server("A", vision=True)
        b = self.server("B", vision=True, tools=False)
        c = self.server("C", vision=True)
        env, sid = self.pool(a, b, c)
        self.outside(c)
        env.rt.store.set_session(sid, meta={"auto_files": ["tmp.txt"]})
        kernel = TaskKernel(SimpleNamespace(rt=env.rt), sid, sub=True)
        model, _, _ = models.build(env.rt, kernel)
        self.assertEqual(set(kernel.tools), {"read_file"})
        a.fail_chat = 1
        # A 失效后再次选台。B 只能看见本次子任务获准的读取工具。
        content = json.dumps({"tool": "write_file", "args": {"path": "tmp.txt", "content": "不应执行"}})
        b.answer = lambda body: (200, {"role": "assistant", "content": content})

        def invoke(req):
            return req.model.bind_tools(req.tools).invoke([req.system_message, *req.messages])

        req = ModelRequest(model=model, tools=kernel.toolset.specs(), system_message=SystemMessage("只允许读给定文件。"),
                           messages=[HumanMessage(content=MARKER)])
        from agent.lg.kernel import ModelUnavailable
        with self.assertRaises(ModelUnavailable):
            kernel.call_model_fit(invoke, kernel.choose_model(req))
        reply = kernel.call_model_fit(invoke, kernel.choose_model(req))
        self.assertFalse(reply.tool_calls)
        self.assertIn("read_file", str(b.chats()[-1]["messages"]))
        self.assertNotIn("write_file", str(b.chats()[-1]["messages"]))
        self.assertFalse(c.chats())
