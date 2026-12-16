"""分批读图必须逐张交付，不能让未知端点接收缓存的请求。"""
import json
import unittest
from unittest.mock import patch

from agent import egress, llm
from helpers import Case


class Target(Case):
    def setUp(self):
        super().setUp()
        self.target = {"base_url": "http://127.0.0.1:9999/v1", "name": "测试模型",
                       "model": "m", "api_key": "synthetic", "internal": True}
        self.e = self.env([], endpoints=[self.target])

    def test_live_policy_and_endpoint_identity_before_retry(self):
        cfg = self.e.cfg
        self.assertTrue(egress.current_endpoint(dict(self.target, name="新别名"), cfg))
        for k, value in (("model", "new"), ("api_key", "changed"), ("internal", False),
                         ("kind", "gateway"), ("base_url", "http://127.0.0.1:8888/v1")):
            self.assertFalse(egress.current_endpoint(dict(self.target, **{k: value}), cfg), k)
        with patch.object(egress, "endpoint_allowed", return_value=False):
            self.assertFalse(egress.current_endpoint(self.target, cfg))

    def test_removal_while_in_retry_blocks_the_second_post(self):
        cfg = self.e.cfg
        client = llm.OpenAIClient(cfg)
        old = dict(self.target)
        out = []
        def send(req, **kw):
            out.append(json.loads(req.data))
            cfg.update({"endpoints": []})
            raise OSError("故障注入")
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = send
            with self.assertRaises(llm.LLMError):
                client._chat_pool([old], [{"role": "user", "content": "合成信息"}], None, None, None, 256, 0)
        self.assertEqual(len(out), 1)
