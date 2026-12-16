"""自部署 OpenAI 兼容服务。只使用本机回环服务和合成图片，不依赖具体模型。"""
import unittest
from unittest.mock import patch

from agent import capability, context, modelinfo, modelprotocol, shared
from fake_openai import FakeOpenAI
from helpers import ApiCase, HAS_LG, LG_SKIP
from test_capability import RealEnv


class ServiceLimits(unittest.TestCase):
    def runtime(self, model="gateway-model", context=None, **kw):
        fake = FakeOpenAI("内网", model=model, vision=True, max_len=context)
        self.addCleanup(fake.close)
        ep = fake.endpoint(kind="vllm", **kw)
        env = RealEnv([ep])
        self.addCleanup(env.close)
        return fake, env.rt.caps, ep

    def test_local_profile_does_not_turn_a_public_ceiling_into_observed_capacity(self):
        fake, caps, ep = self.runtime("DeepSeek-V4.1-Flash")
        plan = caps.context_plan(ep)
        # 版本 37：服务没报时，自己部署的也按模型名认（来源 known，不算"服务报的"），太大的先按 262,144 用。
        # 版本 35、36 这里是 ("default", 32768)：大模型读文件一次只读一点，正是用户抱怨过的。
        self.assertEqual((plan["source"], plan["full"], plan["window"], plan["capped"]), ("known", 1_000_000, 262144, True))
        self.assertIsNone(plan["detected"])
        self.assertEqual(caps.context_plan(dict(ep, context_from_name=True))["source"], "known")
        # 这个模型明确选了"仅按服务或手填"的不认。
        off = caps.context_plan(dict(ep, context_from_name=False))
        self.assertEqual((off["source"], off["window"]), ("default", 32768))
        # 带发布日期后缀的名字（模型卡上的写法）也认，私有别名照旧不认。
        self.assertEqual(caps.context_plan(dict(ep, model="deepseek-ai/DeepSeek-V4.1-Flash-1017"))["source"], "known")
        self.assertEqual(caps.context_plan(dict(ep, model="corp-deepseek-xl-1017-multimodal"))["source"], "default")
        fake.max_len = 65536
        caps._probe_one(ep)
        self.assertEqual((caps.window(ep), caps.info(ep)["context_source"]), (65536, "detected"))
        self.assertEqual(caps.context_of(dict(ep, context_window=262144)), 65536)
        self.assertEqual(caps.context_of(dict(ep, context_window=8192)), 8192)

    def test_aliases_or_incomplete_gateway_listing_never_borrow_another_model(self):
        fake, caps, ep = self.runtime("corp-alias")
        catalog = {"data": [{"id": "other", "max_model_len": 1048576}, {"id": "unrelated"}]}
        self.assertIsNone(capability.context_from_models(catalog, "not-in-list"))
        with patch.object(capability, "ping", return_value={"data": catalog["data"][:1]}):
            for refresh in (True, False):
                caps._probe_one(ep, force=refresh)
                self.assertEqual(caps.context_plan(ep)["source"], "default")
        self.assertIsNone(modelinfo.known_context("corp-deepseek-xl-1017-multimodal"))
        self.assertIsNone(modelinfo.known_context("deepseek-v40-local"))
        self.assertIsNone(modelinfo.known_context("deepseek-OCR"))

    def verify_payloads(self, kernel, *, max_images=2, cost=1300):
        from test_bigmodels import image_urls
        gateway = FakeOpenAI("本机测试", model="alias-vision-A", vision=True, max_len=131072)
        self.addCleanup(gateway.close)
        env = RealEnv([gateway.endpoint(kind="vllm", max_images=max_images, image_tokens=cost, max_output=4096,
                                        thinking_request="deepseek_off")], kernel=kernel)
        self.addCleanup(env.close)
        images = [capability.data_url(capability.png(88, 65, lambda x, y: (v, x, y))) for v in (25, 60, 91, 115)]
        sid = env.session()
        with gateway.lock:
            first = len(gateway.requests)
        events = env.say(sid, "核对四张合成凭证", images)
        self.assertEqual(env.rt.store.session(sid)["status"], "done")
        with gateway.lock:
            calls = [r for r in gateway.requests[first:] if image_urls(r["messages"])]
        self.assertEqual([len(image_urls(c["messages"])) for c in calls], [2, 2])
        self.assertEqual([url for r in calls for url in image_urls(r["messages"])], images)
        self.assertTrue(all(r["model"] == gateway.model for r in calls))
        self.assertTrue(all("api_key" not in r for r in calls))
        self.assertTrue(all(r.get("thinking") == {"type": "disabled"} and "chat_template_kwargs" not in r
                            and "image_tokens" not in r for r in calls))
        self.assertTrue(any(e["type"] == "image_observation" for e in events))

    def test_configured_image_ceiling_on_wire_builtin(self):
        self.verify_payloads("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_configured_image_ceiling_on_wire_langgraph(self):
        self.verify_payloads("langgraph")

    def test_large_picture_estimate_also_splits_inline_images(self):
        for kernel in (("builtin", "langgraph") if HAS_LG else ("builtin",)):
            with self.subTest(kernel=kernel):
                self.verify_payloads(kernel, max_images=8, cost=45000)

    def test_image_token_estimates_affect_batching_and_selection_without_disabling_images(self):
        gateway, caps, ep = self.runtime(context=32768, image_tokens=9200, max_images=8)
        picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}
        data = [{"role": "user", "content": [picture] * 3}]
        ordinary = dict(ep, model="second", image_tokens=800, context_window=32768, caps={"vision": True})
        self.assertEqual(context.estimate(data, ep) - context.estimate(data), 3 * (9200 - 800))
        self.assertGreater(caps.batch_images(ordinary), caps.batch_images(ep))
        self.assertLessEqual(caps.batch_images(ep) * 9200, caps.context_of(ep) - caps.output_of(ep))
        with patch.object(caps, "endpoints", return_value=[ep, ordinary]):
            order, _ = caps.candidates(need_vision=True, size=9000, images=3)
            self.assertEqual(order, [1, 0])
        self.assertNotIn("image_tokens", gateway.requests[-1])
        self.assertEqual(context.image_tokens({"image_tokens": True}), context.IMAGE_TOKENS)

    def test_gateway_request_format_is_explicit_and_scoped(self):
        _, caps, ep = self.runtime()
        base = {"messages": [{"role": "user", "content": "hello"}], "chat_template_kwargs": {"enable_thinking": True}}
        for wire, expected in (("deepseek_off", {"thinking": {"type": "disabled"}}),
                               ("template_off", {"chat_template_kwargs": {"enable_thinking": False}}),
                               ("server", {})):
            with self.subTest(wire=wire):
                options = modelprotocol.Options(caps.cfg, dict(ep, thinking_request=wire))
                self.assertEqual(options.prepare(base), {"messages": base["messages"], **expected})
        self.assertEqual(modelprotocol.Options(caps.cfg, ep).prepare(base), base)
        self.assertTrue(base["chat_template_kwargs"]["enable_thinking"])

    def test_conservative_image_count_even_with_out_of_order_failures(self):
        _, caps, ep = self.runtime(context=131072, max_images=3)
        self.assertEqual((caps.image_limit(ep), caps.batch_images(ep), caps.scan_pages(ep)), (3, 3, 3))
        caps.learn_image_limit(ep, 1, 3)
        self.assertEqual(caps.learn_image_limit(ep, 2, 3), 1)
        self.assertEqual(caps.image_limit(ep), 1)
        # 上限放在端点和模型的组合上，换模型不沿用旧模型的探测值。
        self.assertEqual(caps.image_limit(dict(ep, model="other")), 3)
        self.assertEqual(caps.image_limit(dict(ep, model="other", max_images=0)), capability.IMAGE_LIMIT)

    def test_zero_picture_refusal_clears_only_after_positive_reprobe(self):
        gateway, caps, ep = self.runtime(max_images=3)
        caps.correct(ep, "vision", False)
        self.assertFalse(caps.info(ep)["vision"])
        self.assertEqual(caps.image_limit(ep), 0)
        with patch.object(capability, "probe_vision", return_value=None):
            caps._probe_one(ep)
            self.assertEqual(caps.image_limit(ep), 0)
        caps._probe_one(ep)
        self.assertTrue(caps.info(ep)["vision"])
        self.assertEqual(caps.image_limit(ep), 3)
        caps.learn_image_limit(ep, 1, 3)
        caps._probe_one(ep)
        self.assertEqual(caps.image_limit(ep), 1)  # 一张探测图成功不能说明能发三张。

    def test_no_stale_million_window_after_gateway_mapping_changes(self):
        _, caps, ep = self.runtime(context=1048576)
        self.assertEqual(caps.context_plan(ep)["detected"], 1048576)
        other = {"data": [{"id": "other", "max_model_len": 1048576}]}
        with patch.object(capability, "ping", return_value=other):
            caps._probe_one(ep, force=True)
        self.assertEqual(caps.context_plan(ep)["source"], "default")
        self.assertIsNone(caps.context_plan(ep)["detected"])
        self.assertEqual(caps.context_of(ep), 32768)

    def test_vision_exclusions_apply_to_probe_as_well(self):
        with patch.object(capability, "probe_vision", return_value=True) as vision:
            fake, caps, ep = self.runtime(context=8192, caps={"vision": False})
            vision.assert_not_called()
            self.assertFalse(caps.info(ep)["vision"])
            self.assertFalse(caps.candidates(need_vision=True)[0])

    def test_image_format_error_is_not_a_text_only_capability(self):
        for error in ("Model does not support image format TIFF", "image_url.url: expected a string URL",
                      "This endpoint does not support image/png", "不支持图片格式：tiff",
                      "Failed to decode image, expected a string in base64 format",
                      "Image resolution exceeds the model's image size limit"):
            with self.subTest(error=error):
                self.assertIsNone(capability.image_error(error))
                self.assertIsNone(capability.parse_overflow(400, error))
        self.assertEqual(capability.image_error("At most 0 image(s) may be provided in one request."), ("unsupported", None))
        self.assertEqual(capability.image_error("Too many images. Maximum number of images per request is 2"), ("too_many", 2))
        self.assertEqual(capability.image_error("Only 3 images are allowed per prompt"), ("too_many", 3))
        self.assertEqual(capability.image_error("This model does not support images"), ("unsupported", None))

    def test_window_parser_prefers_the_actual_limit_not_input_size(self):
        for detail in ("The request exceeds the model's available context size of 65,536 tokens",
                       "Input is too long. max_model_len=65536, requested 71322",
                       "context_length_exceeded: max_context_length: 65536, prompt_tokens: 68100"):
            self.assertEqual(capability.parse_overflow(400, detail), {"limit": 65536}, detail)
        self.assertIsNone(capability.parse_overflow(429, "context length 8192"))
        self.assertEqual(capability.parse_overflow(400, "prompt is too long; maximum context length is ,,, tokens"),
                         {"limit": None})


