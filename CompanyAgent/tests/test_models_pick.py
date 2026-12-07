"""/模型 能选模型、设置里读模型列表（版本 23，docs/实施说明.md 第 37 节）。"""
from __future__ import annotations
import unittest

from helpers import ApiCase
from fake_openai import FakeOpenAI
from agent import server


class Pick(ApiCase):
    def setUp(self):
        super().setUp()
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()
        super().tearDown()

    def fake(self, *a, **kw):
        s = FakeOpenAI(*a, **kw)
        self.servers.append(s)
        return s

    def test_lists_what_each_service_has(self):
        a = self.fake("甲机", model="qwen-a")
        a.extra_models = ["qwen-big", "qwen-vision"]
        b = self.fake("乙机", model="glm-x")
        dead = {"name": "关着的", "base_url": "http://127.0.0.1:9/v1", "model": "m", "api_key": "", "internal": True}
        self.e.cfg.update({"endpoints": [a.endpoint(api_key="sk-secret-12345678"), b.endpoint(), dead]})
        st, r = self.req("GET", "/api/models")
        self.assertEqual(st, 200, r)
        self.assertFalse(r["locked"])
        s0, s1, s2 = r["services"]
        self.assertEqual((s0["name"], s0["model"], s0["alive"], s0["models"]), ("甲机", "qwen-a", True, ["qwen-a", "qwen-big", "qwen-vision"]))
        self.assertEqual((s1["name"], s1["models"]), ("乙机", ["glm-x"]))
        self.assertEqual((s2["alive"], s2["models"]), (False, []))
        self.assertIn("连不上", s2["note"])
        self.assertNotIn("sk-secret", str(r))                 # 密钥不往界面送

    def test_pick_a_model_on_a_service(self):
        a = self.fake("甲机", model="qwen-a")
        a.extra_models = ["qwen-big"]
        b = self.fake("乙机", model="glm-x")
        self.e.cfg.update({"endpoints": [a.endpoint(api_key="k1", context_window=8192), b.endpoint(api_key="k2")]})
        # 同一个服务上换一个模型：模型名换掉，仍然排第一；给原来那个模型手写的上下文大小不带过去
        st, r = self.req("POST", "/api/model", {"service": 0, "model": "qwen-big"})
        self.assertEqual(st, 200, r)
        self.assertEqual(r["current"], {"name": "甲机", "model": "qwen-big"})
        eps = self.e.cfg.get("endpoints")
        self.assertEqual([(x["name"], x["model"], x["api_key"]) for x in eps], [("甲机", "qwen-big", "k1"), ("乙机", "glm-x", "k2")])
        self.assertNotIn("context_window", eps[0])
        # 换到另一个服务：它排到最前面，密钥跟着走
        st, r = self.req("POST", "/api/model", {"service": "乙机", "model": "glm-x"})
        self.assertEqual((st, r["current"]), (200, {"name": "乙机", "model": "glm-x"}))
        self.assertEqual([(x["name"], x["api_key"]) for x in self.e.cfg.get("endpoints")], [("乙机", "k2"), ("甲机", "k1")])
        # 已经是它：不动
        st, r = self.req("POST", "/api/model", {"service": 0, "model": "glm-x"})
        self.assertEqual(st, 200)
        for bad, code in (({"service": 9, "model": "x"}, 404), ({"service": "没有", "model": "x"}, 404), ({"service": 0, "model": ""}, 400)):
            st, r = self.req("POST", "/api/model", bad)
            self.assertEqual(st, code, bad)

    def test_locked_by_company(self):
        a = self.fake("甲机", model="qwen-a")
        self.e.cfg.update({"endpoints": [a.endpoint()]})
        orig = server._endpoints_locked
        server._endpoints_locked = lambda rt: True
        try:
            st, r = self.req("GET", "/api/models")
            self.assertTrue(r["locked"])
            st, r = self.req("POST", "/api/model", {"service": 0, "model": "别的"})
            self.assertEqual(st, 409)
            self.assertIn("公司统一配置", r["error"])
        finally:
            server._endpoints_locked = orig
        self.assertEqual(self.e.cfg.get("endpoints")[0]["model"], "qwen-a")

    def test_read_list_before_saving(self):
        a = self.fake("新服务", model="m1")
        a.extra_models = ["m2"]
        st, r = self.req("POST", "/api/models/list", {"base_url": a.base_url, "api_key": "", "internal": True})
        self.assertEqual((st, r["ok"], r["models"]), (200, True, ["m1", "m2"]))
        st, r = self.req("POST", "/api/models/list", {"base_url": "http://127.0.0.1:9/v1"})
        self.assertEqual((st, r["ok"], r["models"]), (200, False, []))
        self.assertIn("连不上", r["note"])
        for bad in ("", "ftp://x/v1", "127.0.0.1:8000/v1"):
            st, r = self.req("POST", "/api/models/list", {"base_url": bad})
            self.assertEqual(st, 400, bad)
        # 界面回传的是打了码的密钥：用已经存着的那个去问
        self.e.cfg.update({"endpoints": [a.endpoint(api_key="sk-real-key-123456")]})
        a.seen_auth = []
        st, r = self.req("POST", "/api/models/list", {"base_url": a.base_url, "name": "新服务", "api_key": server.mask_key("sk-real-key-123456")})
        self.assertEqual((st, r["ok"]), (200, True))
        self.assertEqual(a.seen_auth[-1], "Bearer sk-real-key-123456")


if __name__ == "__main__":
    unittest.main()
