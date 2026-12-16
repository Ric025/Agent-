"""HTTP 接口（第 15 项）：令牌、Host、Origin、建工作区、建任务发消息、读任务、批准、事件流、文件访问边界。"""
from __future__ import annotations
import http.client, json, os, stat, threading, time, unittest
from urllib.parse import quote
from helpers import Case, wait_until
from agent.server import make_server


def tc(*calls):
    return {"content": "", "tool_calls": list(calls)}


class StartupBurst(Case):
    def test_stop_before_start_does_not_wait_for_an_unstarted_server(self):
        srv = make_server(self.env([]).rt, 0)
        self.addCleanup(srv.server_close)
        closer = threading.Thread(target=srv.stop, daemon=True)
        closer.start()
        closer.join(timeout=2)
        self.assertFalse(closer.is_alive(), "启动中断时 stop 不得等待尚未运行的请求循环")
        self.assertTrue(srv.stopping.is_set())
        self.assertEqual(srv.socket.fileno(), -1)

    def test_opening_settings_does_not_drop_pending_local_requests(self):
        # 模拟首页与设置同时打开，服务线程尚未回到 accept 的短暂窗口。
        from contextlib import ExitStack
        e = self.env([])
        with ExitStack() as cleanup:
            srv = make_server(e.rt, 0)
            cleanup.callback(srv.server_close)
            clients = []
            for _ in range(12):
                conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
                cleanup.callback(conn.close)
                conn.request("GET", "/api/sessions", headers={"X-Token": srv.token})
                clients.append(conn)
            srv.start()
            cleanup.callback(srv.shutdown)
            for conn in clients:
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read()), [])


