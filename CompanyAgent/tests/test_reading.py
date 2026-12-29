"""多文件任务回归。用真 PDF 和图片、可计数的本机识别器、脚本模型，分别走两个内核。"""
from __future__ import annotations

import base64
import io
import json
import os
import unittest
from unittest.mock import patch

from agent import capability, context, doctext, ocr, reading
from agent.loop import Runner
from agent.tools import REGISTRY
from test_doctext import FakeOCR, NEED_LG, NEED_PIL, NEED_RENDER, OcrCase, SEEN, image_parts, png, tc
from test_kb import make_pdf


class Scan(OcrCase):
    def prepare(self, pages, vision=False, text=SEEN):
        self.e = self.env([], model={"caps": {"vision": vision}, "context_window": 32768})
        self.ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        self.path = os.path.join(self.e.root, "扫描.pdf")
        make_pdf(self.path, pages)
        self.engine = FakeOCR(text)
        ocr.reset(self.engine)

    def read(self, suffix="", **kw):
        r = REGISTRY["read_file"].handler(self.ctx, path="扫描.pdf" + suffix, **kw)
        return (json.loads(str(r)), r.images) if hasattr(r, "images") else (r, [])

    @NEED_RENDER
    def test_text_only_selected_scans_use_local_ocr_and_cache(self):
        self.prepare([[], [], ["Payment due within thirty days."], []])
        doc, images = self.read("#2-3")
        self.assertFalse(images)
        self.assertIn(SEEN, doc["text"])
        self.assertIn("Payment due", doc["text"])
        self.assertIn("识别", doc["note"])
        self.assertEqual(self.read("#2")[0]["text"], SEEN)
        self.assertEqual(self.engine.calls, 1)

    @NEED_RENDER
    def test_empty_ocr_or_short_watermark_still_shows_scans(self):
        self.prepare([[], ["draft"]], True, text="")
        doc, images = self.read()
        self.assertEqual(len(images), 2)
        self.assertIn("draft", doc["text"])
        self.assertIn("1–2", doc["note"])
        self.assertNotIn("读不出来", doc["note"])

    def test_no_engine_explicit_pages_explain_gaps(self):
        self.prepare([[], ["A paragraph with many words."]])
        ocr.disable()
        doc, _ = self.read("#1-2")
        self.assertIn("第 1 页", doc["note"])
        self.assertIn("识别", doc["note"])
        self.assertIn("paragraph", doc["text"])

    @NEED_PIL
    def test_concurrent_ocr_deduplicates_and_replaced_image_is_rechecked(self):
        from concurrent.futures import ThreadPoolExecutor
        self.prepare([[]])
        path = os.path.join(self.e.root, "票据.png")
        with open(path, "wb") as f:
            f.write(png())
        stamp = os.stat(path)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(ocr.image_text, [path] * 12))
        self.assertEqual(results, [SEEN] * 12)
        self.assertEqual(self.engine.calls, 1)
        self.engine.text = "新版票据"
        # 原子替换，保持同一大小和修改时间。
        with open(path + ".tmp", "wb") as f:
            f.write(png())
        os.utime(path + ".tmp", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        os.replace(path + ".tmp", path)
        self.assertEqual(ocr.image_text(path), "新版票据")
        self.assertEqual(self.engine.calls, 2)

    @NEED_RENDER
    def test_visual_tasks_do_not_start_ocr_on_the_side(self):
        self.prepare([[], ["draft"], ["The original document has a readable text layer."]], True)
        with open(os.path.join(self.e.root, "图.png"), "wb") as f:
            f.write(png())
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "描述这张图和这份 PDF 的版面"})
        pic = REGISTRY["read_file"].handler(self.ctx, path="图.png")
        self.assertTrue(pic.images)
        doc, images = self.read()
        self.assertEqual(len(images), 2)
        self.assertIn("text layer", doc["text"])
        self.assertEqual(self.read("#1")[1], images[:1])
        self.assertEqual(self.engine.calls, 0)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "逐项提取金额和票据编号"})
        self.assertTrue(REGISTRY["read_file"].handler(self.ctx, path="图.png").images)
        self.assertTrue(self.read("#2")[1])
        self.assertEqual(self.engine.calls, 0)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "直接读图片，不要再问我要不要 OCR 了"})
        self.assertTrue(self.read("#2")[1])
        self.assertEqual(self.engine.calls, 0)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "请使用本机 OCR 再核对一遍"})
        self.assertIn(SEEN, json.loads(REGISTRY["read_file"].handler(self.ctx, path="图.png"))["text"])
        self.assertIn(SEEN, self.read("#2")[0]["text"])
        self.assertEqual(self.engine.calls, 2)

    @NEED_RENDER
    def test_explicit_no_ocr_even_when_asking_for_numbers(self):
        self.prepare([[], []], True)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "核对金额，只看原图，不要用 OCR"})
        self.assertEqual(len(self.read("#1-2")[1]), 2)
        self.assertEqual(self.engine.calls, 0)

    @NEED_RENDER
    def test_no_ocr_steer_survives_unrelated_followup(self):
        self.prepare([[], []], True)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "请使用本机 OCR 转录"})
        self.e.rt.emit(self.ctx.sid, "steer", {"text": "改为直接看原图，不要用 OCR"})
        self.e.rt.emit(self.ctx.sid, "steer", {"text": "请把编号单独列出来"})
        self.assertEqual(len(self.read("#1-2")[1]), 2)
        self.assertEqual(self.engine.calls, 0)

    @NEED_RENDER
    def test_disabled_in_settings_even_when_explicitly_requested(self):
        self.prepare([[], []], True)
        self.e.cfg.update({"model": {"local_ocr": False}})
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "请用本机 OCR 复核每一个编号"})
        self.assertEqual(len(self.read("#1-2")[1]), 2)
        self.assertEqual(self.engine.calls, 0)

    @NEED_RENDER
    def test_large_scan_visual_only_has_every_page_without_ocr(self):
        self.prepare([[] for _ in range(15)], True)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "逐页提取所有编号和金额"})
        seen, offset = [], 0
        for _ in range(16):
            data, images = self.read(offset=offset)
            self.assertEqual(len(data["view_pages"]), len(images))
            seen.extend(data["view_pages"])
            if not data["truncated"]:
                break
            self.assertGreater(data["next_offset"], offset)
            offset = data["next_offset"]
        self.assertEqual(seen, list(range(1, 16)))
        self.assertEqual(self.engine.calls, 0)

    @NEED_RENDER
    def test_large_scan_in_bounded_steps_without_missing_pages(self):
        self.prepare([[] for i in range(11)], True)
        self.e.rt.emit(self.ctx.sid, "user_message", {"text": "用 OCR 核对所有扫描页"})
        merged, offset, count = "", 0, 0
        while True:
            doc, images = self.read(offset=offset)
            if not count:
                self.assertLessEqual(self.engine.calls, 2)
            count += len(images)
            merged += doc["text"]
            if not doc["truncated"]:
                break
            self.assertGreater(doc["next_offset"], offset)
            self.assertEqual(doc["next_offset"], len(merged))
            offset = doc["next_offset"]
        self.assertEqual(merged, doctext.read(self.path).text)
        self.assertEqual(count, 11)
        self.assertEqual(self.engine.calls, 11)

    def test_blank_pages_do_not_stall_offset(self):
        self.prepare([[] for i in range(70)])
        ocr.disable()
        chunk, _ = self.read(offset=201, max_chars=200)
        self.assertEqual(chunk["text"], doctext.read(self.path).text[201:401])
        self.assertEqual(chunk["next_offset"], 401)

    def test_explicit_range_continues_without_dropping_the_middle(self):
        self.prepare([["a " * 240], ["b " * 240]])
        text, offset = "", 0
        while True:
            chunk, _ = self.read("#1-2", max_chars=200, offset=offset)
            text += chunk["text"]
            if not chunk.get("truncated"):
                break
            self.assertGreater(chunk["next_offset"], offset)
            offset = chunk["next_offset"]
        self.assertEqual(text, doctext.read(self.path).text)

    def test_large_explicit_range_keeps_its_end(self):
        self.prepare([["Report page %d has well over 20 characters." % n] for n in range(1, 65)])
        path = "#1-63"
        pages = []
        for _ in range(5):
            out, _ = self.read(path)
            pages += [int(n) for n in doctext.PAGE_MARK.findall(out["text"])]
            if "next_path" not in out:
                break
            path = out["next_path"].removeprefix("扫描.pdf")
        self.assertEqual(pages, list(range(1, 64)))

    def test_stream_large_windows_text_with_offsets(self):
        self.prepare([[]])
        body = "大批票据，编号0001\r\n" * 90000 + "文件尾"
        for enc in ("utf-8-sig", "utf-16", "gb18030"):
            with self.subTest(enc=enc):
                with open(os.path.join(self.e.root, "历史.log"), "wb") as f:
                    f.write(body.encode(enc))
                read = REGISTRY["read_file"].handler
                with patch("agent.doctext._decode", side_effect=AssertionError("不应全量解码")):
                    for offset in (21, 524286, len(body) - 201):
                        out = read(self.ctx, path="历史.log", offset=offset, max_chars=205)
                        self.assertEqual(out["text"], body[offset:offset + 205])
                        if offset + 205 >= len(body):
                            self.assertEqual(out["total_chars"], len(body))
                            self.assertFalse(out["truncated"])
                        else:
                            self.assertEqual(out["next_offset"], offset + 205)

    @NEED_PIL
    def test_only_read_selected_office_images(self):
        import docx
        self.prepare([[]])
        d = docx.Document()
        for i in range(6):
            d.add_picture(io.BytesIO(png(color=(i * 40, 0, 255))))
        d.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0].add_run().add_picture(io.BytesIO(png()))
        name = "原始资料.docx"
        d.save(os.path.join(self.e.root, name))
        read = REGISTRY["read_file"].handler
        out = read(self.ctx, path=name + "#图2")
        self.assertEqual(self.engine.calls, 1)
        self.assertIn(SEEN, out["text"])
        self.assertEqual(out["pictures"], 7)
        self.assertIn(SEEN, read(self.ctx, path=name + "#图7")["text"])
        self.assertEqual(self.engine.calls, 2)
        self.assertIn(SEEN, read(self.ctx, path=name + "#图2")["text"])
        self.assertEqual(self.engine.calls, 2)
        with patch("agent.tools.fs._sees", return_value=True), patch("agent.tools.fs._view_count", return_value=2):
            result = read(self.ctx, path=name)
            self.assertEqual(len(result.images), 2)
            self.assertEqual(json.loads(result)["next_path"], name + "#图3-7")
            out = read(self.ctx, path=name + "#图3-7")
            self.assertEqual(json.loads(out)["next_path"], name + "#图5-7")
            self.assertEqual(self.engine.calls, 2)


