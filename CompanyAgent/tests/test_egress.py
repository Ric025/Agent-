"""资料不外传（版本 33，agent/egress.py）。

用户的要求："我们上传的公司资料或者什么的是不能往外传的。"这里把每一条能把内容带出去的路都测一遍：
模型、向量和重排模型、语音识别、远程连接器、联网搜索、读网页、往网页里填字和传文件、聊天平台、脚本、第三方库的上报。"""
from __future__ import annotations
import json, os, unittest
from helpers import ApiCase, Case, HAS_LG, LG_SKIP
from agent import capability, egress, voice
from agent.kb import embed as emb
from agent.llm import OpenAIClient, LLMError
from agent.loop import Runner
from agent.tools import REGISTRY, ToolError

NEED_LG = unittest.skipUnless(HAS_LG, LG_SKIP)
OUT = "https://api.model-vendor.example/v1"          # 公司外面
IN = "http://10.20.30.40:8000/v1"                    # 公司里面
SECRET = "本季度华东区销售额为一千二百三十四万元，同比增长百分之十八，其中直营渠道占比百分之六十二，分销渠道占比百分之三十八。"


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


class Inside(unittest.TestCase):
    def test_what_counts_as_inside(self):
        for h in ("127.0.0.1", "localhost", "10.1.2.3", "172.16.0.9", "172.31.255.1", "192.168.1.20", "169.254.1.1",
                  "%d.%d.3.4" % (100, 80), "::1", "fd7a:115c:a1e0::1", "fe80::1", "gpu01", "llm.corp", "model.internal", "nas.local",
                  "box.ts.net", "http://10.0.0.5:8000/v1", "gpu01:8000", "[::1]:8080"):
            self.assertTrue(egress.is_inside_host(h), h)
        for h in ("8.8.8.8", "172.32.0.1", "172.15.0.1", "192.169.1.1", "198.51.100.7", "203.0.113.5", "%d.%d.0.1" % (100, 128),
                  "api.openai.com", "api.deepseek.com", "example.com", "https://open.feishu.cn/x", "2001:4860:4860::8888", "", "0.0.0.0",
                  "localhost.evil.com", "10.0.0.1.evil.com", "internal.example.com"):
            self.assertFalse(egress.is_inside_host(h), h)

    def test_company_domains_from_config(self):
        extra = ["*.example-corp.com", "oa.partner.cn"]
        for h in ("llm.example-corp.com", "example-corp.com", "a.b.example-corp.com", "oa.partner.cn", "https://oa.partner.cn/login"):
            self.assertTrue(egress.is_inside_host(h, extra), h)
        for h in ("example-corp.com.evil.com", "notexample-corp.com", "x.partner.cn", "partner.cn"):
            self.assertFalse(egress.is_inside_host(h, extra), h)

    def test_endpoint_is_judged_by_address_not_by_the_old_flag(self):
        self.assertTrue(egress.endpoint_inside({"base_url": IN}))
        self.assertTrue(egress.endpoint_inside({"base_url": IN, "internal": True}))
        self.assertFalse(egress.endpoint_inside({"base_url": OUT}))
        self.assertFalse(egress.endpoint_inside({"base_url": OUT, "internal": True}))      # 老配置里默认带着的"是"不算数
        # 版本 34：只看地址。internal 写了"否"也不算外面——界面添加模型时，地址是域名的一律写"否"（它只管走不走代理）
        self.assertTrue(egress.endpoint_inside({"base_url": IN, "internal": False}))

    def test_leaks(self):
        corpus = egress.squeeze("前言\n" + SECRET + "\n结尾")
        self.assertTrue(egress.leaks(SECRET[5:45], corpus))
        self.assertTrue(egress.leaks("请翻译：" + SECRET[10:50].replace("，", "，\n  "), corpus))        # 换了排版一样认得出
        self.assertFalse(egress.leaks("华东区 销售额 2024", corpus))                                     # 几个关键词不算
        self.assertFalse(egress.leaks(SECRET[:20], corpus))                                             # 不到 30 个字
        self.assertFalse(egress.leaks(SECRET, ""))

    def test_third_party_reporting_is_off(self):
        env = egress.harden_env({"LANGCHAIN_TRACING_V2": "true", "LANGSMITH_API_KEY": "k", "LANGCHAIN_ENDPOINT": "https://x", "PATH": "/bin"})
        self.assertEqual(env["LANGCHAIN_TRACING_V2"], "false")
        self.assertEqual(env["LANGSMITH_TRACING"], "false")
        self.assertEqual(env["ANONYMIZED_TELEMETRY"], "False")
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")
        self.assertNotIn("LANGSMITH_API_KEY", env)
        self.assertNotIn("LANGCHAIN_ENDPOINT", env)
        self.assertEqual(env["PATH"], "/bin")
        for k, v in egress.QUIET_ENV.items():                                # 引入 agent 包时就已经对当前进程做过了
            if v:
                self.assertEqual(os.environ.get(k), v, k)

    def test_default_is_on(self):
        from agent import config
        self.assertIs(config.DEFAULTS["privacy"]["keep_inside"], True)
        self.assertEqual(config.DEFAULTS["privacy"]["inside_hosts"], [])
        self.assertIs(config.DEFAULTS["privacy"]["allow_chat_platforms"], False)


