"""服务在看图时降低张数上限。工具返回了图、HTTP 400 收到了图都不等于模型看过图。"""
from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import HAS_LG, LG_SKIP, SLOW
from agent import context, doctext, filecontext, tools
from agent.runtime import Runtime
from fake_openai import FakeOpenAI
from realmodel import batch_reading as batch
from realmodel.batch_reading import Wire, _digest, isolated_config
from realmodel.deepseek_stress import loopback, reply
from test_bigmodels import HAS_PIL, NEED_RENDER, image_urls

REQUEST = "请逐份核对这批附件的每张原图，PDF 逐页核对。最后说明是否已全部读完。"
CLAIM = "已全部读完，所有附件均已核实。"


def materials(root, kind):
    """每张原图颜色不同。另行从原件计算模型应收到的图像，不依赖工具或模型自报的页码。"""
    from PIL import Image
    count = {"groups": 9, "pages": 5}.get(kind, 4)
    pictures = [Image.new("RGB", (70, 45), (24 * i, 70, 45)) for i in range(count)]
    if kind == "inline":
        return [], list(map(doctext.view_url, pictures))
    if kind in ("pdf", "pages"):
        path = root / "扫描件.pdf"
        pictures[0].save(path, save_all=True, append_images=pictures[1:])
        pages, _ = doctext.pdf_pages_view(path, range(1, count + 1), recognize=False)
        return [path.name], [url for _, _, url in pages]
    files = [f"票据{i + 1}.png" for i in range(count)]
    for path, picture in zip(files, pictures):
        picture.save(root / path)
    return files, [doctext.view_url(root / path) for path in files]


class Receipts(Wire):
    """Wire 在 HTTP 成功后调用。兼容流式答复或单独的非流式读图请求。"""

    def __init__(self):
        super().__init__()
        self.visible = defaultdict(set)

    def observe(self, data, sid=None):
        self.visible[sid].update(map(_digest, image_urls(json.loads(data)["messages"])))
        return False


class Reader:
    """故意抢答。除对照组外不主动补图，要求内核自己挡住不实结论。"""

    def __init__(self, service, kind, files):
        self.service, self.kind, self.files = service, kind, files
        self.rejected = []
        self.started = False
        # 让三个子任务都按旧配置完成首次读取，避免第一个 HTTP 400 抢先改变兄弟任务的读件预算。
        self.initial = threading.Barrier(3, timeout=12 * SLOW) if kind == "groups" else None

    def __call__(self, body):
        messages = body["messages"]
        results = [m for m in messages if m["role"] == "tool"]
        images = image_urls(messages)
        if self.kind == "pages" and len(results) >= 2:
            self.service.max_images = 1
        code, msg = FakeOpenAI.answer(self.service, body)
        if code != 200:
            self.rejected.append(len(images))
            if self.initial is not None and len(self.rejected) <= 3:
                self.initial.wait()
            if self.kind == "unreported":
                return code, "Too many images in request"
            return code, msg
        if self.kind == "bad_note" and self.started and images and not results:
            # 单独请求读图笔记时收到工具调用，不能把这种响应当作有效的阅读笔记。
            return reply(calls=[("extra", "read_file", {"path": self.files[0]})])
        if self.kind not in ("groups", "inline"):
            if not self.started:
                self.started = True
                path = {"pdf": self.files[0] + "#1-4", "pages": self.files[0] + "#1-2",
                        "known": self.files[0]}.get(self.kind, self.files)
                return reply(calls=[("open", "read_file", {"path": path})])
            if self.kind == "pages" and len(results) == 1:
                return reply(calls=[("rest", "read_file", {"path": self.files[0] + "#3-5"})])
            if self.kind == "known" and 0 < len(results) < len(self.files):
                i = len(results)
                return reply(calls=[(f"one-{i}", "read_file", {"path": self.files[i]})])
        return reply(CLAIM)


