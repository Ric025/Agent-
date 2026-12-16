"""真实应用 UI 和 HTTP 断流，两套内核执行 Word 追加、Excel 重算，使用合成材料与本地替身。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from fake_openai import FakeOpenAI
from helpers import HAS_LG, LG_SKIP
from realmodel import native_office as office


@unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
class OfficeRestartUI(unittest.TestCase):
    def exercise(self, kernel, *, replay=False):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要 Chromium")
        fake = FakeOpenAI("本机模拟")
        self.addCleanup(fake.close)
        seed = 185
        data = office.sample(seed)
        total = data["total"]
        steps = [
            ("desktop_excel", {"action": "write", "source": office.SOURCE_X, "path": office.COPY_X,
                               "sheet": "核算", "address": "B3", "rows": [[data["new"]]]}),
            ("desktop_excel", {"action": "read", "path": office.COPY_X, "sheet": "核算", "address": "A1:B4"}),
            ("desktop_word", {"action": "append", "source": office.SOURCE_W, "path": office.COPY_W,
                              "text": "合计 %d 件" % total}),
            ("desktop_word", {"action": "read", "path": office.COPY_W})]
        if replay:
            # 首次写入已落盘、回执待补。重启后模型换调用号，省略来源和首表，改用区域写法再写一次。
            steps.insert(2, ("desktop_excel", {"action": "write", "path": office.COPY_X,
                                                "address": "b3:b3", "rows": [[float(data["new"])]]}))
            steps.insert(-1, ("desktop_word", {"action": "append", "path": office.COPY_W,
                                               "text": "合计 %d 件" % total}))

        def answer(body):
            if not body.get("stream"):
                return FakeOpenAI.answer(fake, body)
            messages = body["messages"]
            last = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            for marker in ("收到甲", "收到乙"):
                if marker in str(last):
                    return 200, {"role": "assistant", "content": marker}
            n = sum(m["role"] == "tool" for m in messages)
            if n < len(steps):
                name, params = steps[n]
                return 200, {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "office-%d" % n, "type": "function", "function": {
                        "name": name, "arguments": json.dumps(params, ensure_ascii=False)}}]}
            return 200, {"role": "assistant", "content": "合计 %d 件，编号 %s。" % (total, data["code"])}
        fake.answer = answer
        with tempfile.TemporaryDirectory() as temp:
            result = office.run(fake.endpoint(kind="openai"), {"retries": 0, "caps": {"tools": True}},
                                kernel, seed, Path(temp), simulated=True, restart=True, cut_stream=True, timeout=80)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["native_mode"], "object-model-double")
        self.assertEqual(result["backend_calls"], 4)
        self.assertTrue(result["checks"]["queue_once_fifo"])
        self.assertTrue(result["checks"]["reconnected"])
        self.assertTrue(result["checks"]["same_session"])
        self.assertTrue(result["checks"]["verified_without_replay"])
        self.assertEqual([a["action"] for a in result["saved_writes"]], ["write", "append"])
        self.assertEqual([a["recovered"] for a in result["saved_writes"]], [True, False])
        self.assertTrue(all(a["requested_change"] and a["source_copy"] for a in result["saved_writes"]))
        self.assertTrue(result["checks"]["no_queued_actions"])
        if replay:
            self.assertEqual(len(result["errors"]), 2)
            self.assertTrue(all("阻止重复" in text for text in result["errors"]))
            self.assertEqual([(t, a) for t, a, state in result["tools"] if state == "failed"],
                             [("desktop_excel", "write"), ("desktop_word", "append")])

    def test_restart_and_short_disconnect_builtin(self):
        self.exercise("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_restart_and_short_disconnect_graph(self):
        self.exercise("langgraph")

    def test_replayed_writes_after_recovering_the_original_receipt(self):
        for kernel in (["builtin", "langgraph"] if HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                self.exercise(kernel, replay=True)


class Verification(unittest.TestCase):
    def test_only_the_requested_cell_in_the_right_sheet_counts_as_a_readback(self):
        record = {"verified": True, "sheet": "核算", "address": "A3:C4",
                  "formulas": {"B4": "=SUM(B2:B3)"}, "values": [[93, 34, 0], ["总计", 95, 0]]}
        self.assertFalse(office._exact_total(record, 93))
        self.assertTrue(office._exact_total(record, 95))
        self.assertFalse(office._exact_total(dict(record, sheet="其他"), 95))
        self.assertFalse(office._exact_total(dict(record, errors={"B4": "#N/A"}), 95))
        self.assertFalse(office._exact_total(dict(record, address="A3:C3"), 95))
        self.assertFalse(office._exact_total(dict(record, values=[[95]]), 95))
