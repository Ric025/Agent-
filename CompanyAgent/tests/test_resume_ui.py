"""从本机的 /resume 找任务，再输入“继续”才执行；用临时目录重启真正的应用进程。"""
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from fake_openai import FakeOpenAI
from helpers import ApiCase, APP, HAS_LG, wait_until
from agent import browser, instance
from agent.config import Config


class ResumeList(ApiCase):
    def test_returns_only_resumable_tasks_across_folders_and_modes(self):
        store = self.e.rt.store
        other = store.add_workspace("另一个工作区", os.path.join(self.e.tmp, "other"))

        def add(status, queued=False, **kwargs):
            sid = store.add_session(kwargs.pop("wid", self.e.ws["id"]), **kwargs)["id"]
            store.set_session(sid, status=status)
            if queued:
                store.x("INSERT INTO message_queue VALUES(?,?,?,?)", ("q_" + sid, sid, '{"text":"B"}', 1))
            return sid

        paused = add("paused", mode="hspace", wid=other["id"])
        failed = add("failed")
        done = add("done", queued=True)
        idle = add("idle", queued=True)
        for status in ("done", "idle", "running", "waiting_approval", "waiting_input", "cancelled"):
            add(status, queued=status not in ("done", "idle"))
        add("paused", kind="sub", parent_id=paused)
        code, rows = self.req("GET", "/api/sessions?recoverable=1")
        self.assertEqual(code, 200)
        self.assertEqual({s["id"] for s in rows}, {paused, failed, done, idle})
        self.assertEqual({s["id"]: s["queue_count"] for s in rows}, {paused: 0, failed: 0, done: 1, idle: 1})
        self.assertEqual([s["id"] for s in self.req("GET", "/api/sessions?recoverable=1&mode=hspace")[1]], [paused])
        self.assertGreater(len(self.req("GET", "/api/sessions")[1]), len(rows))