class Api(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([tc(("write_file", {"path": "a.txt", "content": "新内容"})), {"content": "改好了"}])
        self.e.cfg.update({"endpoints": [{"name": "A", "base_url": "http://10.0.0.1/v1", "model": "m", "api_key": "sk-secret-123456"}]})
        self.srv = make_server(self.e.rt, 0)
        self.srv.start()
        self.port = self.srv.port
        self.tok = self.srv.token

    def tearDown(self):
        self.srv.stop()
        super().tearDown()

    def req(self, method, path, body=None, token=True, host=None, origin=None, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", host or "127.0.0.1:%d" % self.port)
        if token:
            c.putheader("X-Token", self.tok if token is True else token)
        if origin:
            c.putheader("Origin", origin)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        payload = r.read()
        c.close()
        if raw:
            return r.status, payload, dict(r.getheaders())
        return r.status, (json.loads(payload.decode("utf-8")) if payload else None)

    def test_session_snapshot_never_combines_old_done_with_a_new_queue_delivery(self):
        from unittest.mock import patch
        from agent.store import Store
        rt = self.e.rt
        for boundary in ("before_events", "after_events"):
            with self.subTest(boundary=boundary):
                sid = self.e.new_session()
                rt.store.add_event(sid, "user_message", {"text": "甲"})
                rt.store.add_event(sid, "assistant_message", {"content": "回执甲"})
                rt.set_status(sid, "done")
                rt.mq.add(sid, "乙")
                q = rt.mq.items(sid)
                release, started = threading.Event(), threading.Event()
                def slow(*_):
                    started.set()
                    release.wait(5)
                    return {"content": "回执乙"}
                self.e.mock.script[:] = [slow]
                old = Store.events
                sent = []
                def between(store, session, *args, **kwargs):
                    if sent or session != sid:
                        return old(store, session, *args, **kwargs)
                    sent.append(True)
                    if boundary == "after_events":
                        result = old(store, session, *args, **kwargs)
                    rt.mq.flush(sid, auto=True)
                    if boundary == "before_events":
                        result = old(store, session, *args, **kwargs)
                    return result
                url = "/api/sessions/" + sid
                try:
                    with patch.object(Store, "events", between):
                        st, snapshot = self.req("GET", url)
                    self.assertTrue(sent and started.wait(2))
                    _, current = self.req("GET", url)
                finally:
                    release.set()
                    self.assertTrue(rt.wait_idle(sid))
                _, end = self.req("GET", url)
                def state(v):
                    msgs = [(e["payload"].get("text") or e["payload"].get("content")) for e in v["events"]
                            if e["type"] in ("user_message", "assistant_message")]
                    return v["session"]["status"], msgs, [item["id"] for item in v["queue"]]
                self.assertEqual(st, 200)
                self.assertEqual(state(current), ("running", ["甲", "回执甲", "乙"], []))
                self.assertEqual(state(end), ("done", ["甲", "回执甲", "乙", "回执乙"], []))
                self.assertEqual(state(snapshot), ("done", ["甲", "回执甲"], [q[0]["id"]]))


    def test_read_snapshot_never_decodes_completed_results_while_loading_pending_approvals(self):
        import sqlite3
        store, sid = self.e.rt.store, self.e.new_session()
        for i in range(18):
            a = store.add_action(sid, 1, "call-%d" % i, "read_file", {"path": "old"}, "read")
            store.set_action(a["id"], "done", {"text": "合成旧内容" * 100})
        card = store.add_action(sid, 1, "pending", "write_docx", {"path": "报告.docx"}, "original", state="awaiting")
        sql = []
        with store.read_snapshot() as view:
            view.db.set_trace_callback(sql.append)
            self.assertEqual(view.actions(sid, states=("awaiting",)), [card])
            statements = [q for q in sql if "FROM actions" in q]
            self.assertEqual(len(statements), 1)
            self.assertIn("awaiting", statements[0])
            with self.assertRaises(sqlite3.OperationalError):
                view.set_action(card["id"], "approved")
            store.set_action(card["id"], "denied")
            self.assertEqual(view.action(card["id"])["state"], "awaiting")
        self.assertEqual(store.action(card["id"])["state"], "denied")

    def test_security(self):
        self.assertEqual(self.req("GET", "/api/state", token=False)[0], 403)
        self.assertEqual(self.req("GET", "/api/state", token="wrong")[0], 403)
        self.assertEqual(self.req("GET", "/api/state", host="evil.com")[0], 403)
        self.assertEqual(self.req("GET", "/api/state", host="127.0.0.1:1")[0], 403)
        self.assertEqual(self.req("GET", "/api/state", origin="http://evil.com")[0], 403)
        self.assertEqual(self.req("GET", "/api/state", origin="http://localhost:%d" % self.port)[0], 200)
        self.assertEqual(self.req("GET", "/api/state", host="localhost:%d" % self.port)[0], 200)
        self.assertEqual(self.req("GET", "/api/state?t=" + self.tok, token=False)[0], 200)     # 事件流、下载链接用查询参数
        self.assertEqual(self.req("GET", "/", token=False, host="evil.com")[0], 403)
        st, body = self.req("GET", "/api/nope")
        self.assertEqual((st, "error" in body), (404, True))
        mode = stat.S_IMODE(os.stat(os.path.join(self.e.home, "token")).st_mode)
        if os.name == "posix":                                             # Windows 没有这种权限位，靠用户目录本身的权限
            self.assertEqual(mode, 0o600)
        with open(os.path.join(self.e.home, "token")) as f:
            self.assertEqual(f.read(), self.tok)

    def test_static(self):
        st, body, hdr = self.req("GET", "/?t=x", token=False, raw=True)
        if os.path.isfile(os.path.join(self.e.rt.app_dir, "ui", "index.html")):
            self.assertEqual(st, 200)
            self.assertIn("text/html", hdr["Content-Type"])
        else:
            self.assertEqual(st, 404)
        self.assertEqual(self.req("GET", "/secret.txt", token=False)[0], 404)
        self.assertEqual(self.req("GET", "/../agent/server.py", token=False)[0], 404)

    def test_live_events_repair_a_commit_published_after_another_task(self):
        # 两个线程在不同会话提交，较晚提交的先通知。不可依赖客户端再次重连。
        rt = self.e.rt
        first, second = self.e.new_session(), self.e.new_session()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        c.request("GET", "/api/events?since=%d&t=%s" % (rt.store.last_seq(), self.tok))
        r = c.getresponse()
        self.addCleanup(r.close)
        self.assertEqual(r.status, 200)

        def read_event():
            while True:
                line = r.fp.readline()
                self.assertTrue(line)
                if line.startswith(b"data: "):
                    return json.loads(line[6:])

        # 确定已经进入实时消费阶段，不能靠初次连接的历史补发通过。
        rt.emit(first, "assistant_delta", {"text": "开始"}, store=False)
        self.assertEqual(read_event()["type"], "assistant_delta")
        with rt.store.tx():
            done = rt.store.add_event(first, "status", {"status": "done"})
            rest = [rt.store.add_event(second, "notice", {"text": str(i)}) for i in range(501)]
        ready = rt.emit(second, "status", {"status": "waiting_approval"})
        rt._publish_stored(done)
        rt._publish_stored(rest[-1])
        rt.emit(second, "assistant_delta", {"text": "结束"}, store=False)
        got = []
        while True:
            event = read_event()
            if event["seq"] is None:
                self.assertEqual(event["payload"]["text"], "结束")
                break
            got.append(event)
        self.assertEqual(len(got), 503)
        self.assertEqual(got, [done] + rest + [ready])

    def test_full_flow_with_events(self):
        # 事件流：先连上，收集事件
        got, ready = [], threading.Event()

        def listen():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", "/api/events?since=0&t=" + self.tok)
            r = c.getresponse()
            ready.set()
            try:
                while True:
                    line = r.fp.readline()
                    if not line:
                        break
                    line = line.decode("utf-8").strip()
                    if line.startswith("data: "):
                        got.append(json.loads(line[6:]))
            except Exception:
                pass
        threading.Thread(target=listen, daemon=True).start()
        self.assertTrue(ready.wait(5))

        st, body = self.req("POST", "/api/workspaces", {"name": "x", "path": "/no/such/dir"})
        self.assertEqual(st, 400)
        os.makedirs(os.path.join(self.e.tmp, "ws2"))
        with open(os.path.join(self.e.tmp, "ws2", "a.txt"), "w", encoding="utf-8") as f:
            f.write("旧内容")
        st, ws = self.req("POST", "/api/workspaces", {"name": "财务", "path": os.path.join(self.e.tmp, "ws2")})
        self.assertEqual(st, 200)
        st, ws2 = self.req("PATCH", "/api/workspaces/" + ws["id"], {"instructions": "金额用万元", "egress": "open"})
        self.assertEqual((ws2["instructions"], ws2["egress"]), ("金额用万元", "open"))
        self.assertEqual(self.req("PATCH", "/api/workspaces/" + ws["id"], {"egress": "everywhere"})[0], 400)
        st, state = self.req("GET", "/api/state")
        self.assertEqual(len(state["workspaces"]), 2)
        self.assertEqual(state["last_seq"], self.e.rt.store.last_seq())
        self.assertEqual(state["endpoints"], [{"name": "A", "base_url": "http://10.0.0.1/v1", "model": "m"}])
        self.assertNotIn("sk-secret", json.dumps(state))

        st, s = self.req("POST", "/api/sessions", {"workspace_id": ws["id"], "text": "把 a.txt 改成新内容"})
        self.assertEqual(st, 200)
        sid = s["id"]
        self.assertEqual(s["title"], "把 a.txt 改成新内容")
        self.assertTrue(wait_until(lambda: self.req("GET", "/api/sessions/" + sid)[1]["session"]["status"] == "waiting_approval"))
        st, detail = self.req("GET", "/api/sessions/" + sid)
        self.assertEqual(len(detail["pending"]), 1)
        aid = detail["pending"][0]["id"]
        self.assertIn("approval_requested", [x["type"] for x in detail["events"]])
        st, lst = self.req("GET", "/api/sessions?workspace=" + ws["id"])
        self.assertEqual([x["id"] for x in lst], [sid])
        self.assertEqual(self.req("POST", "/api/actions/%s/decide" % aid, {"allow": "yes"})[0], 400)
        self.assertEqual(self.req("POST", "/api/actions/%s/decide" % aid, {"allow": True})[0], 200)
        self.assertEqual(self.req("POST", "/api/actions/%s/decide" % aid, {"allow": True})[0], 409)
        self.assertTrue(self.e.rt.wait_idle(sid, 5))
        st, detail = self.req("GET", "/api/sessions/" + sid)
        self.assertEqual(detail["session"]["status"], "done")
        self.assertEqual(detail["artifacts"][0]["path"], "a.txt")
        st, arts = self.req("GET", "/api/artifacts?workspace=" + ws["id"])
        self.assertEqual([(a["path"], a["version"]) for a in arts], [("a.txt", 1)])
        # 继续对话、控制
        self.e.mock.script.append({"content": "还有什么？"})
        self.assertEqual(self.req("POST", "/api/sessions/%s/message" % sid, {"text": "谢谢"})[0], 200)
        self.assertEqual(self.req("POST", "/api/sessions/%s/message" % sid, {"text": "  "})[0], 400)
        self.assertTrue(self.e.rt.wait_idle(sid, 5))
        self.assertEqual(self.req("POST", "/api/sessions/%s/control" % sid, {"op": "explode"})[0], 400)
        self.assertEqual(self.req("POST", "/api/sessions/%s/control" % sid, {"op": "pause"})[0], 200)
        # 事件流收到了已存事件和实时事件
        self.assertTrue(wait_until(lambda: sum(1 for x in got if x["type"] == "assistant_message" and x["session_id"] == sid) >= 3, 5))
        types = [x["type"] for x in got if x["session_id"] == sid]
        for t in ("user_message", "status", "approval_requested", "approval_decided", "tool_started", "tool_result", "artifact"):
            self.assertIn(t, types)
        self.assertTrue(any(x["type"] == "assistant_delta" and x["seq"] is None for x in got))
        seqs = [x["seq"] for x in got if x["seq"] is not None]
        self.assertEqual(seqs, sorted(set(seqs)))       # 不重复、不乱序
        # 断线重连：从某个 seq 之后补发
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        c.request("GET", "/api/events?since=%d&t=%s" % (seqs[-3], self.tok))
        r = c.getresponse()
        replay = []
        while len(replay) < 2:
            line = r.fp.readline().decode("utf-8").strip()
            if line.startswith("data: "):
                replay.append(json.loads(line[6:])["seq"])
        c.close()
        self.assertEqual(replay, seqs[-2:])
        # 删除任务
        self.assertEqual(self.req("DELETE", "/api/sessions/" + sid)[0], 200)
        self.assertEqual(self.req("GET", "/api/sessions/" + sid)[0], 404)

    def test_preview_scans_only_recognizes_on_explicit_request_and_respects_versions(self):
        from pathlib import Path
        from unittest.mock import patch
        from PIL import Image
        from agent.loop import Runner
        from agent.tools import fs
        ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        for suffix, fmt in (("pdf", "PDF"), ("tif", "TIFF")):
            name = "合成 # 多页." + suffix
            path = Path(self.e.root) / name
            Image.new("RGB", (140, 180), "white").save(path, fmt, save_all=True,
                                                       append_images=[Image.new("RGB", (140, 180), "navy")])
            fs.publish(ctx, str(path))
            raw = path.read_bytes()
            url = "/api/preview?workspace=%s&path=%s&version=1" % (ctx.ws["id"], quote(name))
            with patch("agent.ocr.pdf_page_text", return_value="合成第2页") as pdf, \
                    patch("agent.ocr.frame_text", return_value="合成第2页") as tif:
                st, first = self.req("GET", url + "&page=1")
                self.assertFalse(pdf.called or tif.called, "打开预览不应自动识别")
                self.assertEqual((st, first.get("page"), first.get("pages")), (200, 1, 2))
                self.assertTrue(first["image"].startswith("data:image/jpeg;base64,"))
                st, other = self.req("GET", url + "&page=2")
                self.assertNotEqual(other["image"], first["image"])
                self.assertTrue(other["can_recognize"])
                self.assertFalse(pdf.called or tif.called)
                for invalid in ("0", "-1", "3", "1&page=2", "1.5", "0"*100, "", "1&recognize=0&recognize=1", "1&recognize=yes"):
                    self.assertEqual(self.req("GET", url + "&page=" + invalid)[0], 400, invalid)
                st, second = self.req("GET", url + "&page=2&recognize=1")
                self.assertEqual((st, second["text"]), (200, "合成第2页"))
                self.assertEqual((pdf.call_count, tif.call_count), (int(suffix == "pdf"), int(suffix == "tif")))
                self.assertEqual(path.read_bytes(), raw)
                path.write_bytes(b"changed externally")
                self.assertEqual(self.req("GET", url + "&page=2&recognize=1")[0], 409)
                self.assertEqual(pdf.call_count + tif.call_count, 1)
        self.assertFalse(self.e.mock.calls)

    def test_preview_word_and_sheets_keep_cell_boundaries_without_recognizing_images(self):
        import io
        from pathlib import Path
        from unittest.mock import patch
        from PIL import Image
        import docx, openpyxl
        base = "/api/preview?workspace=%s&path=" % self.e.ws["id"]
        root = Path(self.e.root)
        word = docx.Document()
        word.add_heading("合成审阅", 1)
        word.add_paragraph("a | b")
        cells = word.add_table(1, 3).rows[0].cells
        cells[0].text, cells[2].text = "一|二", "<b>003</b>"
        blob = io.BytesIO()
        Image.new("RGB", (500, 360), "white").save(blob, "PNG")
        word.add_picture(blob)
        word.save(root / "note.docx")
        with patch("agent.ocr.embedded_text", return_value="手动识别") as ocr:
            st, doc = self.req("GET", base + "note.docx")
            self.assertFalse(ocr.called)
            self.assertEqual((st, doc.get("can_recognize")), (200, True))
            self.assertIn("# 合成审阅", doc["text"])
            self.assertIn({"table": [["一|二", "", "<b>003</b>"]]}, doc["blocks"])
            self.assertEqual(self.req("GET", base + "note.docx&page=1")[0], 400)
            st, doc = self.req("GET", base + "note.docx&recognize=1")
            self.assertIn("手动识别", doc["text"])
            ocr.assert_called_once()
        book = openpyxl.Workbook()
        book.active.title = "合成甲"
        book.active.append(["编号", "分隔符", "金额", "公式"])
        book.active["A3"] = "000043"
        book.active["B3"] = "a\tb\nc"
        book.active["C3"] = 0
        book.active["D3"] = "=1+2"
        sheet = book.create_sheet("合成乙")
        sheet["U4"] = "超出表格预览"
        sheet["A105"] = "末行"
        book.save(root / "grid.xlsx")
        book.close()
        st, x = self.req("GET", base + "grid.xlsx")
        self.assertEqual(st, 200)
        self.assertEqual([s["name"] for s in x["sheets"]], ["合成甲", "合成乙"])
        r = x["sheets"][0]["rows"][1]
        self.assertEqual((r["number"], r["cells"][:3]), (3, ["000043", "a\tb\nc", "0"]))
        self.assertIn("未计算公式", r["cells"][3])
        self.assertTrue(x["sheets"][1]["limited"])
        self.assertIn("超出表格预览", x["text"])
        self.assertIn("末行", x["text"])
        self.assertFalse(self.e.mock.calls)

    def test_preview_failed_decode_keeps_download_but_changed_revision_is_rejected(self):
        from pathlib import Path
        from unittest.mock import patch
        from PIL import Image
        from agent.loop import Runner
        from agent.tools import fs
        ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        base = "?workspace=%s&path=scan.bmp&version=1" % ctx.ws["id"]
        p = Path(self.e.root) / "scan.bmp"
        p.write_bytes(b"BROKEN")
        fs.publish(ctx, str(p))
        st, failure = self.req("GET", "/api/preview" + base + "&page=1")
        self.assertEqual((st, failure.get("kind")), (200, "unsupported"))
        self.assertNotIn("image", failure)
        self.assertEqual(self.req("GET", "/api/file" + base + "&download=1", raw=True)[:2], (200, b"BROKEN"))
        Image.new("RGB", (160, 80), "blue").save(p)
        fs.publish(ctx, str(p))
        def replace_after_render(_img):
            p.write_bytes(b"CHANGED")
            return "data:image/jpeg;base64,invalid"
        with patch("agent.doctext.view_url", side_effect=replace_after_render):
            st, response = self.req("GET", "/api/preview" + base.replace("version=1", "version=2") + "&page=1")
        self.assertEqual(st, 409)
        self.assertNotIn("data:image", str(response))
        self.assertFalse(self.e.mock.calls)

    def test_card_reads_the_version_it_displays(self):
        from pathlib import Path
        from agent.loop import Runner
        from agent.tools import REGISTRY
        ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        name = "交接 简报.docx"
        path = Path(self.e.root) / name
        url = "?workspace=%s&path=%s" % (ctx.ws["id"], quote(name))
        data = []
        for word in ("待核对", "已核对", "已归档"):
            REGISTRY["write_docx"].handler(ctx, path=name, markdown="# " + word)
            data.append(path.read_bytes())
        for version, word in enumerate(("待核对", "已核对", "已归档"), 1):
            query = url + "&version=" + str(version)
            st, d = self.req("GET", "/api/preview" + query)
            self.assertEqual((st, d.get("kind")), (200, "docx"))
            self.assertIn(word, d["text"])
            st, body, hdr = self.req("GET", "/api/file" + query + "&download=1", raw=True)
            self.assertEqual((st, body), (200, data[version-1]))
            self.assertIn(quote(name), hdr["Content-Disposition"])
            self.assertEqual(path.read_bytes(), data[-1])
        for endpoint in ("/api/preview", "/api/file"):
            for value in ("-1", "0", "2&version=1", "1.2", "1" * 20):
                self.assertEqual(self.req("GET", endpoint + url + "&version=" + value, raw=True)[0], 400)
            self.assertEqual(self.req("GET", endpoint + url + "&version=4", raw=True)[0], 404)
        for backup in (path.parent / ".agent" / "versions").iterdir():
            if backup.read_bytes() == data[0]:
                backup.write_bytes(bytes(len(data[0])))
        path.write_bytes(b"changed")
        for endpoint in ("/api/file", "/api/preview"):
            for version in ("1", "3"):
                self.assertEqual(self.req("GET", endpoint + url + "&version=" + version, raw=True)[0], 409)
        self.assertEqual(self.req("GET", "/api/file" + url, raw=True)[:2], (200, b"changed"))
        self.assertEqual(self.req("GET", "/api/file" + url + "&version=2", raw=True)[:2], (200, data[1]))
        self.assertEqual(path.read_bytes(), b"changed")

    def test_protected_card_proof_never_grants_write_access(self):
        from agent.loop import Runner
        from agent.tools import fs
        from unittest.mock import patch
        from pathlib import Path
        ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        self.e.write("a.txt", "v1")
        path = Path(self.e.root) / "a.txt"
        fs.publish(ctx, str(path), protected=True)
        url = "?workspace=%s&path=a.txt&version=1" % ctx.ws["id"]
        self.assertEqual(self.req("GET", "/api/file" + url, raw=True)[:2], (200, b"v1"))
        self.assertIsNone(fs._own_hash(ctx, str(path)))
        other = Path(self.e.tmp) / "other"
        other.mkdir()
        (other / "a.txt").write_bytes(b"v1")
        ws = ctx.store.add_workspace("other", str(other))
        self.assertEqual(self.req("GET", "/api/preview" + url.replace(ctx.ws["id"], ws["id"]))[0], 404)
        read = fs.read_doc
        def replace(p, **kw):
            path.write_bytes(b"v2")
            return read(p, **kw)
        with patch.object(fs, "read_doc", replace):
            self.assertEqual(self.req("GET", "/api/preview" + url)[0], 409)
        self.assertEqual(self.req("GET", "/api/file" + url, raw=True)[0], 409)
        self.assertIsNone(fs._own_hash(ctx, str(path)))

    def test_run_trace_is_read_only_and_scoped(self):
        other = self.e.new_session()
        sid = self.e.new_session()
        wrong = self.e.rt.store.add_event(other, "user_message", {"text":"隔离消息"})
        turn = self.e.rt.store.add_event(sid, "user_message", {"text":"合成私密内容"})
        path = "/api/sessions/" + sid + "/trace"
        self.assertIn(self.req("GET", path, token=False)[0], (401, 403))
        self.assertEqual(self.req("GET", path + "?turn=bad")[0], 400)
        self.assertEqual(self.req("GET", path + "?turn=0")[0], 400)
        self.assertEqual(self.req("GET", path + "?turn=1&turn=2")[0], 400)
        self.assertEqual(self.req("GET", path + "?turn=" + str(wrong["seq"]))[0], 404)
        self.assertEqual(self.req("GET", "/api/sessions/nonexistent/trace")[0], 404)
        code, data = self.req("GET", path)
        self.assertEqual(code, 200)
        self.assertEqual(data["turn"], turn["seq"])
        self.assertNotIn("合成私密内容", json.dumps(data, ensure_ascii=False))
        self.assertEqual(self.e.rt.store.last_seq(), turn["seq"])
        self.assertFalse(self.e.mock.calls)

    def test_folder_excludes_only_proven_staging_files(self):
        from unittest.mock import patch
        from agent import versions
        from agent.loop import Runner
        from agent.tools import fs
        self.e.write(".agent-abcdefgh.txt", "保留")
        ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        install = versions.install
        def before_install(temp, *args, **kwargs):
            code, files = self.req("GET", "/api/files?workspace=" + self.e.ws["id"])
            self.assertEqual(code, 200)
            names = [x["name"] for x in files["items"]]
            self.assertIn(".agent-abcdefgh.txt", names)
            self.assertNotIn(os.path.basename(temp), names)
            return install(temp, *args, **kwargs)
        with patch.object(versions, "install", before_install):
            fs.write_file(ctx, "正式交接.txt", "确认")
        self.assertEqual(self.e.read("正式交接.txt"), "确认")

    def test_files_and_boundaries(self):
        wid = self.e.ws["id"]
        self.e.write("报告/q3.md", "# 三季度\n收入 100")
        self.e.write("page.html", "<script>alert(1)</script>")
        with open(os.path.join(self.e.tmp, "secret.txt"), "w") as f:
            f.write("机密数据")
        os.symlink(os.path.join(self.e.tmp, "secret.txt"), os.path.join(self.e.root, "link.txt"))
        st, d = self.req("GET", "/api/files?workspace=%s&path=." % wid)
        names = {i["name"]: i for i in d["items"]}
        self.assertTrue(names["报告"]["dir"])
        st, body, hdr = self.req("GET", "/api/file?workspace=%s&path=%s" % (wid, quote("报告/q3.md")), raw=True)
        self.assertEqual((st, body.decode("utf-8")), (200, "# 三季度\n收入 100"))
        self.assertIn("text/plain", hdr["Content-Type"])
        st, body, hdr = self.req("GET", "/api/file?workspace=%s&path=page.html" % wid, raw=True)
        self.assertIn("text/plain", hdr["Content-Type"])           # 网页文件不在界面的源下执行
        st, body, hdr = self.req("GET", "/api/file?workspace=%s&path=%s&download=1" % (wid, quote("报告/q3.md")), raw=True)
        self.assertIn("attachment", hdr["Content-Disposition"])
        for bad in ("../secret.txt", quote(os.path.join(self.e.tmp, "secret.txt")), "link.txt", "/etc/passwd"):
            st, body, _ = self.req("GET", "/api/file?workspace=%s&path=%s" % (wid, bad), raw=True)
            self.assertNotEqual(st, 200, bad)
            self.assertNotIn("机密数据", body.decode("utf-8", "replace"))
        self.assertEqual(self.req("GET", "/api/files?workspace=%s&path=.." % wid)[0], 400)
        st, pv = self.req("GET", "/api/preview?workspace=%s&path=%s" % (wid, quote("报告/q3.md")))
        self.assertEqual((pv["kind"], pv["truncated"]), ("text", False))
        self.assertIn("收入 100", pv["text"])
        self.assertEqual(self.req("GET", "/api/preview?workspace=%s&path=../secret.txt" % wid)[0], 400)
        self.assertEqual(self.req("GET", "/api/file?path=a.txt")[0], 400)

    def test_memories_schedules_kb_settings(self):
        wid = self.e.ws["id"]
        st, m = self.req("POST", "/api/memories", {"text": "汇报用万元", "workspace_id": wid})
        st, g = self.req("POST", "/api/memories", {"text": "我是财务总监", "workspace_id": None})
        st, ms = self.req("GET", "/api/memories?workspace=" + wid)
        self.assertEqual(sorted(x["text"] for x in ms["memories"]), ["我是财务总监", "汇报用万元"])
        self.assertEqual(self.req("DELETE", "/api/memories/" + m["id"])[0], 200)
        self.assertEqual(len(self.req("GET", "/api/memories?workspace=" + wid)[1]["memories"]), 1)

        st, body = self.req("POST", "/api/schedules", {"workspace_id": wid, "prompt": "写日报", "when": "明天早上"})
        self.assertEqual(st, 400)
        self.assertIn("看不懂时间规则", body["error"])
        st, sc = self.req("POST", "/api/schedules", {"workspace_id": wid, "prompt": "写日报", "when": "每天 18:00"})
        self.assertEqual((st, sc["enabled"]), (200, True))
        self.assertGreater(sc["next_run"], time.time())
        st, sc2 = self.req("PATCH", "/api/schedules/" + sc["id"], {"enabled": False})
        self.assertFalse(sc2["enabled"])
        self.assertEqual(len(self.req("GET", "/api/schedules?workspace=" + wid)[1]), 1)
        self.assertEqual(self.req("DELETE", "/api/schedules/" + sc["id"])[0], 200)

        self.e.write("资料/手册.txt", "错误码 E-42 表示电源故障。")
        st, r = self.req("POST", "/api/kb", {"workspace_id": wid, "path": "资料"})
        self.assertEqual(r["indexed"], 1)
        st, docs = self.req("GET", "/api/kb?workspace=" + wid)
        self.assertEqual(docs[0]["path"], "资料/手册.txt")
        self.assertEqual(self.req("DELETE", "/api/kb/" + docs[0]["id"])[0], 200)
        self.assertEqual(self.req("GET", "/api/kb?workspace=" + wid)[1], [])
        self.assertEqual(self.req("POST", "/api/kb", {"workspace_id": wid, "path": "../"})[0], 400)

        st, s = self.req("GET", "/api/settings")
        self.assertTrue(s["config"]["endpoints"][0]["api_key"].startswith("••••"))
        self.assertNotIn("sk-secret", json.dumps(s))
        tools = {t["name"]: t for t in s["tools"]}
        self.assertEqual((tools["delete_file"]["risk"], tools["delete_file"]["setting"]), ("delete", "default"))
        # 回传打码的密钥：保留原值
        ep = dict(s["config"]["endpoints"][0], model="m2")
        self.assertEqual(self.req("POST", "/api/settings", {"endpoints": [ep], "approval_mode": "full"})[0], 200)
        self.assertEqual(self.e.rt.cfg.get("endpoints")[0]["api_key"], "sk-secret-123456")
        self.assertEqual(self.e.rt.cfg.get("endpoints")[0]["model"], "m2")
        self.assertEqual(self.e.rt.cfg.get("approval_mode"), "full")
        self.assertEqual(self.req("POST", "/api/settings", {"approval_mode": "yolo"})[0], 400)
        self.assertEqual(self.req("POST", "/api/settings", {"home": "/tmp"})[0], 400)
        self.assertEqual(self.req("POST", "/api/settings/tool", {"tool": "run_python", "setting": "deny"})[0], 200)
        self.assertEqual(self.e.rt.store.tool_setting("run_python"), "deny")
        self.assertEqual(self.req("POST", "/api/settings/tool", {"tool": "run_python", "setting": "maybe"})[0], 400)
        st, ping = self.req("POST", "/api/settings/test")
        self.assertEqual((st, ping[0]["ok"]), (200, True))
        self.assertEqual(self.req("GET", "/api/skills")[0], 200)
        st, tpl = self.req("GET", "/api/templates")
        self.assertEqual(st, 200)
        self.assertIsInstance(tpl, list)
        st, audit = self.req("GET", "/api/audit?limit=5")
        self.assertIsInstance(audit, list)
        self.assertEqual(self.req("DELETE", "/api/workspaces/" + wid)[0], 200)
        self.assertTrue(os.path.isdir(self.e.root))           # 只删记录


if __name__ == "__main__":
    unittest.main()
