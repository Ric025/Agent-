"""上下文大小自动识别并用上（版本 22，docs/实施说明.md 第 36 节）。

对着假的 OpenAI 兼容服务（tests/fake_openai.py）：探测到的大小自动生效、几种服务的报法、
服务端说"装不下"时记下上限并压缩重试（两个内核）。"""
from __future__ import annotations
import unittest

from helpers import wait_until, HAS_LG, LG_SKIP
from fake_openai import FakeOpenAI
from test_capability import RealEnv
from agent import capability, context

OPENAI_ERR = ("This model's maximum context length is 32768 tokens. However, you requested 40000 tokens "
              "(35904 in the messages, 4096 in the completion).")
LLAMA_ERR = ('{"error":{"code":400,"message":"the request exceeds the available context size, try increasing it",'
             '"type":"exceed_context_size_error","n_prompt_tokens":9000,"n_ctx":8192}}')


class Parse(unittest.TestCase):
    def test_overflow_errors(self):
        self.assertEqual(capability.parse_overflow(400, OPENAI_ERR), {"limit": 32768})
        self.assertEqual(capability.parse_overflow(400, LLAMA_ERR), {"limit": 8192})
        self.assertEqual(capability.parse_overflow(400, "the request exceeds the available context size (4,096 tokens)"),
                         {"limit": 4096})
        self.assertEqual(capability.parse_overflow(413, "Prompt is too long"), {"limit": None})
        # 不是"装不下"的 400、别的状态码：不认
        self.assertIsNone(capability.parse_overflow(400, "tool choice is not supported"))
        self.assertIsNone(capability.parse_overflow(500, OPENAI_ERR))
        self.assertIsNone(capability.parse_overflow(401, "invalid api key"))

    def test_models_listing(self):
        f = capability.context_from_models
        self.assertEqual(f({"data": [{"id": "m", "max_model_len": 65536}]}, "m"), (65536, "vllm"))
        self.assertEqual(f({"data": [{"id": "m", "context_length": 200000}]}, "m"), (200000, "models"))
        self.assertEqual(f({"data": [{"id": "m", "top_provider": {"context_length": 128000}}]}, "m"), (128000, "models"))
        # 名字对不上：所有条目报同一个数才用（一台 vLLM 上的几个别名）；报得不一样就不猜
        self.assertEqual(f({"data": [{"id": "a", "max_model_len": 32768}, {"id": "b", "max_model_len": 32768}]}, "x"),
                         (32768, "vllm"))
        self.assertIsNone(f({"data": [{"id": "a", "context_length": 8192}, {"id": "b", "context_length": 200000}]}, "x"))
        # 训练时的上限不是实际生效的大小（Ollama、llama.cpp 常常开得比它小）：不认
        self.assertIsNone(f({"data": [{"id": "m", "meta": {"n_ctx_train": 131072}}]}, "m"))
        self.assertIsNone(f({"data": [{"id": "m", "max_model_len": 100}]}, "m"))       # 小得不像话的数不当真
        self.assertIsNone(f({}, "m"))

    def test_max_output_follows_window(self):
        class Cfg:
            def get(self, *a, default=None):
                return default
        self.assertEqual(context.max_output(Cfg(), 32768), 4096)
        self.assertEqual(context.max_output(Cfg(), 8192), 2048)
        self.assertEqual(context.max_output(Cfg(), 2048), 512)
        self.assertEqual(context.max_output(Cfg(), 8192, asked=800), 800)


class Base(unittest.TestCase):
    def setUp(self):
        self.servers, self.envs = [], []

    def tearDown(self):
        for e in self.envs:
            e.close()
        for s in self.servers:
            s.close()

    def fake(self, *a, **kw):
        s = FakeOpenAI(*a, **kw)
        self.servers.append(s)
        return s

    def renv(self, eps, **kw):
        e = RealEnv(eps, **kw)
        self.envs.append(e)
        return e

    def model(self, e):
        return capability.get(e.rt).report()["models"][0]


