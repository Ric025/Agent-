"""大窗口、多模态和不同 OpenAI 兼容网关的差异。只向本机回环发送合成内容。"""
import json
import asyncio
import unittest
from unittest.mock import patch

from agent import capability, llm, modelprotocol
from fake_openai import FakeOpenAI
from helpers import HAS_LG, LG_SKIP
from test_capability import IMG, RealEnv


class Detection(unittest.TestCase):
    def test_internal_tool_and_pointing_probes_allow_a_busy_model_to_reply(self):
        from unittest.mock import Mock
        for internal, configured, expected in ((True, 180, 30), (True, 8, 8), (False, 180, 10)):
            cfg = Mock()
            cfg.get.return_value = configured
            with self.subTest(internal=internal, configured=configured), patch.object(
                    capability, "_chat", return_value=(200, {"tool_calls": [{}], "content": "192,64"})) as chat:
                ep = {"internal": internal}
                self.assertTrue(capability.probe_tools(ep, cfg))
                self.assertEqual(capability.probe_pointing(ep, cfg), "pixel")
                self.assertEqual([call.kwargs.get("timeout") for call in chat.call_args_list], [expected] * 2)

    def test_slow_optional_pointing_probe_preserves_confirmed_capabilities(self):
        with patch.object(capability, "ping", return_value={"data": [{"id": "m", "max_model_len": 32768}]}), \
                patch.object(capability, "probe_tools", return_value=True), \
                patch.object(capability, "probe_vision", return_value=True), \
                patch.object(capability, "probe_pointing", side_effect=capability._Unreachable("timed out")):
            result = capability.probe_endpoint({"model": "m", "internal": True}, None)
        self.assertTrue(result["alive"])
        self.assertTrue(result["vision"])
        self.assertTrue(result["tools"])
        self.assertNotIn("pointing", result)

    def test_gateway_errors_are_not_evidence_of_no_vision_or_tools(self):
        for code, text in ((401, "Unauthorized"), (403, "Forbidden"), (429, "too many requests"),
                           (422, "unsupported temperature"), (400, "image too large"), (408, "timeout")):
            with self.subTest(code=code), patch.object(capability, "_chat", return_value=(code, text)):
                self.assertIsNone(capability.probe_vision({}, None))
                self.assertIsNone(capability.probe_pointing({}, None))
                self.assertIsNone(capability.probe_tools({}, None))
        with patch.object(capability, "_chat", return_value=(400, "does not support images")):
            self.assertIs(capability.probe_vision({}, None), False)
        with patch.object(capability, "_chat", return_value=(400, "tools not supported")):
            self.assertIs(capability.probe_tools({}, None), False)

    def test_vision_does_not_match_red_inside_unrelated_words(self):
        with patch.object(capability, "_chat", return_value=(200, {"content": "Image required"})):
            self.assertIsNot(capability.probe_vision({}, None), True)

    def test_model_list_accepts_numeric_strings_but_not_junk_or_training_window(self):
        def got(x):
            return capability.context_from_models({"data": [{"id": "large-vl", "max_model_len": x,
                                                              "n_ctx_train": 2097152}]}, "large-vl")
        for text in ("1048576", " 1048576 ", 1048576):
            self.assertEqual(got(text), (1048576, "vllm"))
        for value in (True, 12, 131072.5, "64K", "-2048", "", "9" * 5000, float("inf")):
            self.assertIsNone(got(value))

    def test_reject_borrowing_an_unrelated_models_context(self):
        data = {"data": [{"id": "small"}, {"id": "large", "max_model_len": 1048576}]}
        self.assertIsNone(capability.context_from_models(data, "small"))

    def test_vllm_mm_limit_errors_learn_the_actual_limit(self):
        for detail in ("At most 2 image(s) may be provided in one request.",
                       "The maximum number of images per request is 2",
                       "Only 2 images are supported per prompt", "每次请求最多支持 2 张图片"):
            self.assertEqual(capability.image_error(detail), ("too_many", 2), detail)
        self.assertIsNone(capability.image_error("image too large; maximum 2 megabytes"))


