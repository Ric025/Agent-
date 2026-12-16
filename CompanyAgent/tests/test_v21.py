"""版本 21 的几样小东西：用量统计、对所有对话的要求、换模型、连接器的设置校验。"""
from __future__ import annotations
import unittest

from helpers import Case, ApiCase
from agent import context


class Usage(Case):
    def test_summary_attempts_and_child_calls_are_charged_once(self):
        e = self.env([], mode="full")
        store = e.rt.store
        sid = store.add_session(e.ws["id"])["id"]
        child = store.add_session(e.ws["id"], kind="sub", parent_id=sid)["id"]
        store.add_event(sid, "assistant_message", {"auto_groups": [["f"]], "tool_calls": []})
        store.add_event(child, "assistant_message", {"auto_read": True})
        store.add_event(child, "summary", {"method": "page_ledger", "text": "只在本地整理", "attempts": 0})
        store.add_event(child, "summary", {"method": "model", "text": "已交接", "attempts": 2,
                         "usage": {"prompt_tokens": 5100, "completion_tokens": 1960}})
        store.add_event(child, "assistant_message", {"content": "子代理答复", "usage": {"prompt_tokens": 88}})
        store.add_event(child, "image_observation", {"usage": {"prompt_tokens": 72, "completion_tokens": 12}})
        store.add_event(sid, "assistant_message", {"content": "总结", "usage": {"completion_tokens": 20}})
        usage = e.rt.session_status(sid)["usage"]
        self.assertEqual(usage["session"], {"calls": 1, "prompt": 0, "completion": 20})
        self.assertEqual(usage["children"], {"calls": 4, "prompt": 5260, "completion": 1972})
        other = store.add_session(e.ws["id"])["id"]
        store.copy_events(sid, other, store.last_seq()+1, {"assistant_message"})
        self.assertEqual(store.usage(sid=other)["calls"], 0)
        self.assertEqual(store.usage(since_ts=0), {"calls": 5, "prompt": 5260, "completion": 1992})

    def test_usage_numbers(self):
        e = self.env([{"content": "答一"}, {"content": "答二"}], mode="full")
        sid = e.start("问一")
        self.assertTrue(e.wait_status(sid, "done", timeout=15))
        rt = e.rt
        rt.emit(sid, "assistant_message", {"content": "带用量的", "tool_calls": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 34}})
        rt.emit(sid, "assistant_message", {"content": "乱的用量", "tool_calls": [], "usage": {"prompt_tokens": "x", "completion_tokens": None}})
        u = rt.store.usage(sid=sid)
        self.assertEqual(u["calls"], 3)
        self.assertGreaterEqual(u["prompt"], 1200)
        self.assertGreaterEqual(u["completion"], 34)
        st = rt.session_status(sid)
        self.assertEqual(st["usage"]["session"], u)
        self.assertGreaterEqual(st["usage"]["today"]["calls"], 3)
        self.assertEqual(rt.store.usage(since_ts=9999999999)["calls"], 0)
        other = e.start("另一个对话")
        self.assertTrue(e.wait_status(other, "done", timeout=15))
        self.assertEqual(rt.store.usage(sid=sid)["calls"], 3)                 # 别的对话不算进来
        self.assertEqual(rt.store.usage(since_ts=0)["calls"], 4)


class Instructions(ApiCase):
    def prompt(self):
        ws = self.e.rt.store.workspace(self.e.ws["id"])
        return context.system_prompt(self.e.rt, ws) if hasattr(context, "system_prompt") else ""

    def test_global_instructions(self):
        st, r = self.req("POST", "/api/settings", {"instructions": "  回答简短一点。\r\n金额一律用加元。  "})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.e.cfg.get("instructions"), "回答简短一点。\n金额一律用加元。")
        st, r = self.req("GET", "/api/settings")
        self.assertEqual(r["config"]["instructions"], "回答简短一点。\n金额一律用加元。")
        # 新的一轮：系统提示里有这段话，而且在"必须遵守"之后
        sid = self.e.start("你好")
        self.assertTrue(self.e.wait_status(sid, "done", timeout=15))
        sys_text = self.e.mock.calls[-1][0]["content"]
        self.assertIn("# 用户对你的要求", sys_text)
        self.assertIn("金额一律用加元", sys_text)
        self.assertLess(sys_text.index("必须遵守"), sys_text.index("# 用户对你的要求"))
        st, r = self.req("POST", "/api/settings", {"instructions": "x" * 2001})
        self.assertEqual(st, 400)
        st, r = self.req("POST", "/api/settings", {"instructions": 5})
        self.assertEqual(st, 400)
        st, r = self.req("POST", "/api/settings", {"instructions": ""})
        self.assertEqual(st, 200)
        sid = self.e.start("再来")
        self.assertTrue(self.e.wait_status(sid, "done", timeout=15))
        self.assertNotIn("# 用户对你的要求", self.e.mock.calls[-1][0]["content"])
        from agent import shared
        self.assertEqual(shared._check_leaf(self.e.cfg, "defaults", ("instructions",), " 用中文回答 "), [(("instructions",), "用中文回答")])
        with self.assertRaises(shared.BadInput):
            shared._check_leaf(self.e.cfg, "defaults", ("instructions",), "x" * 3000)


class Model(ApiCase):
    def test_switch_model(self):
        eps = [{"name": "甲机", "base_url": "http://127.0.0.1:1/v1", "model": "qwen-a", "api_key": "k1", "internal": True},
               {"name": "乙机", "base_url": "http://127.0.0.1:2/v1", "model": "qwen-b", "api_key": "k2", "internal": True}]
        self.e.cfg.update({"endpoints": eps})
        st, r = self.req("POST", "/api/model", {"name": "乙机"})
        self.assertEqual(st, 200, r)
        self.assertEqual(r["current"], {"name": "乙机", "model": "qwen-b"})
        self.assertEqual([x["name"] for x in r["endpoints"]], ["乙机", "甲机"])
        now = self.e.cfg.get("endpoints")
        self.assertEqual([(x["name"], x["api_key"]) for x in now], [("乙机", "k2"), ("甲机", "k1")])      # 钥匙原样带着
        st, r = self.req("POST", "/api/model", {"name": "QWEN-A"})                                       # 按模型名也行，不分大小写
        self.assertEqual((st, r["current"]["name"]), (200, "甲机"))
        st, r = self.req("POST", "/api/model", {"name": "甲机"})                                          # 已经是它：不动
        self.assertEqual(st, 200)
        st, r = self.req("POST", "/api/model", {"name": "机"})
        self.assertEqual(st, 400)
        self.assertIn("写全一点", r["error"])
        st, r = self.req("POST", "/api/model", {"name": "没有这个"})
        self.assertEqual(st, 404)
        self.assertIn("甲机、乙机", r["error"])
        st, r = self.req("POST", "/api/model", {})
        self.assertEqual(st, 400)


class Connectors(ApiCase):
    def test_settings_check(self):
        for bad in ({"a": {}}, {"a": {"url": "ftp://x"}}, {"a": "x"}, {"a": {"url": "https://x.example/mcp", "headers": {"k": 1}}}):
            st, r = self.req("POST", "/api/settings", {"mcp_servers": bad})
            self.assertEqual(st, 400, bad)
        st, r = self.req("POST", "/api/settings", {"mcp_servers": {"crm": {"url": "https://x.example/mcp", "headers": {"Authorization": "Bearer t"}},
                                                                   "local": {"command": ["python3", "srv.py"]}}})
        self.assertEqual(st, 200, r)


if __name__ == "__main__":
    unittest.main()