class Window(Base):
    def test_detected_is_used(self):
        a = self.fake("A", max_len=65536)
        e = self.renv([a.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_from"]), (65536, "detected", "vllm"))
        self.assertEqual(context.input_budget(e.cfg, None, e.rt), 65536 - 4096 - 1024)
        self.assertEqual(e.rt.context_usage(e.session())["limit"], 65536 - 4096 - 1024)
        # 64K 以上：工具不再按需加载
        from agent import toolsets
        self.assertFalse(toolsets.lazy_on(e.rt))

    def test_own_setting_wins_but_not_above_server(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint(context_window=8192)])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"]), (8192, "config"))          # 手写得小：听用户的
        b = self.fake("B", max_len=32768)
        e2 = self.renv([b.endpoint(context_window=262144)])
        m2 = self.model(e2)
        self.assertEqual((m2["context"], m2["context_source"], m2["context_configured"]), (32768, "clamped", 262144))

    def test_auto_off(self):
        a = self.fake("A", max_len=65536)
        e = self.renv([a.endpoint()], model={"timeout": 10, "context_auto": False})
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_detected"]), (32768, "default", 65536))

    def test_nothing_reported(self):
        a = self.fake("A", max_len=None)
        e = self.renv([a.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_detected"]), (32768, "default", None))

    def test_other_field_names(self):
        a = self.fake("A", max_len={"context_length": 16384})
        e = self.renv([a.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_from"]), (16384, "models"))
        self.assertEqual(context.input_budget(e.cfg, None, e.rt), 16384 - 4096 - 1024)

    def test_small_window_shrinks_output(self):
        a = self.fake("A", max_len=8192)
        e = self.renv([a.endpoint()])
        self.assertEqual(context.input_budget(e.cfg, None, e.rt), 8192 - 2048 - 1024)
        sid = e.session()
        e.say(sid, "你好")
        self.assertEqual(a.chats()[-1]["max_tokens"], 2048)       # 发出去的请求也跟着收

    def test_native_endpoints(self):
        for native, want in (
                ({"/props": {"default_generation_settings": {"n_ctx": 16384}}}, (16384, "llama.cpp")),
                ({"/api/ps": {"models": [{"name": "m", "model": "m", "context_length": 8192}]}}, (8192, "ollama")),
                ({"/api/v0/models": {"data": [{"id": "m", "loaded_context_length": 12000, "max_context_length": 131072}]}},
                 (12000, "lmstudio")),
                ({"/api/ps": {"models": [{"name": "other", "context_length": 8192}]}}, None),        # 装载着的不是这个模型
                ({"/api/v0/models": {"data": [{"id": "m", "max_context_length": 131072}]}}, None)):  # 没装载：只有训练上限，不认
            s = self.fake("A", max_len=None, native=native)
            self.assertEqual(capability.native_context(s.endpoint()), want, native)
        s = self.fake("A", max_len=None, native={"/props": {"default_generation_settings": {"n_ctx": 16384}}})
        e = self.renv([s.endpoint()])
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_from"]), (16384, "detected", "llama.cpp"))

    def test_follows_server_restart(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint()])
        caps = capability.get(e.rt)
        self.assertEqual(self.model(e)["context"], 32768)
        a.max_len = 131072                       # 管理员把服务的上限调大了
        caps._probe_one(caps.endpoints()[0], force=False)      # 平时看在不在线的那一下
        self.assertEqual(self.model(e)["context"], 131072)

    def test_learn_from_errors(self):
        a = self.fake("A", max_len=None)
        e = self.renv([a.endpoint()])
        caps = capability.get(e.rt)
        ep = caps.endpoints()[0]
        # 报的上限比现在用的小：记上限
        self.assertEqual(caps.learn_overflow(ep, 16000), 16000)
        m = self.model(e)
        self.assertEqual((m["context"], m["context_source"], m["context_from"]), (16000, "error", "error"))
        # 报的上限不比现在小（或者没报）：是我们估少了，留余量，一次 15%，最多 45%
        self.assertEqual(caps.learn_overflow(ep, 16000), int(16000 * 0.85))
        self.assertEqual(caps.learn_overflow(ep, None), int(16000 * 0.70))
        caps.learn_overflow(ep, None)
        self.assertEqual(caps.learn_overflow(ep, None), int(16000 * 0.55))
        self.assertEqual(self.model(e)["context_margin"], 0.45)
        # 平时看一眼不会把报错里学到的冲掉；重新探测时服务端仍然什么都不报，学到的也留着
        caps._probe_one(ep, force=False)
        caps._probe_one(ep, force=True)
        self.assertEqual(self.model(e)["context"], int(16000 * 0.55))

    def test_reprobe_resets_margin_when_limit_changes(self):
        a = self.fake("A", max_len=32768)
        e = self.renv([a.endpoint()])
        caps = capability.get(e.rt)
        ep = caps.endpoints()[0]
        caps.learn_overflow(ep, 32768)
        self.assertEqual(self.model(e)["context"], int(32768 * 0.85))
        caps._probe_one(ep, force=True)          # 上限没变：余量接着用
        self.assertEqual(self.model(e)["context"], int(32768 * 0.85))
        a.max_len = 65536
        caps._probe_one(ep, force=True)          # 上限变了：重新来
        self.assertEqual((self.model(e)["context"], self.model(e)["context_margin"]), (65536, 0.0))

    def test_auto_off_does_not_learn(self):
        a = self.fake("A", max_len=None)
        e = self.renv([a.endpoint()], model={"timeout": 10, "context_auto": False})
        caps = capability.get(e.rt)
        self.assertIsNone(caps.learn_overflow(caps.endpoints()[0], 8000))
        self.assertEqual(self.model(e)["context"], 32768)


class OverflowMixin:
    kernel = "builtin"

    def run_overflow(self, style="openai"):
        # 服务端什么都不报，所以先按默认的 32768 算；其实它只装得下 8000（这里用"对话超过 5000 个字"来模拟）
        a = self.fake("A", max_len=None, limit_tokens=8000, limit_chars=5000, limit_style=style)
        e = self.renv([a.endpoint()], kernel=self.kernel)
        sid = e.session()
        e.say(sid, "第一件事：" + "甲" * 3000)
        self.assertEqual(a.overflows, 0)
        evs = e.say(sid, "第二件事：" + "乙" * 3000)
        return a, e, sid, evs

    def test_learns_and_retries(self):
        a, e, sid, evs = self.run_overflow()
        self.assertGreaterEqual(a.overflows, 1)
        m = capability.get(e.rt).report()["models"][0]
        self.assertEqual((m["context"], m["context_source"]), (8000, "error"))
        self.assertEqual(e.rt.store.session(sid)["status"], "done", [x["payload"] for x in evs if x["type"] == "error"])
        notes = [x["payload"]["text"] for x in evs if x["type"] == "notice"]
        self.assertTrue(any("装不下" in t and "8,000" in t for t in notes), notes)
        answers = [x for x in evs if x["type"] == "assistant_message"]
        self.assertEqual(len(answers), 2)                      # 第二句也答上了，没停下来等人
        # 重试时发出去的那一份里，对话文字没超过它装得下的
        last = a.chats()[-1]
        said = "".join(m["content"] for m in last["messages"] if m["role"] != "system" and isinstance(m["content"], str))
        self.assertLessEqual(len(said), 5000)
        self.assertIn("第二件事", said)                         # 用户刚说的这句还在

    def test_llamacpp_wording(self):
        a, e, sid, evs = self.run_overflow("llamacpp")
        self.assertEqual(capability.get(e.rt).report()["models"][0]["context"], 8000)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")


class OverflowBuiltin(OverflowMixin, Base):
    kernel = "builtin"


@unittest.skipUnless(HAS_LG, LG_SKIP)
class OverflowLangGraph(OverflowMixin, Base):
    kernel = "langgraph"


if __name__ == "__main__":
    unittest.main()
