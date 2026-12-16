"""扫描图片按实际帧选页。真实 Pillow 读写样本，模拟内网推理和识别，不在原件上生成副本。"""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from unittest.mock import patch

from agent import filecontext, ocr
from agent.loop import Runner
from agent.tools import REGISTRY, ToolError
from test_doctext import FakeOCR, NEED_LG, NEED_PIL, OcrCase, SEEN, image_parts, tc


def fixture(path, pages=5):
    from PIL import Image
    frames = [Image.new("RGB", (65, 40), (n * 40, 10, 50)) for n in range(1, pages + 1)]
    frames[0].save(path, save_all=True, append_images=frames[1:])
    return path.read_bytes(), path.stat().st_mtime_ns


def red(url):
    from PIL import Image
    with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as im:
        return im.convert("RGB").getpixel((10, 10))[0]


@NEED_PIL
class ImagePages(OcrCase):
    name = "五联单.tiff"

    def reader(self, name, pages=5, vision=True):
        e = self.env([], mode="full", model={"caps": {"vision": vision}, "context_window": 32768})
        sid = e.new_session()
        ctx = Runner(e.rt, sid, e.mock).ctx
        fixture(Path(e.root, name), pages)
        return lambda suffix="": REGISTRY["read_file"].handler(ctx, path=name + suffix)

    def test_no_synthetic_second_page_on_single_frame(self):
        read = self.reader("登记.tif", 1)
        info = json.loads(read())
        self.assertEqual((info["pages"], info["view_pages"]), (1, [1]))
        self.assertIn("只有 1 页", info["note"])
        self.assertNotIn("next_path", info)
        for selector in ("#2", "#0", "#图2"):
            with self.assertRaisesRegex(ToolError, "共 1 页"):
                read(selector)

    def test_limit_keeps_requested_range_including_deferred_requests(self):
        read = self.reader("动图.gif")
        with patch("agent.tools.fs._view_count", return_value=0):
            result = read("#3-4")
            self.assertEqual(result["visual_pending"], "动图.gif#3-4")
            self.assertNotIn("view_pages", result)
        with patch("agent.tools.fs._view_count", return_value=1):
            result = read("#3-4")
            self.assertEqual(json.loads(result)["next_path"], "动图.gif#4")
            self.assertAlmostEqual(red(result.image), 120, delta=3)
            self.assertNotIn("next_path", json.loads(read("#4")))
            self.assertEqual(json.loads(read("#图5"))["view_pages"], [5])

    def test_text_only_fallback_recognizes_the_selected_page(self):
        read = self.reader(self.name, vision=False)
        engine = FakeOCR()
        ocr.reset(engine)
        with patch.object(ocr, "recognize", wraps=ocr.recognize) as recognize:
            first, third, again = read(), read("#3"), read("#3")
            self.assertEqual(first["next_path"], self.name + "#2-5")
            self.assertEqual(third["text"].strip(), SEEN)
            self.assertEqual(third["page"], 3)
            self.assertEqual(again, third)
            self.assertEqual(engine.calls, 2)
            self.assertEqual([c.args[0].getpixel((10, 10))[0] for c in recognize.call_args_list], [40, 120])

    def run_pages(self, factory, skip_middle=False):
        paths = [self.name, self.name + "#3-5", self.name + "#5"]
        if skip_middle:
            del paths[1]
        calls = [tc(("read_file", {"path": path})) for path in paths]
        e = factory(calls + [{"content": "全文全部读完"}], mode="full",
                    model={"caps": {"vision": True}, "context_window": 32768})
        engine = FakeOCR()
        ocr.reset(engine)
        path = Path(e.root, self.name)
        original = fixture(path)
        before = set(path.parent.iterdir())
        sid = e.new_session()
        e.rt.send_message(sid, "逐页读完整份扫描单，说明是否全部读完", files=[self.name])
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(engine.calls, 0)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), original)
        self.assertEqual(set(path.parent.iterdir()), before)
        store = e.rt.store
        check = filecontext.coverage_notice(store, sid, store.last_seq() + 1, "全部读完")
        if skip_middle:
            self.assertIn(self.name, str(check))
            return
        self.assertIsNone(check)
        results = [json.loads(x["content"]) for x in e.results(sid)]
        self.assertEqual([d["view_pages"] for d in results], [[1, 2], [3, 4], [5]])
        self.assertEqual([d.get("next_path") for d in results], paths[1:] + [None])
        seen = {}
        for call in e.mock.calls:
            messages = call["messages"] if isinstance(call, dict) else call
            for label, url in image_parts(messages):
                seen.setdefault(url, label)
        self.assertEqual(len(seen), 5)
        for n, (url, label) in enumerate(seen.items(), 1):
            self.assertAlmostEqual(red(url), n * 40, delta=3)
            self.assertIn(str(n), label)

    def test_builtin_all_frames(self):
        self.run_pages(self.env)

    @NEED_LG
    def test_langgraph_all_frames(self):
        self.run_pages(self.lg_env)

    def test_missing_middle_never_counts_as_complete(self):
        self.run_pages(self.env, skip_middle=True)