class JsonTools(unittest.TestCase):
    def test_json_adapter_cannot_promote_examples_or_unlisted_tools(self):
        service = FakeOpenAI("回环", model="visual", vision=True)
        self.addCleanup(service.close)
        e = RealEnv([service.endpoint()], model={"tool_mode": "json"})
        self.addCleanup(e.close)
        client = llm.OpenAIClient(e.cfg)
        good = '{"tool":"get_time","args":{}}'
        for text in ("例子 " + good, good + " 不执行", '{"tool":"write_file","args":{}}',
                     '{"args":{},"tool":"get_time","final":"示例"}', '{"tool":"get_time","args":"{}"}'):
            service.answer = lambda body: (200, {"content": text})
            res = client.chat([{"role": "user", "content": "本地测试"}], tools=capability.PROBE_TOOL)
            self.assertFalse(res.tool_calls, text)
        service.answer = lambda body: (200, {"content": good})
        res = client.chat([{"role": "user", "content": "本地测试"}], tools=capability.PROBE_TOOL)
        self.assertEqual(res.tool_calls[0]["name"], "get_time")


class GatewayOptions(unittest.TestCase):
    def env(self, kernel="builtin", *, tools=True, mode="auto"):
        service = FakeOpenAI("本地模型", model="new-vl-without-profile", vision=True, tools=tools)
        self.addCleanup(service.close)
        with patch.object(capability.Capabilities, "start"):
            env = RealEnv([service.endpoint()], kernel=kernel,
                          model={"timeout": 5, "retries": 0, "thinking": False, "tool_mode": mode})
        self.addCleanup(env.close)
        self.assertEqual(env.rt.kernel_name, kernel)
        service.requests.clear()
        return env, service

    def test_server_wait_is_not_reported_as_an_unknown_model_capability_or_a_disconnect(self):
        env, service = self.env("builtin")
        ep = service.endpoint()
        modelprotocol._record_wait(env.cfg, ep, 429, {"Retry-After": "30"})
        self.assertIsNone(capability.probe_vision(ep, env.cfg))
        self.assertIsNone(capability.probe_tools(ep, env.cfg))
        self.assertEqual(service.requests, [])

    def check_options(self, kernel):
        env, service = self.env(kernel)
        # 反向要求另一种输出长度字段。代理只接受其默认采样，不接受模板和用量扩展。
        names = []
        def accept(body):
            if not names:
                names.extend(("max_tokens", "max_completion_tokens"))
                if "max_tokens" not in body:
                    names.reverse()
            if names[0] in body:
                return 400, "Unsupported parameter: '%s'. Use '%s' instead." % tuple(names)
            if "temperature" in body:
                return 400, "Unsupported value: 'temperature' does not support 0.3 with this model. Only the default (1) value is supported."
            if "stream_options" in body:
                return 422, "Unknown parameter 'stream_options'"
            if "chat_template_kwargs" in body:
                return 422, "Unrecognized request argument supplied: chat_template_kwargs"
            return 200, {"content": "核对成功"}
        service.answer = accept
        sid = env.session()
        env.say(sid, "检查附件", [IMG])
        self.assertEqual(env.rt.store.session(sid)["status"], "done")
        calls = service.chats()
        self.assertGreaterEqual(len(calls), 4)
        self.assertLessEqual(len(calls), 5)
        first, last = calls[0], calls[-1]
        self.assertTrue(first.get("tools"))
        self.assertIn(IMG, str(first["messages"]))
        self.assertEqual(first[names[0]], last[names[1]])
        for body in calls:
            for key in ("messages", "tools", "model", "stream"):
                self.assertEqual(first[key], body[key], key)
        self.assertFalse({names[0], "stream_options", "temperature", "chat_template_kwargs"} & last.keys())
        service.requests.clear()
        env.say(env.session(), "第二份附件", [IMG])
        self.assertEqual(len(service.chats()), 1)
        self.assertIn(names[1], service.chats()[0])

    def test_builtin_preserves_images_tools_and_token_budget(self):
        self.check_options("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_preserves_images_tools_and_token_budget(self):
        self.check_options("langgraph")

    def test_nonstreaming_probe_negotiates_too(self):
        env, service = self.env()
        old = service.answer
        def reject(body):
            if "max_tokens" in body:
                return 400, "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."
            return old(body)
        service.answer = reject
        self.assertTrue(capability.probe_vision(service.endpoint(), env.cfg))
        self.assertTrue(capability.probe_tools(service.endpoint(), env.cfg))
        self.assertEqual(len(service.requests), 3)
        self.assertEqual(service.requests[0]["max_tokens"], service.requests[1]["max_completion_tokens"])
        self.assertIn("max_completion_tokens", service.requests[2])

    def test_never_retry_unrelated_errors_or_strip_an_invalid_tool(self):
        env, service = self.env()
        client = llm.OpenAIClient(env.cfg)
        for code, reason in [(401, "Unsupported parameter 'temperature'"),
                             (400, "Invalid schema for tool get_time: unknown parameter 'temperature' in tools[0]"),
                             (422, "messages[2].tool_call_id required"), (400, "invalid tool name")]:
            service.requests.clear()
            service.answer = lambda body: (code, reason)
            with self.assertRaises(llm.LLMError):
                client.chat([{"role": "user", "content": "测试"}], capability.PROBE_TOOL)
            self.assertEqual(len(service.chats()), 1, reason)
            self.assertTrue(service.chats()[0]["tools"])
            self.assertIn("temperature", service.chats()[0])

    def test_incompatible_token_names_cannot_loop_or_drop_output_budget(self):
        env, service = self.env()
        service.answer = lambda body: (400, "Unsupported parameter '%s'" %
                                        ("max_tokens" if "max_tokens" in body else "max_completion_tokens"))
        with self.assertRaises(llm.LLMError):
            llm.OpenAIClient(env.cfg).chat([{"role": "user", "content": "测试"}], max_tokens=700)
        self.assertEqual(len(service.chats()), 2)
        self.assertEqual(service.chats()[0]["max_tokens"], 700)
        self.assertEqual(service.chats()[1]["max_completion_tokens"], 700)
        service.answer = lambda body: (200, {"content": "ok"})
        llm.OpenAIClient(env.cfg).chat([{"role": "user", "content": "新会话"}], max_tokens=321)
        self.assertEqual(service.chats()[-1]["max_tokens"], 321)

    def test_builtin_does_not_silently_lose_tools_on_text_only_answer(self):
        env, service = self.env(tools=False)
        service.answer = lambda body: (200, {"content": "假定完成" if body.get("tools") else '{"final":"已检查"}'})
        env.say(env.session(), "处理表格")
        self.assertEqual(service.chats()[0].get("response_format"), {"type": "json_object"})
        self.assertNotIn("tools", service.chats()[0])

    def check_json(self, kernel, mode):
        env, service = self.env(kernel, mode=mode)
        def respond(body):
            if body.get("tools"):
                return 400, "This server does not support tools"
            if body.get("response_format"):
                return 422, "Unsupported parameter: response_format"
            return 200, {"content": '{"final":"格式可用"}'}
        service.answer = respond
        sid = env.session()
        events = env.say(sid, "简单验证")
        self.assertEqual(env.rt.store.session(sid)["status"], "done")
        self.assertIn("格式可用", str(events))
        calls = service.chats()
        self.assertEqual(len(calls), 3 if mode == "auto" else 2)
        self.assertEqual(calls[-2].get("response_format"), {"type": "json_object"})
        self.assertNotIn("tools", calls[-1])
        self.assertIn("read_file", str(calls[-1]["messages"]))

    def test_builtin_json_when_native_api_unavailable(self):
        self.check_json("builtin", "auto")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_json_when_native_api_unavailable(self):
        self.check_json("langgraph", "auto")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_obeys_explicit_json_mode(self):
        self.check_json("langgraph", "json")

    def test_local_config_stays_separate_from_other_models_and_explicit_provider_mode(self):
        env, service = self.env()
        ep = service.endpoint()
        body = {"model": "other", "temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}
        known = modelprotocol.Options(env.cfg, ep)
        error = json.dumps({"detail": [{"type": "extra_forbidden", "loc": ["body", "temperature"]}]})
        self.assertTrue(known.reject(422, error, body))
        known.accept()
        self.assertNotIn("temperature", modelprotocol.Options(env.cfg, ep).prepare(body))
        self.assertEqual(modelprotocol.Options(env.cfg, {**ep, "model": "new"}).prepare(body), body)
        self.assertNotIn("_chat_preferences", env.cfg.data)
        self.assertFalse(known.reject(422, error.replace('"body"', '"body","tools"'), body))
        api = {"base_url": "https://api.deepseek.com/v1", "kind": "openai", "model": "unlisted"}
        actual = modelprotocol.Options(env.cfg, api).prepare(body)
        self.assertEqual(actual.get("thinking"), {"type": "disabled"})
        self.assertNotIn("chat_template_kwargs", actual)
        proxy = dict(api, base_url="https://api.deepseek.com.example.org")
        self.assertEqual(modelprotocol.Options(env.cfg, proxy).prepare(body), body)

    def test_template_switch_goes_to_every_inside_endpoint_and_no_outside_cloud(self):
        """版本 38：思考开关不只发给“自己部署的”。公司内网的地址，添加时选了“其他（OpenAI 兼容接口）”也发——
        vLLM 上的 DeepSeek V4.1、Qwen3 不发开关时思考是开着的。公司外面的云服务不发。"""
        switch = modelprotocol.template_switch
        self.assertTrue(switch({"base_url": "http://10.0.0.8:8000/v1", "model": "m"}))                       # 没写种类：按自己部署的
        self.assertTrue(switch({"base_url": "http://10.0.0.8:8000/v1", "model": "m", "kind": "openai"}))    # 内网 + 通用接口
        self.assertTrue(switch({"base_url": "http://127.0.0.1:11434/v1", "model": "m", "kind": "openai"}))  # 本机的 Ollama：它会忽略
        self.assertTrue(switch({"base_url": "http://gpu-server:8000/v1", "model": "m", "kind": "openai"}))  # 只有一个词的主机名
        for outside in ("https://api.openai.com/v1", "https://dashscope.aliyuncs.com/compatible-mode/v1", "https://api.deepseek.com/v1"):
            self.assertFalse(switch({"base_url": outside, "model": "m", "kind": "openai", "internal": True}), outside)
        self.assertTrue(switch({"base_url": "https://api.openai.com/v1", "model": "m", "kind": "vllm"}))     # 明确说了是自己部署的：照旧
        self.assertFalse(switch(None))

    def check_inside_openai_kind(self, kernel):
        service = FakeOpenAI("公司网关", model="deepseek-v4.1-flash", vision=True, tools=True)
        self.addCleanup(service.close)
        with patch.object(capability.Capabilities, "start"):
            env = RealEnv([service.endpoint(kind="openai")], kernel=kernel, model={"timeout": 5, "retries": 0, "tool_mode": "auto"})
        self.addCleanup(env.close)
        service.requests.clear()
        sid = env.session()
        env.say(sid, "你好")
        self.assertEqual(env.rt.store.session(sid)["status"], "done")
        chats = service.chats()
        self.assertTrue(chats)
        for body in chats:
            self.assertEqual(body.get("chat_template_kwargs"), {"enable_thinking": False}, kernel)
            self.assertNotIn("thinking", body)
        # 网关不认这个参数：去掉重发，这一轮照样做完；之后不再带
        refused = []
        def strict(body):
            if "chat_template_kwargs" in body:
                refused.append(1)
                return 422, "Unrecognized request argument supplied: chat_template_kwargs"
            return 200, {"content": "收到"}
        service.answer = strict
        service.requests.clear()
        env.cfg.__dict__.pop("_chat_preferences", None)
        sid = env.session()
        env.say(sid, "再来一次")
        self.assertEqual(env.rt.store.session(sid)["status"], "done")
        self.assertEqual(len(refused), 1)
        self.assertNotIn("chat_template_kwargs", service.chats()[-1])
        service.requests.clear()
        env.say(env.session(), "第三次")
        self.assertEqual(len(refused), 1)                                        # 记住了，不再试
        self.assertTrue(all("chat_template_kwargs" not in body for body in service.chats()))

    def test_builtin_sends_the_switch_to_an_inside_gateway_added_as_generic(self):
        self.check_inside_openai_kind("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_sends_the_switch_to_an_inside_gateway_added_as_generic(self):
        self.check_inside_openai_kind("langgraph")

    def test_unsupported_tool_choice_is_not_a_failed_tools_probe(self):
        self.assertFalse(modelprotocol.tools_unsupported(400, "tool_choice required is not supported"))
        self.assertFalse(modelprotocol.tools_unsupported(400, "tools[3].function.parameters: unsupported parameter"))
        self.assertFalse(modelprotocol.tools_unsupported(401, "tools unsupported"))
        self.assertTrue(modelprotocol.tools_unsupported(422, "Unsupported parameter: 'tools'"))
        self.assertTrue(modelprotocol.tools_unsupported(400, "tool choice requires --enable-auto-tool-choice"))

    def revoked_retry(self, kernel):
        env, service = self.env(kernel)
        def revoke(body):
            env.cfg.update({"endpoints": []})
            return 400, "Unsupported parameter: 'temperature'"
        service.answer = revoke
        sid = env.session()
        env.say(sid, "开始后撤销模型端点", [IMG])
        self.assertEqual(len(service.chats()), 1)
        self.assertEqual(env.rt.store.session(sid)["status"], "paused")

    def test_builtin_retry_rechecks_configuration(self):
        self.revoked_retry("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_langgraph_retry_rechecks_configuration(self):
        self.revoked_retry("langgraph")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_async_request_keeps_headers_and_preserves_content(self):
        import httpx
        env, service = self.env("langgraph")
        posts = []
        checks = []
        data = {"model": "unlisted", "messages": [{"role": "user", "content": "测试文本"}],
                "temperature": .3, "max_tokens": 421}
        def response(req):
            posts.append((json.loads(req.content), req.headers))
            if len(posts) == 1:
                return httpx.Response(422, json={"detail": [{"loc": ["body", "temperature"], "type": "extra_forbidden"}]})
            return httpx.Response(200, json={"ok": True})
        async def verify(request):
            checks.append(request)
        async def send():
            c, client = modelprotocol.http_clients(env.cfg, service.endpoint(),
                                                   {"transport": httpx.MockTransport(response)}, checks.append, verify)
            try:
                async with client:
                    res = await client.post(service.base_url + "/chat/completions", json=data, headers={"X-Trace": "abc"})
                    self.assertTrue(res.json()["ok"])
            finally:
                c.close()
        asyncio.run(send())
        self.assertEqual(len(checks), 2)
        self.assertEqual(posts[1][1]["X-Trace"], "abc")
        self.assertEqual(posts[0][0], data)
        self.assertEqual(posts[1][0], {k: v for k, v in data.items() if k != "temperature"})

    def test_http_rejection_with_reset_or_partial_body_preserves_status_not_capability_changes(self):
        import io
        from urllib.error import HTTPError
        from urllib.request import OpenerDirector
        from http.client import IncompleteRead

        env, service = self.env()
        ep = env.cfg.get("endpoints")[0]
        prompt = [{"role": "user", "content": "断线回归"}]

        class Broken(io.BytesIO):
            def read(self, *args):
                raise ConnectionResetError("错误正文没有传完")

        class Partial(io.BytesIO):
            def read(self, *args):
                raise IncompleteRead(b"tools not supported")

        for code, body in ((302, Broken), (401, Broken), (400, Partial), (422, Broken), (400, io.BytesIO)):
            with self.subTest(code=code, stream=body.__name__):
                def reject(*args, **kwargs):
                    raise HTTPError(ep["base_url"], code, "error", {"Content-Length": "900"},
                                    body(b"unsupported parameter: temperature"))
                client = llm.OpenAIClient(env.cfg)
                with patch.object(OpenerDirector, "open", side_effect=reject) as sent:
                    with self.assertRaises(llm.LLMError) as caught:
                        client.chat(prompt, tools=capability.PROBE_TOOL)
                    self.assertEqual(caught.exception.kind, "http")
                    self.assertIn("HTTP %d" % code, str(caught.exception))
                    self.assertEqual(sent.call_count, 1)
                    self.assertFalse(client._json_endpoints)
                    self.assertEqual(capability._chat(ep, env.cfg, prompt), (code, ""))
                    self.assertEqual(sent.call_count, 2)
        self.assertFalse(service.requests)

    def test_unfinished_nonstream_fallback_tool_and_malformed_completion_never_reach_dispatch(self):
        import io
        from http.client import IncompleteRead
        from urllib.request import OpenerDirector
        env, _ = self.env()
        prompt = [{"role": "user", "content": "本地应答完整性检查"}]
        result = {"message": {"tool_calls": [{"id": "a", "type": "function",
                  "function": {"name": "get_time", "arguments": "{}"}}]}}
        incomplete = json.dumps({"choices": [result]}).encode()
        class Reply(io.BytesIO):
            headers = {"Content-Type": "application/json"}
            def read(self, *args):
                data = super().read(*args)
                if not data:
                    raise IncompleteRead(b"truncated")
                return data
        for data in (incomplete, incomplete[:-2], b'{"choices":[]}', b'{}', b""):
            with self.subTest(data=data[:20]), patch.object(OpenerDirector, "open", side_effect=lambda *a, **kw: Reply(data)):
                client = llm.OpenAIClient(env.cfg)
                with patch.object(llm.time, "sleep"), self.assertRaises(llm.LLMError) as caught:
                    client.chat(prompt, tools=capability.PROBE_TOOL)
                self.assertEqual(caught.exception.kind, "unreachable")
        result["finish_reason"] = "tool_calls"
        with patch.object(OpenerDirector, "open", return_value=Reply(json.dumps({"choices": [result]}).encode())):
            actual = client.chat(prompt, tools=capability.PROBE_TOOL)
            self.assertEqual(actual.tool_calls[0]["name"], "get_time")

    def test_compatibility_does_not_follow_a_redirect_to_a_different_service(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        requests = []
        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_POST(self):
                requests.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/unexpected")
                self.end_headers()
            def do_GET(self):
                requests.append(self.path)
                self.send_response(404)
                self.end_headers()
        env, service = self.env()
        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                env.cfg.update({"endpoints": [service.endpoint(base_url="http://127.0.0.1:%d/v1" % server.server_port)]})
                with self.assertRaises(llm.LLMError):
                    llm.OpenAIClient(env.cfg).chat([{"role": "user", "content": "不应跟随重定向"}])
            finally:
                server.shutdown()
                worker.join(2)
        self.assertEqual(requests, ["/v1/chat/completions"])