class LimitsSettings(ApiCase):
    def test_save_validate_and_clear_model_specific_limits_on_switch(self):
        ep = {"base_url": "http://127.0.0.1:9/v1", "model": "only-here", "name": "内网", "kind": "vllm",
              "max_images": 2, "context_from_name": False, "caps": {"vision": True},
              "image_tokens": 1700, "thinking_request": "deepseek_off"}
        for key, bad in (("max_images", True), ("max_images", 0), ("max_images", -1), ("max_images", 1.5),
                         ("context_from_name", "true"), ("image_tokens", False), ("image_tokens", 0),
                         ("thinking_request", "anything")):
            with self.subTest(field=key, value=bad):
                code, _ = self.req("POST", "/api/settings", {"endpoints": [dict(ep, **{key: bad})]})
                self.assertEqual(code, 400)
                with self.assertRaises(shared.BadInput):
                    shared._check_endpoints(self.e.cfg, [dict(ep, **{key: bad})])
        self.assertEqual(shared._check_endpoints(self.e.cfg, [ep]), [ep])
        code, _ = self.req("POST", "/api/settings", {"endpoints": [ep]})
        self.assertEqual(code, 200)
        saved = self.req("GET", "/api/settings")[1]["config"]["endpoints"][0]
        self.assertEqual((saved["max_images"], saved["context_from_name"]), (2, False))
        self.assertEqual(self.req("POST", "/api/model", {"service": 0, "model": "another"})[0], 200)
        ep2 = self.e.cfg.get("endpoints")[0]
        self.assertNotIn("max_images", ep2)
        self.assertNotIn("image_tokens", ep2)
        self.assertNotIn("thinking_request", ep2)
        self.assertFalse(ep2["context_from_name"])
        self.assertNotIn("caps", ep2)