@unittest.skipUnless(HAS_LG and importlib.util.find_spec("playwright"), "需要正式内核、Playwright 和本机浏览器")
class RestartInBrowser(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        # ignore_cleanup_errors：Windows 上浏览器刚退出时资料目录里的文件还占着，删不掉不算这个测试没过
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "data"
        self.workspace = Path(tmp.name) / "工作区"
        self.workspace.mkdir()
        self.cfg = Config(str(self.home))
        self.cfg.update({"kernel": "langgraph", "endpoints": [], "default_folder": str(self.workspace),
                         "memory": {"auto": False}, "browser": {"enabled": False}})
        try:
            exe, _ = browser.pick_browser(self.cfg)
        except browser.BrowserError as err:
            self.skipTest(str(err))
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        self.chrome = pw.chromium.launch(headless=True, executable_path=exe)
        self.addCleanup(self.chrome.close)
        self.proc = None
        self.page = None
        self.addCleanup(self.kill_app)

    def start_app(self, mock_delay=None):
        args = [sys.executable, "-m", "agent", "--no-open", "--home", str(self.home), "--port", "18819"]
        env = dict(os.environ, COMPANYAGENT_SITE="", LANGSMITH_TRACING="false", ANONYMIZED_TELEMETRY="FALSE")
        if mock_delay is not None:
            args.append("--mock")
            env["CA_MOCK_DELAY"] = str(mock_delay)
        self.proc = subprocess.Popen(args, cwd=APP, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)

        def port():
            try:
                info = json.loads((self.home / instance.INSTANCE_FILE).read_text())
                return info["pid"] == self.proc.pid and info["port"]
            except (OSError, ValueError):
                return False

        app_port = wait_until(port, 60)             # Windows 构建机上程序起得慢（杀毒软件要扫一遍）
        self.assertTrue(app_port, "临时应用没有启动")
        self.token = (self.home / "token").read_text().strip()
        self.base = "http://127.0.0.1:%d" % app_port
        self.page = self.chrome.new_page()
        self.page.set_default_timeout(7000)
        self.page.goto(self.base + "/?t=" + self.token)
        self.page.locator("#home-input").wait_for()

    def kill_app(self):
        if self.page is not None:
            self.page.close()
            self.page = None
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)

    def api(self, method, path, body=None):
        res = self.page.request.fetch(self.base + path, method=method, data=body, headers={"X-Token": self.token})
        self.assertTrue(res.ok, res.text())
        return res.json()

    def submit(self, text, which="composer"):
        field = self.page.locator("#" + which + "-input")
        field.fill(text)
        field.press("Enter")

    def test_resume_select_then_continue_after_kill_drains_queue_once(self):
        self.start_app(mock_delay=5)
        api, submit = self.api, self.submit
        wid = api("GET", "/api/state")["workspaces"][0]["id"]
        other = api("POST", "/api/sessions", {"workspace_id": wid, "mode": "hspace", "text": "另一个任务"})["id"]
        sid = api("POST", "/api/sessions", {"workspace_id": wid, "text": "核对材料"})["id"]
        path = "/api/sessions/" + sid
        for text in ("生成摘要", "整理清单"):
            self.assertTrue(api("POST", path + "/message", {"text": text})["queued"])
        # 等原任务真的执行过一步再强制终止，检查重启后不会重复执行。
        self.assertTrue(wait_until(lambda: any(e["type"] == "tool_result" for e in api("GET", path)["events"]), 15))
        self.kill_app()
        self.start_app(mock_delay=0)
        page = self.page
        self.assertEqual(api("GET", path)["session"]["status"], "paused")
        submit("/resume", "home")
        choice = page.locator("#slash-card button").filter(has_text="核对材料")
        choice.click()
        page.locator("#composer-queue .queue-item").first.wait_for()
        self.assertEqual(api("GET", path)["session"]["status"], "paused")
        self.assertEqual(api("GET", "/api/sessions/" + other)["session"]["status"], "paused")
        submit("继续")
        def finished():
            d = api("GET", path)
            texts = [e["payload"]["text"] for e in d["events"] if e["type"] == "user_message"]
            return d if d["session"]["status"] == "done" and not d["queue"] and len(texts) >= 3 else False
        result = wait_until(finished, 25)
        if not result:
            # 这个测试在 Windows 构建机上偶尔不过（5 轮里 2 轮），原因还没查清：不过的时候把当时的样子打出来
            d = api("GET", path)
            tail = [(e["type"], str((e.get("payload") or {}).get("text") or (e.get("payload") or {}).get("content") or "")[:60])
                    for e in d["events"][-8:]]
            self.fail("继续后没有做完所有排队消息：状态 %s，还排着 %d 条，最后几条记录 %s"
                      % (d["session"]["status"], len(d["queue"]), tail))
        events = result["events"]
        self.assertEqual([e["payload"]["text"] for e in events if e["type"] == "user_message"],
                         ["核对材料", "生成摘要", "整理清单"])
        self.assertEqual(len([e for e in events if e["type"] == "tool_started"]), 3)
        self.assertEqual(len(api("GET", "/api/sessions")), 2)
        page.wait_for_function("() => document.querySelector('#task-status').innerText.includes('已完成')")
        self.assertNotIn("输入“继续”接着做", page.locator("#toasts").text_content())
        self.assertNotIn("这个任务已暂停", page.locator("#timeline").inner_text())
        # 只剩一条时直接找回跨模式的对话，同样等待第二步。
        submit("/resume")
        page.wait_for_function("id => location.hash.endsWith('/' + id)", arg=other)
        other_path = "/api/sessions/" + other
        page.locator("#task-banner button").filter(has_text="继续").wait_for()
        self.assertEqual(api("GET", other_path)["session"]["status"], "paused")

        # 另一个窗口先恢复并做完，本窗口的确认仍是控制指令。
        api("POST", other_path + "/control", {"op": "resume"})
        page.locator("#task-status").filter(has_text="已完成").wait_for(state="attached")
        def confirm_request(response):
            return (response.request.method == "POST" and
                    any(response.url.endswith(other_path + suffix) for suffix in ("/control", "/message")))
        with page.expect_response(confirm_request) as confirmed:
            submit("继续")
        self.assertTrue(confirmed.value.url.endswith("/control"), confirmed.value.url)
        self.assertEqual([e["payload"]["text"] for e in api("GET", other_path)["events"]
                          if e["type"] == "user_message"], ["另一个任务"])
        page.locator("#task-status").filter(has_text="已完成").wait_for(state="attached")

        # 确认只消费一次；已经完成的普通对话仍然可以发送同样的文字。
        with page.expect_response(confirm_request) as ordinary:
            submit("继续")
        self.assertTrue(ordinary.value.url.endswith("/message"), ordinary.value.url)

    def test_restart_at_login_handoff_rejects_delayed_click_and_drains_fifo(self):
        self.check_restart_at_handoff("password")

    def test_restart_at_verification_handoff_rejects_delayed_click_and_drains_fifo(self):
        self.check_restart_at_handoff("check")

    def test_restart_after_employee_seizes_page_restores_original_card_and_fifo(self):
        self.check_restart_at_handoff("manual")

    def check_restart_at_handoff(self, what):
        from websites import Site

        login = what == "password"
        manual = what == "manual"
        tasks = ["检查 OA 登录状态" if login else "查阅 OA 报销记录", "核对报销清单", "整理会议材料"]
        uncertain = "原网页已关闭，无法确认是否登录。" if login else "原网页已关闭，无法确认是否通过验证。"
        office = Site()
        self.addCleanup(office.close)
        target = office.url({"password": "/login", "check": "/gate", "manual": "/table"}[what])
        service = FakeOpenAI("本地模型")
        self.addCleanup(service.close)
        before_handoff = threading.Event()
        request_handoff = threading.Event()
        self.addCleanup(request_handoff.set)

        def wait_for_queue():
            before_handoff.set()
            return request_handoff.wait(30)

        def tool(call_id, name, **args):
            return 200, {"role": "assistant", "content": "", "tool_calls": [{
                "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

        def reply(text):
            return 200, {"role": "assistant", "content": text}

        def answer(body):
            if not body.get("stream"):
                return FakeOpenAI.answer(service, body)
            messages = body["messages"]
            user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            last = messages[-1]
            result = last.get("tool_call_id")
            if tasks[0] in user:
                if not result:
                    if login or manual:
                        return tool("open-oa", "browser_open", url=target)
                    if wait_for_queue():
                        return tool("office-handoff", "browser_open", url=target)
                    return reply("等待排队消息超时")
                if result == "open-oa":
                    if manual:
                        if not request_handoff.is_set():
                            wait_for_queue()
                            return reply("这条是接手前的过期回复")
                        if any("无法核实原任务网页" in str(m["content"]) for m in messages if m["role"] == "system"):
                            return tool("check-page", "browser_look")
                        return reply("缺少原网页已丢失的交接结果")
                    ref = re.search(r'"密码" \[ref=(\w+)\]', last["content"])
                    if not ref:
                        return reply("没有找到 OA 密码框")
                    if not wait_for_queue():
                        return reply("等待排队消息超时")
                    # 使用无意义的测试占位符来触发密码框交还，不输入任何实际凭据。
                    return tool("office-handoff", "browser_do", action="type", ref=ref[1], text="TEST")
                if result == "office-handoff":
                    return tool("check-page", "browser_look")
                if result == "check-page" and "还没有打开网页" in last["content"]:
                    return reply(uncertain)
            elif tasks[1] in user:
                if not result:
                    return tool("confirm-list", "ask_user", question="请选清单版本", options=["本月", "上月"])
                if result == "confirm-list" and "本月" in last["content"]:
                    return reply("已核对本月清单")
            elif tasks[2] in user:
                return reply("已整理会议材料")
            return reply("意外的工具结果或回答")

        service.answer = answer
        self.cfg.update({"endpoints": [service.endpoint(kind="openai")], "model": {"caps": {"tools": True}},
                         "tools": {"lazy": "off"}, "chat": {"busy_input": "queue"},
                         "browser": {"enabled": True, "allow_local": True, "allowed_domains": ["127.0.0.1"]}})
        self.start_app()
        self.submit(tasks[0], "home")
        self.assertTrue(before_handoff.wait(60), "模型没有到达人工接管之前的步骤")
        sid, = [s["id"] for s in self.api("GET", "/api/sessions")]
        path = "/api/sessions/" + sid
        state_path = "/api/browser/state?session_id=" + sid
        for pos, task in enumerate(tasks[1:], 1):
            with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path + "/message")) as sent:
                self.submit(task)
            receipt = sent.value.json()
            self.assertEqual((receipt["queued"], receipt["position"]), (True, pos))
        self.assertEqual([r["text"] for r in self.api("GET", path)["queue"]], tasks[1:])
        if manual:
            with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path + "/takeover")):
                self.page.get_by_role("button", name="我来操作", exact=True).click()
        request_handoff.set()

        # 保留员工真的点击按钮时发出的请求，模拟它在窗口关闭前发出、重启后才到。
        done = self.page.locator("#wp-handoff button").filter(has_text="我做完了，继续")
        done.wait_for()
        pending = self.api("GET", path)
        self.assertEqual(pending["session"]["status"], "waiting_input")
        card, = [e for e in pending["events"] if e["type"] == "question"]
        question = card["payload"]
        self.assertEqual((question["kind"], question["what"], question["url"]), ("human_check", what, target))
        self.assertEqual(self.api("GET", state_path)["url"], target)

        def capture(route):
            if route.request.method == "POST":
                route.abort()
            else:
                route.continue_()

        self.page.route("**" + path + "/*", capture)
        with self.page.expect_request(lambda req: req.method == "POST" and path + "/" in req.url) as clicked:
            done.click()
        old_path = urlsplit(clicked.value.url).path
        old_body = clicked.value.post_data_json
        self.api("POST", "/api/browser/close")
        self.assertFalse(self.api("GET", state_path)["open"])
        self.assertEqual(self.api("GET", path)["session"]["status"], "waiting_input")
        self.kill_app()
        # Popen.kill 在 Windows 使用 TerminateProcess(exitcode=1)，其他平台使用 SIGKILL。
        self.assertEqual(self.proc.returncode, 1 if os.name == "nt" else -signal.SIGKILL)
        model_calls = len(service.chats())
        self.start_app()

        self.submit("/resume", "home")
        self.page.wait_for_function("id => location.hash.endsWith('/' + id)", arg=sid)
        self.page.locator("#composer-queue .queue-item").nth(1).wait_for()

        def check_click_has_no_effect(status, expected_queue):
            before = self.api("GET", path)
            self.assertEqual(before["session"]["status"], status)
            self.assertEqual([r["text"] for r in before["queue"]], expected_queue)
            receipt = self.api("POST", old_path, old_body)
            after = self.api("GET", path)
            self.assertEqual(after["session"]["status"], status)
            self.assertEqual(after["events"], before["events"])
            self.assertEqual(after["queue"], before["queue"])
            self.assertEqual(receipt, {"ok": True, "applied": False})

        session = self.api("GET", path)
        self.assertEqual(session["session"]["status"], "waiting_input")
        self.assertEqual(session["session"]["meta"]["handoff_detached"], card["seq"])
        self.assertEqual([r["text"] for r in session["queue"]], tasks[1:])
        check_click_has_no_effect("waiting_input", tasks[1:])
        self.assertEqual(len(service.chats()), model_calls, "找回或迟到的点击启动了任务")
        self.assertEqual(self.page.locator(".hc-card").count(), 1)
        browser_state = self.api("GET", state_path)
        self.assertEqual((browser_state["open"], browser_state["url"], browser_state["frame"]), (False, "", 0))
        self.submit("继续")
        self.assertEqual(self.api("GET", path)["events"], session["events"])
        self.assertEqual(len(service.chats()), model_calls)
        self.assertEqual(self.api("GET", path)["queue"], session["queue"])
        done = self.page.locator(".hc-card button").filter(has_text="我做完了，继续")
        with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(old_path)) as returned:
            done.click()
        self.assertTrue(returned.value.json()["applied"])

        # 第二项等另一个问题：同一任务里的旧网页按钮也不能回答它。
        choice = self.page.get_by_role("button", name="本月", exact=True)
        choice.wait_for(timeout=20000)
        check_click_has_no_effect("waiting_input", tasks[2:])
        choice.click()

        def finished():
            d = self.api("GET", path)
            completed = [e for e in d["events"] if e["type"] == "assistant_message" and not e["payload"].get("tool_calls")]
            if len(completed) >= len(tasks) and d["session"]["status"] == "done" and not d["queue"]:
                return d["events"]

        events = wait_until(finished, 20)
        self.assertTrue(events, "原任务和两条排队消息没有全部完成")
        timeline = []
        for ev in events:
            if ev["type"] == "user_message":
                timeline.append(ev["payload"]["text"])
            elif ev["type"] == "assistant_message" and not ev["payload"].get("tool_calls"):
                timeline.append(ev["payload"]["content"])
        self.assertEqual(timeline, [tasks[0], uncertain, tasks[1], "已核对本月清单", tasks[2], "已整理会议材料"])
        tools = [e["payload"] for e in events if e["type"] == "tool_result"]
        initial = {"password": [("browser_open", True), ("browser_do", False)],
                   "manual": [("browser_open", True)], "check": [("browser_open", False)]}[what]
        self.assertEqual([(p["tool"], p["ok"]) for p in tools], initial + [("browser_look", False), ("ask_user", True)])
        if manual:
            returned, = [e["payload"] for e in events if e["type"] == "notice" and e["payload"].get("handoff_result")]
            self.assertEqual((returned["question_seq"], returned["handoff_result"]), (card["seq"], "closed"))
            self.assertIn("无法核实", returned["text"])
        else:
            self.assertRegex(tools[-3]["content"], "无法核实|未确认|没有确认|无法确认")
        self.assertNotIn(question["title"], tools[-2]["content"])
        answers = [e["payload"] for e in events if e["type"] == "answer"]
        self.assertEqual([(a["call_id"], a["text"]) for a in answers], [(question["call_id"], "我做完了，继续"), ("confirm-list", "本月")])
        self.assertEqual((answers[0]["question_seq"], answers[0]["source"]), (card["seq"], "card"))
        check_click_has_no_effect("done", [])
        self.assertEqual([s["id"] for s in self.api("GET", "/api/sessions")], [sid])

    def test_automatic_compression_and_queue_survive_page_reload(self):
        self._reload_while_summarizing(automatic=True)

    def test_manual_compression_and_queue_survive_page_reload(self):
        self._reload_while_summarizing(automatic=False)

    def _reload_while_summarizing(self, automatic):
        from agent.context import COMPRESS_PROMPT
        service = FakeOpenAI("本地摘要服务")
        self.addCleanup(service.close)
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def answer(body):
            first = (body.get("messages") or [{}])[0].get("content")
            if COMPRESS_PROMPT in str(first):
                started.set()
                release.wait(35)
                return 200, {"role": "assistant", "content": "摘要：本轮已核对。"}
            if not body.get("stream"):
                return FakeOpenAI.answer(service, body)
            return 200, {"role": "assistant", "content": "这是本轮核对结果。" * (200 if automatic else 1)}

        service.answer = answer
        self.cfg.update({"endpoints": [service.endpoint(kind="openai", context_window=18432)],
                         "model": {"timeout": 50, "max_output": 2048, "retries": 0, "caps": {"tools": True}}})
        self.start_app()
        api, page = self.api, self.page
        wid = api("GET", "/api/state")["workspaces"][0]["id"]
        sid = api("POST", "/api/sessions", {"workspace_id": wid, "text": "记住本轮要求。"})["id"]
        path = "/api/sessions/" + sid
        page.goto(self.base + "/?t=" + self.token + "#/task/" + sid)
        page.locator("#composer-input").wait_for()
        self.assertTrue(wait_until(lambda: api("GET", path)["session"]["status"] == "done", 15))
        if automatic:
            for i in range(12):
                api("POST", path + "/message", {"text": "核对第%d轮。" % i + "简短回答。" * 280})
                self.assertTrue(wait_until(lambda: started.is_set() or
                                           api("GET", path)["session"]["status"] == "done", 12))
                if started.is_set():
                    break
        else:
            self.assertTrue(api("POST", path + "/control", {"op": "compact"})["started"])
        self.assertTrue(started.wait(6))
        live = page.locator(".compact-live")
        live.wait_for()
        self.assertIn("自动接着做" if automatic else "腾地方", live.inner_text())
        for text in ("排队甲", "排队乙"):
            self.assertTrue(api("POST", path + "/message", {"text": text})["queued"])
        page.reload()
        page.locator("#composer-input").wait_for()
        live.locator(".steps-time").wait_for(timeout=3500)
        self.assertIn("自动接着做" if automatic else "腾地方", live.inner_text())
        self.assertEqual(page.locator("#composer-queue .queue-item").count(), 2)
        release.set()

        def drained():
            data = api("GET", path)
            sent = [e["payload"]["text"] for e in data["events"] if e["type"] == "user_message"]
            return (data if sent[-2:] == ["排队甲", "排队乙"] and not data["queue"]
                    and data["session"]["status"] == "done" else None)

        data = wait_until(drained, 20)
        self.assertTrue(data)
        self.assertEqual(sum(e["type"] == "user_message" and e["payload"]["text"].startswith("排队")
                             for e in data["events"]), 2)
        live.wait_for(state="detached")
        self.assertFalse(any(e["type"] == "compact" and e["payload"].get("automatic") for e in data["events"]))
        page.reload()
        page.locator("#composer-input").wait_for()
        self.assertEqual(live.count(), 0)
        card = page.locator(".summary-block").first
        card.wait_for(timeout=5500)
        self.assertFalse(card.locator(".sum-stats").is_visible())
        card.locator("summary").click()
        stats = card.locator(".sum-stats").inner_text()
        self.assertRegex(stats, r"整理了 \d+ 条消息")
        self.assertRegex(stats, r"上下文估算 [\d,]+ → [\d,]+ token")
        self.assertIn("请求 1 次", stats)
        self.assertIn("本轮已核对", card.locator(".md").inner_text())
        self.assertGreaterEqual(card.locator(".sum-stats span").count(), 3)
        self.assertTrue(card.locator(".sum-stats span").evaluate_all(
            "items => items.every(i => i.clientHeight <= parseFloat(getComputedStyle(i).lineHeight) + 1)"))
        self.assertFalse(card.evaluate("el => el.scrollWidth > el.clientWidth + 16"))

    def test_model_503_then_restart_preserves_file_and_queued_messages(self):
        tasks = ["写一份交接记录", "核对第二项", "核对第三项"]
        filename = "交接记录.txt"
        content = "已经写入一次"
        service = FakeOpenAI("本地模型")
        self.addCleanup(service.close)
        reached_tool_result = threading.Event()
        deliver_503 = threading.Event()
        self.addCleanup(deliver_503.set)
        online = threading.Event()

        def answer(body):
            if not body.get("stream"):
                return FakeOpenAI.answer(service, body)  # 启动时的能力探测
            messages = body["messages"]
            last_user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
            task = next(t for t in tasks if t in last_user)
            if task == tasks[0] and messages[-1]["role"] != "tool":
                return 200, {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "write-record", "type": "function", "function": {"name": "write_file",
                    "arguments": json.dumps({"path": filename, "content": content})}}]}
            if not online.is_set():
                reached_tool_result.set()
                deliver_503.wait(20)
                return 503, "temporary model outage"
            return 200, {"role": "assistant", "content": "已完成：" + task}

        service.answer = answer
        self.cfg.update({"endpoints": [service.endpoint(kind="openai")],
                         "budgets": {"reconnect_seconds": 2},  # 先实际重连，持续失联后再强杀并从 UI 继续
                         "model": {"retries": 0, "timeout": 35, "caps": {"tools": True}}})
        self.start_app()
        self.submit(tasks[0], "home")
        self.assertTrue(reached_tool_result.wait(18), "模型没有收到写文件的结果")
        sessions = self.api("GET", "/api/sessions")
        self.assertEqual(len(sessions), 1)
        sid = sessions[0]["id"]
        path = "/api/sessions/" + sid
        for pos, task in enumerate(tasks[1:], 1):
            self.submit(task)
            self.assertTrue(wait_until(lambda: len(self.api("GET", path)["queue"]) == pos, 5))
        file = self.workspace / filename
        results = [e["payload"] for e in self.api("GET", path)["events"] if e["type"] == "tool_result"]
        self.assertEqual([r["tool"] for r in results if r["ok"]], ["write_file"], results)
        self.assertEqual(file.read_text(encoding="utf-8"), content)
        written_at = file.stat().st_mtime_ns
        deliver_503.set()
        self.assertTrue(wait_until(lambda: self.api("GET", path)["session"]["status"] in ("paused", "failed"), 20),
                        "模型返回 503 后任务没有停下")
        reason = self.api("GET", path)["session"]["meta"]["reason"]
        self.assertIn("HTTP 503", reason)
        self.assertNotIn("无法处理的内容", reason)
        self.assertNotIn("temporary model outage", reason)
        self.kill_app()
        online.set()
        previous_calls = len(service.chats())
        self.start_app()

        self.submit("/resume", "home")
        self.page.wait_for_function("id => location.hash.endsWith('/' + id)", arg=sid)
        self.page.locator("#composer-queue .queue-item").nth(1).wait_for()
        pending = self.api("GET", path)
        self.assertIn(pending["session"]["status"], ("paused", "failed"))
        self.assertEqual([row["text"] for row in pending["queue"]], tasks[1:])
        self.assertEqual(len(service.chats()), previous_calls, "找回任务时又调用了模型")

        self.submit("继续")

        def finished():
            detail = self.api("GET", path)
            finals = [e["payload"]["content"] for e in detail["events"]
                      if e["type"] == "assistant_message" and not e["payload"].get("tool_calls")]
            if detail["session"]["status"] == "done" and not detail["queue"] and len(finals) >= len(tasks):
                return detail["events"], finals

        result = wait_until(finished, 25)
        self.assertTrue(result, "恢复后没有完成原任务和所有排队消息")
        events, finals = result
        self.assertEqual(finals, ["已完成：" + t for t in tasks])
        self.assertEqual([e["payload"]["text"] for e in events if e["type"] == "user_message"], tasks)
        self.assertEqual([e["payload"]["tool"] for e in events if e["type"] == "tool_started"], ["write_file"])
        self.assertEqual(file.read_text(encoding="utf-8"), content)
        self.assertEqual(file.stat().st_mtime_ns, written_at)
        self.assertEqual([s["id"] for s in self.api("GET", "/api/sessions")], [sid])