@NEED_PIL
class SeveralImages(OcrCase):
    def check_streaming_batch(self, kernel):
        from fake_openai import FakeOpenAI
        from test_capability import RealEnv
        service = FakeOpenAI("内网测试", model="vision", vision=True)
        self.addCleanup(service.close)
        e = RealEnv([service.endpoint()], kernel=kernel, model={"timeout": 10, "retries": 0})
        self.addCleanup(e.close)
        names = ["票据 %d.png" % i for i in range(3)]
        for i, name in enumerate(names):
            with open(os.path.join(e.root, name), "wb") as f:
                f.write(png(color=(i * 80, 30, 100)))
        engine = FakeOCR()
        ocr.reset(engine)
        original = service.answer
        replies = [("ask_user", {"question": "需要对图片先做 OCR 吗？"}), ("read_file", {"path": names})]

        def answer(body):
            if body.get("stream") and replies:
                name, args = replies.pop(0)
                return 200, {"role": "assistant", "content": None, "tool_calls": [{
                    "type": "function", "id": "read-demo", "function": {"name": name, "arguments": json.dumps(args)}}]}
            return original(body)

        service.answer = answer
        sid = e.session()
        e.rt.send_message(sid, "查看这三张图片的版面", files=names)
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        requests = service.chats()
        self.assertEqual(len(requests), 3)
        specs = {t["function"]["name"]: t["function"] for t in requests[0]["tools"]}
        path = specs["read_file"]["parameters"]["properties"]["path"]
        self.assertIn("array", path["type"])
        self.assertEqual(path["maxItems"], 20)
        messages = requests[-1]["messages"]
        self.assertFalse(context.validate_messages(messages))
        self.assertEqual(len(image_parts(messages)), 3)
        calls = next(m["tool_calls"] for m in messages if m.get("tool_calls"))
        self.assertEqual([json.loads(c["function"]["arguments"])["path"] for c in calls], names)
        tools = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tools], [c["id"] for c in calls])
        self.assertEqual([json.loads(m["content"])["path"] for m in tools], names)
        self.assertEqual(engine.calls, 0)
        self.assertFalse(e.rt.store.events(sid, types=("question", "answer")))

    def test_streaming_batch_over_http(self):
        self.check_streaming_batch("builtin")

    @NEED_LG
    def test_streaming_batch_over_http_lg(self):
        self.check_streaming_batch("langgraph")

    def check_inline_no_ocr(self, factory):
        engine = FakeOCR()
        ocr.reset(engine)
        e = factory([{"content": "不应该收到识别文字"}], model={"caps": {"vision": False}})
        data = ["data:image/png;base64," + base64.b64encode(png()).decode("ascii")]
        sid = e.new_session()
        e.rt.send_message(sid, "不用 OCR，请直接看原图", data)
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertEqual(engine.calls, 0)
        self.assertFalse(e.mock.calls)
        self.assertIn("不使用", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])
        limited = capability.fit_images([{"role": "user", "content": [
            {"type": "text", "text": "不要用 OCR"}, {"type": "image_url", "image_url": {"url": data[0]}}]}], 0)
        self.assertNotIn(SEEN, str(limited))
        self.assertEqual(engine.calls, 0)

    def test_no_ocr_for_paste_or_image_limit_when_forbidden(self):
        self.check_inline_no_ocr(self.env)

    @NEED_LG
    def test_no_ocr_for_paste_or_image_limit_when_forbidden_lg(self):
        self.check_inline_no_ocr(self.lg_env)

    def test_setting_blocks_blind_fallback_in_both_kernels(self):
        from helpers import HAS_LG
        for factory in ([self.env, self.lg_env] if HAS_LG else [self.env]):
            engine = FakeOCR()
            ocr.reset(engine)
            e = factory([], model={"caps": {"vision": False}, "local_ocr": False})
            sid = e.new_session()
            e.rt.send_message(sid, "读取这张图", ["data:image/png;base64," + base64.b64encode(png()).decode("ascii")])
            self.assertTrue(e.rt.wait_idle(sid, 8))
            self.assertFalse(e.mock.calls)
            self.assertEqual(engine.calls, 0)
            self.assertIn("不使用", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def check_endpoint(self, kernel):
        from fake_openai import FakeOpenAI
        from test_capability import RealEnv
        service = FakeOpenAI("视觉", model="m", vision=True)
        self.addCleanup(service.close)
        service.max_images = 1
        e = RealEnv([service.endpoint()], kernel=kernel, model={"timeout": 10, "retries": 0})
        self.addCleanup(e.close)
        engine = FakeOCR("先前一张的金额 327")
        ocr.reset(engine)
        data = ["data:image/png;base64," + base64.b64encode(png(color=(80 * i, 50, 0))).decode("ascii")
                for i in (1, 2)]
        sid = e.session()
        e.say(sid, "对照两张", images=data)
        self.assertEqual(e.rt.store.session(sid)["status"], "done")
        msgs = service.chats()[-1]["messages"]
        self.assertEqual([x[1] for x in image_parts(msgs)], data[1:])
        self.assertNotIn(engine.text, str(msgs))
        self.assertEqual(engine.calls, 0)
        self.assertIn("未见的图不能当作已看", str(msgs))
        self.assertTrue(capability.get(e.rt).sees())
        self.assertEqual(e.rt.store.events(sid, types=("user_message",))[0]["payload"]["images"], data)

    def test_limit_does_not_trigger_ocr_over_http(self):
        self.check_endpoint("builtin")

    @NEED_LG
    def test_lg_limit_does_not_trigger_ocr_over_http(self):
        self.check_endpoint("langgraph")

    def run_attachments(self, factory):
        e = factory([{"content": "看完了"}], model={"caps": {"vision": True}})
        data = ["data:image/png;base64," + base64.b64encode(png(color=(i * 30, 0, 0))).decode("ascii")
                for i in range(4)]
        sid = e.new_session()
        e.rt.send_message(sid, "比较这四张图", data)
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        last = e.mock.calls[-1]
        parts = image_parts(last["messages"] if isinstance(last, dict) else last)
        self.assertEqual(len(parts), 4)
        self.assertEqual([p[1] for p in parts], data)

    def test_four_attachments_builtin(self):
        self.run_attachments(self.env)

    @NEED_LG
    def test_four_attachments_langgraph(self):
        self.run_attachments(self.lg_env)

    def check_over_budget(self, factory, recognize):
        names = ["票据%02d.png" % i for i in range(20)]
        e = factory([tc(("read_file", {"path": names})), {"content": "核对已返回的部分"}],
                    mode="full", model={"caps": {"vision": True}, "context_window": 32768})
        if recognize:
            ocr.reset(FakeOCR())
        else:
            ocr.disable()
        budget = capability.get(e.rt).batch_images()
        for i, name in enumerate(names):
            with open(os.path.join(e.root, name), "wb") as f:
                f.write(png(color=(i * 10, 10, 20)))
        sid = e.start("核对这批票据")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        self.assertEqual(e.status(sid), "done")
        last = e.mock.calls[-1]
        messages = last["messages"] if isinstance(last, dict) else last
        self.assertEqual(len(image_parts(messages)), budget)
        self.assertFalse(e.events(sid, ("summary",)))
        docs = [json.loads(r["content"]) for r in e.results(sid)]
        self.assertEqual([d["path"] for d in docs], names)
        self.assertTrue(all(d.get("visual_pending") == d["path"] for d in docs[budget:]))
        self.assertTrue(all(SEEN not in d.get("text", "") for d in docs))
        self.assertTrue(all("分批" in d["note"] for d in docs[budget:]))

    def test_twenty_tickets_defer_excess_images_instead_of_ocr(self):
        self.check_over_budget(self.env, True)

    @NEED_LG
    def test_twenty_tickets_retain_exact_unread_paths_even_without_ocr(self):
        self.check_over_budget(self.lg_env, False)

    def run_many(self, factory):
        names = [str(i) + ".png" for i in range(4)]
        e = factory([tc(*[("read_file", {"path": name}) for name in names]), {"content": "看完了"}],
                    model={"caps": {"vision": True}, "context_window": 131072})
        for i, name in enumerate(names):
            with open(os.path.join(e.root, name), "wb") as f:
                f.write(png(color=(40 * i, 10, 20)))
        sid = e.start("对比四张图")
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        msgs = e.mock.calls[-1]
        parts = image_parts(msgs["messages"] if isinstance(msgs, dict) else msgs)
        self.assertEqual(len(parts), 4)
        self.assertEqual([p[1] for p in parts], [r["image"] for r in e.results(sid)])
        self.assertTrue(all(name in parts[0][0] for name in names))

    @NEED_LG
    def test_rebuild_from_ledger_does_not_inject_file_images_twice(self):
        e = self.lg_env([tc(("read_file", {"path": "图.png"})), {"content": "读完"}, {"content": "核对过了"}],
                        model={"caps": {"vision": True}})
        with open(os.path.join(e.root, "图.png"), "wb") as f:
            f.write(png())
        sid = e.start("看图")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        e.rt.lg.reset_thread(sid)
        e.rt.send_message(sid, "复核")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(len(image_parts(e.mock.calls[-1])), 1)
        self.assertFalse(context.validate_messages(e.mock.calls[-1]))

    @NEED_LG
    @NEED_RENDER
    def test_many_pdfs_share_the_view_budget(self):
        paths = ["报告%d.pdf#1-6" % i for i in range(5)]
        e = self.lg_env([tc(("read_file", {"path": paths})), {"content": "先核对首页"}],
                        model={"caps": {"vision": True}, "context_window": 262144})
        for name in paths:
            make_pdf(os.path.join(e.root, name.split("#")[0]), [["Page %d has enough text for this." % n] for n in range(6)])
        sid = e.start("读这些报告")
        self.assertTrue(e.rt.wait_idle(sid, 15))
        self.assertEqual(len(image_parts(e.mock.calls[-1])), 10)
        for r in e.results(sid):
            self.assertEqual(len(r["images"]), 2)
            self.assertIn("#3-6", json.loads(r["content"])["next_path"])

    def test_builtin(self):
        self.run_many(self.env)

    @NEED_LG
    def test_langgraph(self):
        self.run_many(self.lg_env)


class MethodQuestion(OcrCase):
    question = "这份 PDF 是扫描件。需要我先做 OCR 识别文字吗？"
    ask = tc(("ask_user", {"question": question, "options": ["做 OCR", "只看图片"]}))

    @NEED_RENDER
    def test_explicit_direct_vision_does_not_invite_the_ocr_question(self):
        for request in ("核对附件，不要用 OCR", "读图片，不要再问我要不要 OCR 了", "只看原图，核对附件金额"):
            with self.subTest(request=request):
                e = self.env([self.ask, tc(("read_file", {"path": "合同.pdf"})), {"content": "已看图"}],
                             mode="full", model={"caps": {"vision": True}})
                make_pdf(os.path.join(e.root, "合同.pdf"), [[]])
                fake = FakeOCR()
                ocr.reset(fake)
                sid = e.new_session()
                e.rt.send_message(sid, request, files=["合同.pdf"])
                self.assertTrue(e.wait_status(sid, "done", "waiting_input"))
                self.assertEqual(e.status(sid), "done")
                self.assertEqual(len(e.results(sid)), 1)
                self.assertFalse(e.events(sid, ("question", "answer")))
                self.assertEqual(fake.calls, 0)

    @NEED_RENDER
    def check_retry(self, factory, prose=False):
        script = [tc(("read_file", {"path": "合同.pdf#1"})), {"content": "120 万元"}]
        script.insert(1 if prose else 0, {"content": self.question} if prose else self.ask)
        e = factory(script, mode="full", model={"caps": {"vision": True}})
        make_pdf(os.path.join(e.root, "合同.pdf"), [[]])
        ocr.reset(FakeOCR())
        sid = e.new_session()
        e.rt.send_message(sid, "核对合同金额", files=["合同.pdf"])
        self.assertTrue(e.wait_status(sid, "done", "waiting_input"), e.status(sid))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 3)
        self.assertFalse(e.events(sid, ("question", "answer")))
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        answers = [ev["payload"]["content"] for ev in e.events(sid, ("assistant_message",))]
        self.assertEqual(answers[-1], "120 万元")
        self.assertNotIn(self.question, answers)
        self.assertEqual([r["tool"] for r in e.results(sid)], ["read_file"])
        self.assertNotIn(SEEN, e.results(sid)[0]["content"])
        calls = [c["messages"] if isinstance(c, dict) else c for c in e.mock.calls]
        for msgs in calls:
            self.assertFalse(context.validate_messages(msgs))
        self.assertIn("OCR", calls[0][0]["content"])
        self.assertNotEqual(calls[1 if prose else 0][0]["content"], calls[2 if prose else 1][0]["content"])
        self.assertEqual(len(image_parts(calls[-1])), 1)

    @NEED_RENDER
    def test_builtin_retries_tool_question(self):
        self.check_retry(self.env)

    @NEED_LG
    @NEED_RENDER
    def test_langgraph_retries_tool_question(self):
        self.check_retry(self.lg_env)

    @NEED_RENDER
    def test_builtin_retries_plain_question_after_read(self):
        self.check_retry(self.env, True)

    @NEED_LG
    @NEED_RENDER
    def test_langgraph_retries_plain_question_after_read(self):
        self.check_retry(self.lg_env, True)

    def test_real_questions_and_explicit_user_control(self):
        for mode, request, question in [
                ("manual", "核对金额", self.question),
                ("full", "不要用 OCR，先问我", self.question),
                ("full", "核对金额", "是否上传文件到外部 API 做 OCR？"),
                ("full", "核对金额", "OCR 有两处金额不一致，按含税还是未税价？"),
                ("full", "核对金额", "要不要 OCR 后覆盖原文件？"),
                ("full", "介绍一下 OCR 的工作原理", self.question)]:
            with self.subTest(question=question, request=request, mode=mode):
                e = self.env([tc(("ask_user", {"question": question}))], mode=mode)
                sid = e.new_session()
                e.rt.send_message(sid, request, files=["合同.pdf"])
                self.assertTrue(e.wait_status(sid, "waiting_input", "done"))
                self.assertEqual(e.status(sid), "waiting_input")
                self.assertEqual(len(e.mock.calls), 1)

    def test_stubborn_model_has_bounded_retry(self):
        e = self.env([self.ask, self.ask, self.ask], mode="full")
        sid = e.new_session()
        e.rt.send_message(sid, "读出文件里所有费用", files=["合同.pdf"])
        self.assertTrue(e.wait_status(sid, "waiting_input", "done"))
        self.assertEqual(len(e.mock.calls), 2)
        self.assertEqual(len(e.events(sid, ("question",))), 1)

    @NEED_RENDER
    def check_repeated_with_real_files(self, factory):
        e = factory([self.ask, {"content": self.question}, {"content": "按票据金额汇总"}],
                    mode="full", model={"caps": {"vision": True}})
        names = ["票据A.pdf", "票据B.pdf"]
        for name in names:
            make_pdf(os.path.join(e.root, name), [[]])
        ocr.reset(FakeOCR())
        sid = e.new_session()
        e.rt.send_message(sid, "请汇总这两份票据的金额", files=names)
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 3)
        self.assertEqual([json.loads(r["content"])["path"] for r in e.results(sid)], names)
        self.assertFalse(e.events(sid, ("question", "answer")))
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)
        self.assertEqual(len(e.rt.store.actions(sid)), 2)
        msg = e.mock.calls[-1]
        self.assertFalse(context.validate_messages(msg["messages"] if isinstance(msg, dict) else msg))

    def test_real_attachments_after_repeated_question(self):
        self.check_repeated_with_real_files(self.env)

    @NEED_LG
    def test_real_attachments_after_repeated_question_lg(self):
        self.check_repeated_with_real_files(self.lg_env)

    def test_no_automatic_read_when_scope_is_ambiguous_or_restricted(self):
        for request in ("只处理第二份文件", "先报一下文件名", "读这两份文件前等我同意"):
            e = self.env([self.ask, self.ask], mode="full")
            e.write("a.png", "不能读我")
            e.write("b.png", "也不能读我")
            sid = e.new_session()
            e.rt.send_message(sid, request, files=["a.png", "b.png"])
            self.assertTrue(e.wait_status(sid, "waiting_input"))
            self.assertFalse(e.results(sid))