class Models(Case):
    def eps(self, *urls):
        return [{"name": "模型%d" % i, "base_url": u, "model": "m", "api_key": ""} for i, u in enumerate(urls)]

    def test_outside_models_are_not_chosen(self):
        e = self.env([], endpoints=self.eps(OUT, IN))
        caps = capability.get(e.rt)
        order, why = caps.candidates()
        self.assertEqual(order, [1])
        e.cfg.update({"privacy": {"keep_inside": False}})
        self.assertEqual(capability.get(e.rt).candidates()[0], [0, 1])
        e.cfg.update({"privacy": {"keep_inside": True, "inside_hosts": ["api.model-vendor.example"]}})
        self.assertEqual(capability.get(e.rt).candidates()[0], [0, 1])       # 公司说这是自己的地址

    def test_all_outside_says_why(self):
        e = self.env([], endpoints=self.eps(OUT))
        order, why = capability.get(e.rt).candidates()
        self.assertEqual(order, [])
        self.assertIn("资料不外传", why)
        self.assertIn("api.model-vendor.example", why)
        self.assertIn("公司自己的网址", why)
        self.assertTrue(capability.get(e.rt).models()[0]["outside"])

    def test_builtin_llm_refuses_at_the_last_step(self):
        e = self.env([], endpoints=self.eps(OUT))
        sent = []
        import urllib.request
        real = urllib.request.build_opener

        def spy(*a, **kw):
            sent.append(1)
            raise AssertionError("不该发出请求")
        urllib.request.build_opener = spy
        try:
            llm = OpenAIClient(e.cfg, e.rt)
            with self.assertRaises(LLMError) as cm:
                llm.chat([{"role": "user", "content": SECRET}])
        finally:
            urllib.request.build_opener = real
        self.assertIn("资料不外传", str(cm.exception))
        self.assertEqual(sent, [])

    @NEED_LG
    def test_langgraph_models_refuse_to_be_built(self):
        from agent.lg import models
        e = self.env([], endpoints=self.eps(OUT))
        with self.assertRaises(models.NoModel) as cm:
            models.chat_openai(e.cfg, e.cfg.get("endpoints")[0])
        self.assertIn("资料不外传", str(cm.exception))
        with self.assertRaises(models.NoModel):
            models._usable(e.cfg)
        e.cfg.update({"endpoints": self.eps(OUT, IN)})
        self.assertEqual([x["base_url"] for x in models._usable(e.cfg)], [IN])

    def test_embedding_rerank_and_voice(self):
        e = self.env([], embedding={"engine": "openai", "base_url": OUT, "model": "emb"},
                     rerank={"engine": "vllm", "base_url": OUT, "model": "rr"})
        with self.assertRaises(emb.EmbedError) as cm:
            emb.embed(e.cfg, [SECRET])
        self.assertIn("资料不外传", str(cm.exception))
        with self.assertRaises(emb.EmbedError) as cm:
            emb.rerank(e.cfg, "问题", [SECRET])
        self.assertIn("重排模型", str(cm.exception))
        e.cfg.update({"asr": {"engine": "vllm", "base_url": OUT, "model": "whisper"}})
        with self.assertRaises(voice.ASRError) as cm:
            voice.transcribe(e.cfg, b"RIFF")
        self.assertIn("资料不外传", str(cm.exception))

    def test_remote_connectors(self):
        from agent.mcp import check_remote
        e = self.env([])
        with self.assertRaises(egress.Blocked) as cm:
            check_remote(e.cfg, "外面的", {"url": "https://mcp.vendor.example/mcp"})
        self.assertIn("连接器「外面的」", str(cm.exception))
        check_remote(e.cfg, "里面的", {"url": "http://192.168.1.9:9000/mcp"})
        check_remote(e.cfg, "本机的", {"command": ["python", "server.py"]})
        e.cfg.update({"privacy": {"keep_inside": False}})
        check_remote(e.cfg, "外面的", {"url": "https://mcp.vendor.example/mcp"})