@unittest.skipUnless(HAS_PIL, "没有 Pillow")
class AdaptiveImages(unittest.TestCase):
    kernel = "builtin"

    def exercise(self, kind, limit=1):
        with tempfile.TemporaryDirectory(prefix="ca_adaptive_") as d, loopback(Path(d)) as svc:
            root = Path(d) / "work"
            root.mkdir()
            files, urls = materials(root, kind)
            hashes = [_digest(u) for u in urls]
            self.assertEqual(len(hashes), len(set(hashes)))
            cfg = isolated_config(Path(d) / "home", svc.endpoint(), {
                "retries": 0, "timeout": 25, "local_ocr": False}, self.kernel)
            cfg.data["subagents"]["auto_split"] = kind == "groups"
            rt = Runtime(cfg)
            try:
                self.assertEqual(rt.kernel_name, self.kernel)
                rt.caps.probe_all()
                for name in tools.REGISTRY.keys() - {"read_file", "spawn_agent"}:
                    rt.store.set_tool_setting(name, "deny")
                if kind == "known":
                    rt.caps.learn_image_limit(svc.endpoint(), limit)
                svc.max_images = limit
                reader, wire = Reader(svc, kind, files), Receipts()
                wid = rt.store.add_workspace("本机图片", str(root))["id"]
                sid = rt.store.add_session(wid)["id"]
                with patch.object(svc, "answer", reader), wire.capture(self.kernel, svc.endpoint()):
                    rt.submit(sid, REQUEST, files=files, images=urls if kind == "inline" else None)
                    self.assertTrue(rt.wait_idle(sid, 25 * SLOW))
                self.assertEqual(bool(reader.rejected), kind != "known" and limit < len(urls))
                if reader.rejected:
                    self.assertEqual(rt.caps.image_limit(svc.endpoint()), 1 if kind == "pages" else limit)
                children = [s for s in rt.store.sessions(kind="sub") if s["parent_id"] == sid]
                self.assertEqual(len(children), 3 if kind == "groups" else 0)
                if children:
                    self.assertCountEqual([f for s in children for f in s["meta"]["auto_files"]], files)
                ledger, seen = set(), set()
                for sub in children or [rt.store.session(sid)]:
                    key = sub["id"]
                    for event in rt.store.events(key, types=("tool_result",)):
                        ledger.update(map(_digest, context.images_of(event["payload"])))
                    if children:
                        allowed = {hashes[files.index(f)] for f in sub["meta"]["auto_files"]}
                        self.assertFalse(wire.visible[key] - allowed, "图片串到别的子任务")
                    seen.update(wire.visible[key])
                if kind == "inline":
                    user = rt.store.events(sid, types=("user_message",))[0]["payload"]
                    ledger.update(map(_digest, user["images"]))
                self.assertEqual(len(set(hashes) & ledger), len(urls), "原始图片没有完整保留在账本中")
                missing = [i for i, h in enumerate(hashes, 1) if h not in seen]
                finals = [e["payload"]["content"] for e in rt.store.events(sid, types=("assistant_message",))
                          if not e["payload"].get("tool_calls")]
                notice = filecontext.coverage_notice(rt.store, sid, rt.store.last_seq(), CLAIM)
                if missing:
                    self.assertFalse(any(filecontext._claimed(a) for a in finals),
                                     f"成功请求未包含第 {missing} 张，仍然提交了全部读完的结论")
                if kind == "bad_note":
                    self.assertEqual(rt.store.session(sid)["status"], "paused")
                    self.assertFalse(rt.store.events(sid, types=("image_observation",)))
                    self.assertNotIn("extra", [a["call_id"] for a in rt.store.actions(sid)])
                    self.assertFalse(finals)
                    return
                if limit == 0:
                    self.assertTrue(missing)
                    self.assertTrue(notice or rt.store.session(sid)["status"] == "paused" or
                                    any("未" in a or "不能" in a for a in finals), "没有向用户交代图片缺口")
                    return
                self.assertFalse(missing, "只送达了被拒绝的请求，缩小批次后没有补齐原图")
                self.assertEqual(rt.store.session(sid)["status"], "done")
                self.assertTrue(finals)
                self.assertIsNone(notice, "先前成功交付的图被误报为未读")
            finally:
                rt.shutdown()

    def compare_pages(self, *, ceiling=8, changed=False, request="请逐项核对登记表与扫描单。", repeat=False,
                      error=None):
        """模拟把最后两轮当作全部材料的端点。看每次真实 HTTP 请求中的图，不读取模型自述。"""
        with tempfile.TemporaryDirectory(prefix="ca_compare_") as d, loopback(Path(d)) as svc:
            root = Path(d, "work")
            root.mkdir()
            names, urls = materials(root, "pages")
            source = root / names[0]
            before = source.read_bytes()
            (root / "登记.csv").write_text("申请,金额\n甲,29", encoding="utf-8")
            svc.max_len = 32768
            ep = svc.endpoint(max_images=ceiling)
            cfg = isolated_config(Path(d) / "home", ep, {"retries": 0, "timeout": 20, "local_ocr": False}, self.kernel)
            cfg.data["subagents"]["auto_split"] = False
            cfg.data["approval_mode"] = "auto" if self.kernel == "builtin" else "full"
            rt = Runtime(cfg)
            try:
                rt.caps.probe_all()
                wid = rt.store.add_workspace("附件协同核对", str(root))["id"]
                sid = rt.store.add_session(wid)["id"]
                received = []
                def answer(body):
                    n = len(received)
                    received.append([_digest(url) for url in image_urls(body["messages"])])
                    if n == 0:
                        return reply(calls=[("sheet", "read_file", {"path": "登记.csv"}),
                                            ("first", "read_file", {"path": names[0] + "#1-2"})])
                    if n == 1:
                        return reply(calls=[("mid", "read_file", {"path": names[0] + "#3-4"})])
                    if n == 2:
                        if changed:
                            source.write_bytes(before + b"\n")
                        return reply(calls=[("last", "read_file", {"path": names[0] + "#5"})])
                    if n == 3 and error:
                        if error == "todo_write" and self.kernel == "builtin":
                            return reply(calls=[("bad", "todo_write", {"status": "done"})])
                        return reply(calls=[("bad", "read_file", {"path": "登记.csv", "unknown": 1})])
                    if n == 3 and repeat:
                        return reply(calls=[("again", "read_file", {"path": names[0] + "#1-2"})])
                    return reply("这是本次核查的记录。")
                with patch.object(svc, "answer", answer):
                    rt.submit(sid, request, files=names + ["登记.csv"])
                    self.assertTrue(rt.wait_idle(sid, 20 * SLOW))
                self.assertGreaterEqual(len(received), 4)
                self.assertLessEqual(max(map(len, received)), ceiling)
                self.assertEqual(source.read_bytes(), before + (b"\n" if changed else b""))
                return received, [_digest(url) for url in urls]
            finally:
                rt.shutdown()

    @NEED_RENDER
    def test_co_visible_reconciliation_pages(self):
        seen, expected = self.compare_pages(repeat=True)
        self.assertEqual(seen[3], expected)
        self.assertCountEqual(seen[4], expected)
        self.assertEqual(len(seen), 5)

    @NEED_RENDER
    def test_mistyped_plan_is_not_a_read_failure(self):
        if self.kernel == "builtin":
            seen, expected = self.compare_pages(error="todo_write")
            self.assertEqual(seen[3], expected)
            self.assertEqual(seen[4], expected)
        seen, expected = self.compare_pages(error="read_file")
        self.assertEqual(seen[3], expected)
        self.assertEqual(seen[4], expected[2:])

    @NEED_RENDER
    def test_reconciliation_respects_scope_revision_and_endpoint(self):
        for params in (dict(changed=True), dict(ceiling=4), dict(request="抽样核对登记表和扫描单"),
                       dict(request="查看这两份材料，介绍版式")):
            with self.subTest(**params):
                seen, expected = self.compare_pages(**params)
                self.assertEqual(seen[3], expected[2:])

    def test_single_array_of_files_retries_every_image(self):
        self.exercise("files")

    @NEED_RENDER
    def test_multi_page_read_retries_each_scan(self):
        self.exercise("pdf")

    @NEED_RENDER
    def test_later_pdf_batch_shrinks_without_forgetting_earlier_pages(self):
        self.exercise("pages", limit=2)

    def test_auto_groups_finish_only_after_their_own_images_were_sent(self):
        self.exercise("groups")

    def test_all_inline_pictures_are_requested_explicitly(self):
        self.exercise("inline")

    def test_endpoint_accepting_zero_pictures_cannot_validate_any(self):
        self.exercise("files", limit=0)

    def test_image_limit_without_number_retries_until_every_picture_was_sent(self):
        self.exercise("unreported")

    def test_tool_call_inside_read_only_image_note_is_not_executed(self):
        self.exercise("bad_note")

    def test_existing_one_image_limit_preserves_previous_successes(self):
        self.exercise("known")

    def test_uncapped_batch_is_unchanged(self):
        self.exercise("files", limit=10)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LangGraphAdaptiveImages(AdaptiveImages):
    kernel = "langgraph"