class Batch(OcrCase):
    def check_encoded(self, factory, manual=False):
        from helpers import wait_until

        names = ["行政/季度 总结.txt", "人事/培训,名册.txt", "财务/核对.txt"]
        raw = json.dumps(names, ensure_ascii=manual)
        e = factory([tc(("read_file", {"path": raw})), {"content": "已返回可用资料。"}],
                    mode="manual" if manual else "full", subagents={"auto_split": False})
        for i, name in enumerate(names):
            e.write(name, f"合成档案号{i}")
        sid = e.new_session()
        e.rt.send_message(sid, "看一下附件。", files=names)
        if manual:
            def pending():
                return e.rt.store.one("SELECT id FROM actions WHERE session_id=? AND state='awaiting'", (sid,))

            for i, name in enumerate(names):
                self.assertTrue(wait_until(pending, 8))
                req = e.rt.store.action(pending()["id"])
                self.assertEqual(req["args"]["path"], name)
                self.assertNotIn(f"合成档案号{i}", str(e.results(sid)))
                e.rt.decide(req["id"], i != 1)
        self.assertTrue(e.rt.wait_idle(sid, 15))
        results = e.results(sid)
        # LangGraph 可先记下被拒的回执。验证实际发送给模型的次序及每份文件对应的权限。
        latest = e.mock.calls[-1]
        messages = latest["messages"] if isinstance(latest, dict) else latest
        requests = next(m["tool_calls"] for m in messages if m.get("tool_calls"))
        ordered_ids = [c["id"] for c in requests]
        self.assertEqual([m["tool_call_id"] for m in messages if m["role"] == "tool"], ordered_ids)
        self.assertEqual([json.loads(c["function"]["arguments"])["path"] for c in requests], names)
        self.assertEqual(len(results), 3)
        ledger = {r["call_id"]: r for r in results}
        results = [ledger[k] for k in ordered_ids]
        self.assertEqual([r["ok"] for r in results], [True, not manual, True])
        self.assertEqual([json.loads(r["content"])["path"] for r in results if r["ok"]],
                         names[::2] if manual else names)
        self.assertEqual(len({r["call_id"] for r in results}), 3)
        self.assertEqual(len(e.events(sid, ("approval_requested",))), 3 if manual else 0)
        if manual:
            self.assertNotIn("合成档案号1", str(e.mock.calls))

    def test_paths_encoded_once_more_by_the_model(self):
        self.check_encoded(self.env)
        self.check_encoded(self.env, True)

    @NEED_LG
    def test_paths_encoded_once_more_by_the_model_lg(self):
        self.check_encoded(self.lg_env)
        self.check_encoded(self.lg_env, True)

    def test_encoded_arrays_never_expand_outside_the_current_selection(self):
        e = self.env([])
        sid = e.new_session()
        names = ["a.txt", "b.txt"]
        literal = json.dumps(names)

        def select(files):
            e.rt.store.add_event(sid, "user_message", {"files": files, "text": "核对资料"})

        def decode(raw, **extra):
            call = {"name": "read_file", "id": "one", "arguments": {"path": raw, **extra}}
            return [r["arguments"]["path"] for r in reading.expand_reads([call], "arguments", e.rt, sid=sid)]

        select(names)
        self.assertEqual(decode(literal), names)
        for bad in ('[文件名].txt', '["a.txt"]', '["a.txt",1]', '["a.txt","c.txt"]', '["a.txt",["b.txt"]]',
                    '["a.txt","b.txt",null]', '["a.txt","b.txt",]', '['*1200 + ']'*1200):
            self.assertEqual(decode(bad), [bad])
        self.assertEqual(decode(literal, offset=300), [literal])
        self.assertEqual(decode(literal, paths=names), [literal])
        select([])
        self.assertEqual(decode(literal), [literal])
        select(names + [literal])
        self.assertEqual(decode(literal), [literal])
        for bad in ("../b.txt", "/b.txt", "dir/../b.txt", ".agent/config", "D:/b.txt", "D:\\b.txt", "~/b.txt"):
            pair = ["a.txt", bad]
            select(pair)
            self.assertEqual(decode(json.dumps(pair)), [json.dumps(pair)])
        many = [str(i) + ".txt" for i in range(21)]
        select(many)
        self.assertEqual(decode(json.dumps(many)), [json.dumps(many)])
        select(names)
        e.rt.store.add_event(sid, "steer", {"text": "改成只读一份"})
        self.assertEqual(decode(literal), [literal])


    def check_oversized(self, factory):
        names = ["第%d份.txt" % i for i in range(21)]
        e = factory([tc(("read_file", {"path": names})), {"content": "分批继续"}], mode="full")
        for name in names:
            e.write(name, "不应只读前二十份")
        sid = e.start("整理全部资料")
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.results(sid)), 1)
        self.assertFalse(e.results(sid)[0]["ok"])
        self.assertIn("20", e.results(sid)[0]["content"])
        self.assertNotIn("不应只读", str(e.mock.calls))

    def test_oversized_array_returns_error_without_partial_reads(self):
        self.check_oversized(self.env)

    @NEED_LG
    def test_oversized_array_returns_error_without_partial_reads_lg(self):
        self.check_oversized(self.lg_env)

    def check_many(self, factory, kind):
        names = ["第%d份.txt" % i for i in range(20)]
        calls = [("read_file", {"path": names})] if kind == "array" else [
            ("read_file", {"path": p, "max_chars": 13000}) for p in names]
        e = factory([tc(*calls), {"content": "本批只看了开头，未读完。"}], mode="full", model={"context_window": 32768})
        for p in names:
            e.write(p, p + "北京合同" * 1000)
        sid = e.start("核对全部20份合同")
        self.assertTrue(e.wait_status(sid, "done", "paused"), e.status(sid))
        self.assertEqual(e.status(sid), "done")
        res = e.results(sid)
        self.assertEqual(len(res), 20)
        self.assertEqual(len({r["call_id"] for r in res}), 20)
        self.assertTrue(all(r["ok"] for r in res))
        docs = [json.loads(r["content"]) for r in res]
        self.assertEqual([d["path"] for d in docs], names)
        self.assertLessEqual(sum(len(d["text"]) for d in docs), context.read_chars(e.cfg, e.rt))
        for d in docs:
            self.assertTrue(d["truncated"])
            self.assertEqual(d["next_offset"], len(d["text"]))
        self.assertFalse(e.events(sid, ("summary",)))
        latest = e.mock.calls[-1]
        msgs = latest["messages"] if isinstance(latest, dict) else latest
        self.assertEqual([json.loads(m["content"])["path"] for m in msgs if m["role"] == "tool"], names)
        self.assertFalse(context.validate_messages(msgs))

    def test_builtin_batch(self):
        self.check_many(self.env, "array")

    @NEED_LG
    def test_langgraph_batch(self):
        self.check_many(self.lg_env, "array")

    def test_many_scalar_calls_stay_in_one_window(self):
        self.check_many(self.env, "scalar")

    @NEED_LG
    def test_many_scalar_calls_stay_in_one_window_lg(self):
        self.check_many(self.lg_env, "scalar")

    def check_reduced_batch(self, factory):
        names = ["材料%d.txt" % i for i in range(20)]
        seen = []
        def first(messages, tools):
            spec = next(t["function"] for t in tools if t["function"]["name"] == "read_file")
            seen.append(spec["parameters"]["properties"]["max_chars"]["description"])
            return tc(("read_file", {"path": names}))

        # 新批次只剩两份，第一份省略上限，第二份显式要求最多 230 字。
        follow = tc(("read_file", {"path": names[0], "offset": 250}),
                    ("read_file", {"path": names[1], "offset": 250, "max_chars": 230}))
        e = factory([first, follow, {"content": "已读到一部分。"}], mode="full",
                    model={"context_window": 32768}, subagents={"auto_split": False})
        for i, name in enumerate(names):
            e.write(name, "甲" * (4000 if i < 2 else 200))
        sid = e.new_session()
        e.rt.send_message(sid, "核对材料。", files=names)
        self.assertTrue(e.rt.wait_idle(sid, 20))
        docs = [json.loads(r["content"]) for r in e.results(sid)]
        self.assertEqual(len(docs), 22)
        self.assertEqual([len(d["text"]) for d in docs[:2]], [250, 250])
        self.assertEqual([len(d["text"]) for d in docs[20:]], [2500, 230])
        self.assertEqual([d["next_offset"] for d in docs[20:]], [2750, 480])
        self.assertIn("通读", seen[0])
        self.assertIn("省略", seen[0])

    def test_omitted_limit_tracks_current_batch_size(self):
        self.check_reduced_batch(self.env)

    @NEED_LG
    def test_omitted_limit_tracks_current_batch_size_graph(self):
        self.check_reduced_batch(self.lg_env)

    def check_bad(self, factory):
        paths = ["好.txt"] + ["不在%d.txt" % n for n in range(5)] + ["还有.txt", "还有.txt"]
        e = factory([tc(("read_file", {"paths": paths})), {"content": "两份可读，五份缺失"}])
        e.write("好.txt", "第一份")
        e.write("还有.txt", "最后一份")
        sid = e.start("汇总文件")
        self.assertTrue(e.wait_status(sid, "done", "paused"))
        self.assertEqual(e.status(sid), "done")
        res = e.results(sid)
        self.assertEqual([r["ok"] for r in res], [True] + [False] * 5 + [True])
        self.assertIn("最后一份", res[-1]["content"])

    def test_missing_files_do_not_swallow_later_files(self):
        self.check_bad(self.env)

    @NEED_LG
    def test_missing_files_do_not_swallow_later_files_lg(self):
        self.check_bad(self.lg_env)

    def check_outside(self, factory):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            outside = os.path.join(d, "另一个.txt")
            with open(outside, "w", encoding="utf-8") as f:
                f.write("外面文件的文字")
            e = factory([tc(("read_file", {"path": ["内.txt", outside]})), {"content": "处理完成"}], mode="auto")
            e.write("内.txt", "已授权")
            sid = e.start("读两份文件")
            self.assertTrue(e.wait_status(sid, "waiting_approval", "done"))
            self.assertEqual(e.status(sid), "waiting_approval")
            req = e.events(sid, ("approval_requested",))[-1]["payload"]
            self.assertEqual((req["risk"], req["args"]["path"]), ("read_outside", outside))
            self.assertNotIn("外面文件的文字", str(e.results(sid)))
            e.rt.decide(req["action_id"], False)
            self.assertTrue(e.wait_status(sid, "done"))
            self.assertNotIn("外面文件的文字", str(e.results(sid)))

    def test_each_path_has_its_own_permission(self):
        self.check_outside(self.env)

    @NEED_LG
    def test_each_path_has_its_own_permission_lg(self):
        self.check_outside(self.lg_env)

    def check_recovery(self, factory):
        from helpers import MockLLM, wait_until
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        outside = os.path.join(tmp.name, "工作区外.txt")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("不允许读这个内容")
        names = ["甲.txt", outside, "乙.txt"]
        e = factory([tc(("read_file", {"path": names}))], mode="auto")
        e.write(names[0], "第一份")
        e.write(names[2], "最后一份")
        sid = e.start("读这三份资料")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        aid = e.events(sid, ("approval_requested",))[0]["payload"]["action_id"]
        self.assertTrue(e.rt.submit(sid, "另做汇总")["queued"])
        self.assertTrue(e.rt.submit(sid, "再做表格")["queued"])
        rt = e.restart(MockLLM([{"content": "本批读完"}, {"content": "已汇总"}, {"content": "已做表"}]))
        rt.recover()
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(rt.mq.count(sid), 2)
        rt.control(sid, "resume")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))
        self.assertEqual(len(e.events(sid, ("approval_requested",))), 1)
        rt.decide(aid, False)
        self.assertTrue(wait_until(lambda: rt.mq.count(sid) == 0 and e.status(sid) == "done", 15))
        self.assertTrue(rt.wait_idle(sid, 15))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([p["payload"]["text"] for p in e.events(sid, ("user_message",))],
                         ["读这三份资料", "另做汇总", "再做表格"])
        self.assertEqual(rt.mq.count(sid), 0)
        self.assertEqual(len(e.results(sid)), 3)
        self.assertEqual(len({r["call_id"] for r in e.results(sid)}), 3)
        # LangGraph 在执行本批动作前收集批准，拒绝记录可先落账。按调用 id 对回原文件。
        calls = e.events(sid, ("assistant_message",))[0]["payload"]["tool_calls"]
        self.assertEqual([c["arguments"]["path"] for c in calls], names)
        results = {r["call_id"]: r for r in e.results(sid)}
        self.assertIn("第一份", results[calls[0]["id"]]["content"])
        self.assertFalse(results[calls[1]["id"]]["ok"])
        self.assertIn("最后一份", results[calls[2]["id"]]["content"])
        first = e.mock.calls[0]
        msgs = first["messages"] if isinstance(first, dict) else first
        self.assertEqual([m["tool_call_id"] for m in msgs if m.get("role") == "tool"], [c["id"] for c in calls])
        self.assertNotIn("不允许读这个内容", str(e.mock.calls))

    def test_batch_recovery_and_queue(self):
        self.check_recovery(self.env)

    @NEED_LG
    def test_batch_recovery_and_queue_lg(self):
        self.check_recovery(self.lg_env)

    def check_escaped(self, factory):
        src = ('\t"\\\n段落' * 500)
        e = factory([tc(("read_file", {"path": "表.txt"})), {"content": "读了一段"}],
                    budgets={"tool_result_chars": 1000})
        e.write("表.txt", src)
        sid = e.start("核对")
        self.assertTrue(e.wait_status(sid, "done"))
        r = e.results(sid)[0]
        self.assertLessEqual(len(r["content"]), 1000)
        d = json.loads(r["content"])
        self.assertEqual(d["text"], src[:d["next_offset"]])
        self.assertGreater(len(d["text"]), 100)
        # 版本 38：工作区里的文件和上传的附件一样，截短后沿用原路径续读，不另存副本
        self.assertIn("本批已截断", d["notice"])
        self.assertFalse(os.path.isdir(os.path.join(e.root, ".agent", "scratch")))

    def test_json_with_backslashes_and_newlines(self):
        self.check_escaped(self.env)

    @NEED_LG
    def test_json_with_backslashes_and_newlines_lg(self):
        self.check_escaped(self.lg_env)

    def test_directory_continuation(self):
        e = self.env([], budgets={"tool_result_chars": 2000})
        ctx = Runner(e.rt, e.new_session(), e.mock).ctx
        for i in range(410):
            e.write("%03d.txt" % i, "ok")
        names = []
        while True:
            out = REGISTRY["list_dir"].handler(ctx, path=".", offset=len(names))
            self.assertLessEqual(len(json.dumps(out, ensure_ascii=False, separators=(",", ":"))), 2000)
            names.extend(row["name"] for row in out["items"])
            if not out["more"]:
                break
            self.assertEqual(out["next_offset"], len(names))
            self.assertTrue(out["items"])
        self.assertEqual(names, ["%03d.txt" % i for i in range(410)])