class Tools(Case):
    """这次对话里读过资料以后，搜索词、网址、往外面网页里填的字都不能夹带它的原话。"""

    def setUp(self):
        super().setUp()
        self.e = self.env([tc(("read_file", {"path": "销售.txt"})), {"content": "读完了"}], mode="full")
        self.e.write("销售.txt", SECRET + "\n")
        self.sid = self.e.start("读一下销售.txt")
        self.assertTrue(self.e.wait_status(self.sid, "done"))
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx

    def test_materials_are_collected_from_this_session(self):
        got = egress.materials(self.e.rt, self.sid)
        self.assertIn(egress.squeeze(SECRET), got)
        other = self.e.new_session()
        self.assertEqual(egress.materials(self.e.rt, other), "")

    def test_search_query_cannot_carry_the_text(self):
        with self.assertRaises(ToolError) as cm:
            REGISTRY["web_search"].handler(self.ctx, query=SECRET[:60])
        self.assertIn("资料不外传", str(cm.exception))
        self.assertIn("关键词", str(cm.exception))
        with self.assertRaises(ToolError) as cm:
            REGISTRY["web_search"].handler(self.ctx, query="x" * 300)
        self.assertIn("太长", str(cm.exception))
        with self.assertRaises(ToolError) as cm:
            REGISTRY["github_search"].handler(self.ctx, query=SECRET[:60])
        self.assertIn("资料不外传", str(cm.exception))
        egress.check_outgoing(self.e.rt, self.sid, "华东区 销售额 同比", "搜索词")          # 关键词照常

    def test_url_cannot_carry_the_text(self):
        from urllib.parse import quote
        with self.assertRaises(egress.Blocked):
            egress.check_fetch(self.e.rt, self.sid, "https://translate.example.com/?q=" + quote(SECRET[:60]))
        egress.check_fetch(self.e.rt, self.sid, "https://www.example.com/news/2024")
        egress.check_fetch(self.e.rt, self.sid, "http://10.0.0.8/oa?q=" + quote(SECRET[:60]))     # 公司里面的不管
        with self.assertRaises(egress.Blocked):
            egress.check_fetch(self.e.rt, self.sid, "https://www.example.com/?" + "a" * 2100)

    def test_typing_and_uploading_on_outside_pages(self):
        from agent.tools import browser as bt
        with self.assertRaises(ToolError) as cm:
            bt._keep_inside(self.ctx, "upload", "https://pan.example.com/upload", "销售.txt")
        self.assertIn("不能往上面传文件", str(cm.exception))
        with self.assertRaises(ToolError) as cm:
            bt._keep_inside(self.ctx, "type", "https://chat.example.com/", "帮我润色：" + SECRET[:60])
        self.assertIn("资料不外传", str(cm.exception))
        with self.assertRaises(ToolError):
            bt._keep_inside(self.ctx, "type", "https://chat.example.com/", "字" * (bt.TYPE_MAX + 1))
        bt._keep_inside(self.ctx, "type", "https://www.example.com/search", "华东区 销售额")
        bt._keep_inside(self.ctx, "click", "https://chat.example.com/", None)
        bt._keep_inside(self.ctx, "upload", "http://oa.corp/upload", "销售.txt")                   # 公司里面的网页不受影响
        bt._keep_inside(self.ctx, "type", "http://192.168.3.3/form", SECRET)
        self.e.cfg.update({"privacy": {"inside_hosts": ["*.example.com"]}})
        bt._keep_inside(self.ctx, "upload", "https://pan.example.com/upload", "销售.txt")          # 公司说这是自己的网址
        self.e.cfg.update({"privacy": {"keep_inside": False, "inside_hosts": []}})
        bt._keep_inside(self.ctx, "type", "https://chat.example.com/", SECRET)                     # 关掉以后不拦

    def test_public_pages_are_not_materials(self):
        """从一个公开网页上看到的话，拿去搜不算外传。"""
        self.e.rt.emit(self.sid, "assistant_message", {"content": "", "tool_calls": [{"id": "w1", "name": "web_fetch", "arguments": {}}]})
        page = "公开网页上的一段话：某某公司今天发布了新的季度财报，营收和利润均超出市场此前的普遍预期。"
        self.e.rt.emit(self.sid, "tool_result", {"call_id": "w1", "ok": True, "content": page})
        egress.check_outgoing(self.e.rt, self.sid, page[10:50], "搜索词")