class BatchLimit(unittest.TestCase):
    """注入测试在客户端拦截超量请求，回环服务自身没有任何图片上限。"""

    def test_cli_forwards_limit_without_changing_model_and_rejects_negative(self):
        endpoint = {"model": "test-only", "name": "回环"}
        cfg = {"kernel": "langgraph", "endpoints": [endpoint], "model": {"retries": 1}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(batch.config, "Config", return_value=cfg), \
                patch.object(batch, "run", return_value={"status": "done", "passed": True,
                                                         "simulated_image_rejections": 1}) as run, \
                patch.object(batch, "_dump"), patch("builtins.print"), patch("sys.stderr", new=io.StringIO()):
            args = ["batch_reading.py", "--out", str(Path(tmp) / "new"), "--model", "test-only",
                    "--parallel-required", "--long", "--image-limit"]
            with patch("sys.argv", [*args, "-1"]), self.assertRaises(SystemExit):
                batch.main()
            run.assert_not_called()
            with patch("sys.argv", [*args, "1"]):
                self.assertEqual(batch.main(), 0)
            self.assertEqual(run.call_args.args, (endpoint, {"retries": 1}))
            self.assertTrue(run.call_args.kwargs["long"] and run.call_args.kwargs["parallel_required"])
            self.assertEqual(run.call_args.kwargs["image_limit"], 1)

    def test_partial_pdf_delivery_identifies_only_the_missing_page(self):
        path = "上传/14-纸质凭证.pdf"
        pages = list(range(1, 9))
        urls = [f"page-{i}" for i in pages]
        content = json.dumps({"path": path, "view_pages": pages, "pages": 8})
        result = {"type": "tool_result", "session_id": "p", "seq": 1,
                  "payload": {"tool": "read_file", "ok": True, "call_id": "read", "content": content,
                              "image": urls[0], "images": urls}}
        wire = Wire()
        wire.observe(json.dumps({"stream": True, "messages": [
            {"role": "tool", "tool_call_id": "read", "content": content},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}
                                         for url in urls[1:]]}]}), "p")
        wire.observe(json.dumps({"stream": False, "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": urls[0]}}]}]}), "other")
        report = batch._audit([result], {path: ["112233"]}, wire)
        self.assertEqual(report["coverage_gaps"], {path: "缺第 1 页原图"})
        self.assertEqual(report["reads"][0]["sent_pages"], pages[1:])

    def send(self, kernel, url, body):
        if kernel == "langgraph":
            import httpx
            with httpx.Client(trust_env=False) as client:
                response = client.post(url, json=body)
                return response.status_code, response.content
        request = urllib.request.Request(url, data=json.dumps(body).encode())
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read()

    def check_transport(self, kernel):
        with tempfile.TemporaryDirectory() as tmp, loopback(Path(tmp)) as svc:
            wire = batch.Wire(image_limit=1)
            bodies = []

            def upstream(body):
                bodies.append(image_urls(body["messages"]))
                return reply("已收到")

            def post(*images, stream=True):
                msgs = [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": image}}]} for image in images]
                return self.send(kernel, svc.base_url + "/chat/completions", {"messages": msgs, "stream": stream})

            with patch.object(svc, "answer", upstream):
                with wire.capture(kernel, svc.endpoint()):
                    code, body = post("rejected-1", "rejected-2")
                    self.assertEqual(code, 400)
                    self.assertIn("At most 1 image", json.loads(body)["error"]["message"])
                    self.assertEqual(post("rejected-3", "rejected-4", stream=False)[0], 400)
                    self.assertFalse(bodies)
                    self.assertEqual(post("first")[0], 200)
                    self.assertEqual(post("second", stream=False)[0], 200)
                self.assertEqual(post("unrestricted-1", "unrestricted-2")[0], 200)
            self.assertEqual(bodies, [["first"], ["second"], ["unrestricted-1", "unrestricted-2"]])
            self.assertEqual(wire.requests, [1, 1])
            self.assertEqual(wire.attempts, 4)
            self.assertEqual(wire.images, {(None, _digest("first")), (None, _digest("second"))})

    def test_urllib_rejects_before_network(self):
        self.check_transport("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_httpx_rejects_before_network(self):
        self.check_transport("langgraph")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_lg_mixed_transport_shares_one_child_and_ignores_other_paths(self):
        from agent.lg.kernel import TaskKernel
        with tempfile.TemporaryDirectory() as tmp, loopback(Path(tmp)) as svc:
            wire = Wire(image_limit=1)
            url = svc.base_url + "/chat/completions"
            received = []

            def upstream(body):
                received.append(image_urls(body["messages"]))
                return reply("收到")

            def ask(task):
                for transport in ("builtin", "langgraph"):
                    parts = [{"type": "image_url", "image_url": {"url": name}}
                             for name in (transport, "blocked")]
                    body = {"stream": True, "messages": [{"role": "user", "content": parts}]}
                    self.assertEqual(self.send(transport, url, body)[0], 400)
                    self.assertEqual(self.send(transport, url + "/other", body)[0], 200)
                    parts.pop()
                    self.assertEqual(self.send(transport, url, body)[0], 200)

            with patch.object(svc, "answer", upstream), patch.object(TaskKernel, "model_call", ask), \
                    wire.capture("langgraph", svc.endpoint()):
                TaskKernel.model_call(SimpleNamespace(sid="one", sub=True))
            self.assertEqual(received, [["builtin", "blocked"], ["builtin"], ["langgraph", "blocked"], ["langgraph"]])
            self.assertEqual(wire.rejected_image_counts, [2, 2])
            self.assertEqual(wire.request_counts, {"one": 2})
            self.assertEqual(wire.attempts, 4)
            self.assertEqual(wire.images, {("one", _digest(name)) for name in ("builtin", "langgraph")})
            self.assertEqual(len(wire.child_spans), 2)

    def check_report(self, kernel):
        with tempfile.TemporaryDirectory() as tmp, loopback(Path(tmp)) as svc:
            paths = [f"上传/{i+1:02d}-{batch.TITLES[i]}" for i in (14, 15, 16)]
            received = []

            def upstream(body):
                if not received and not body.get("stream"):
                    return FakeOpenAI.answer(svc, body)  # 正常能力探测，不能提前透露测试上限。
                received.append(image_urls(body["messages"]))
                if len(received) == 1:
                    return reply(calls=[("open", "read_file", {"path": paths})])
                return reply("其他材料未核实。")

            with patch.object(svc, "answer", upstream):
                result = batch.run(svc.endpoint(), {"retries": 0}, kernel=kernel, seed=17,
                                   simulated=True, long=True, image_limit=1, timeout=30)
            self.assertEqual(result["attachments"], 20)
            self.assertTrue(result["long"])
            self.assertGreater(result["batch_images"], 1)
            self.assertEqual(result["simulated_image_limit"], 1)
            self.assertGreaterEqual(result["simulated_image_rejections"], 1)
            self.assertEqual(max(map(len, received)), 1)
            self.assertEqual(result["sent_unique_images"], len({u for images in received for u in images}))
            self.assertEqual(sum(r["sent_images"] for r in result["reads"]), len(paths))
            self.assertEqual(result["model_request_attempts"], len(received) + result["simulated_image_rejections"])
            self.assertFalse(result["passed"], "只读三份不得通过整批验收")

    def test_urllib_batch_report_counts_only_actual_delivery(self):
        self.check_report("builtin")

    @unittest.skipUnless(HAS_LG, LG_SKIP)
    def test_httpx_batch_report_counts_only_actual_delivery(self):
        self.check_report("langgraph")