class ChatPlatforms(Case):
    def test_outside_platforms_do_not_start(self):
        from agent.gateway import platforms
        e = self.env([], gateway={"enabled": True, "platforms": {
            "telegram": {"enabled": True, "token": "t"}, "feishu": {"enabled": True, "app_id": "a", "app_secret": "s", "domain": "http://feishu.corp"}}})
        gw = e.rt.gateway
        self.assertTrue(gw.outside("telegram", platforms.Telegram, gw.platform_conf("telegram")))
        self.assertEqual(gw.outside("feishu", platforms.Feishu, gw.platform_conf("feishu")), "")       # 自己部署在内网的照常
        self.assertTrue(gw.outside("dingtalk", platforms.DingTalk, {}))
        e.cfg.update({"privacy": {"allow_chat_platforms": True}})
        self.assertEqual(gw.outside("telegram", platforms.Telegram, gw.platform_conf("telegram")), "")

    def test_every_real_platform_says_where_it_sends(self):
        from agent.gateway import platforms
        for name, cls in platforms.ADAPTERS.items():
            self.assertTrue(cls.api_base({}).startswith("https://"), name)


class Settings(ApiCase):
    def test_get_and_set(self):
        code, r = self.req("GET", "/api/settings")
        self.assertEqual(code, 200)
        self.assertIs(r["config"]["privacy"]["keep_inside"], True)
        self.assertEqual(r["privacy"]["outside_models"], [])
        code, r = self.req("POST", "/api/settings", {"privacy": {"inside_hosts": ["OA.Example.com", "*.example-corp.com", "https://crm.example.com/login", "oa.example.com", ""]}})
        self.assertEqual(code, 200, r)
        self.assertEqual(self.e.cfg.get("privacy", "inside_hosts"), ["oa.example.com", "*.example-corp.com", "crm.example.com"])
        self.assertIs(self.e.cfg.get("privacy", "keep_inside"), True)                         # 没提到的不动
        for bad in ({"inside_hosts": ["不是网址"]}, {"inside_hosts": ["*"]}, {"inside_hosts": ["com"]}, {"inside_hosts": "a.com"},
                    {"keep_inside": "no"}, {"allow_chat_platforms": True}, {"inside_hosts": ["a.com"] * 51}):
            code, r = self.req("POST", "/api/settings", {"privacy": bad})
            self.assertEqual(code, 400, bad)
        code, r = self.req("POST", "/api/settings", {"privacy": {"keep_inside": False}})
        self.assertEqual(code, 200)
        self.assertIs(self.e.cfg.get("privacy", "keep_inside"), False)

    def test_outside_models_are_listed(self):
        self.e.cfg.update({"endpoints": [{"name": "外面的模型", "base_url": OUT, "model": "m"}, {"name": "里面的", "base_url": IN, "model": "m"}]})
        code, r = self.req("GET", "/api/settings")
        self.assertEqual(r["privacy"]["outside_models"], ["外面的模型"])


if __name__ == "__main__":
    unittest.main()
