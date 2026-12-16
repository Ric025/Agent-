"""网页面板（docs/操控电脑.md 第 9 节）：在程序里看 Agent 操作的网页，自己点、滚、打字、输网址，弹框交给用户。

要 playwright 和一个浏览器（无界面）；没有就跳过要浏览器的那几组。本机起 tests/websites.py 的小网站，browser.allow_local 打开。"""
from __future__ import annotations
import base64, http.client, importlib.util, json, os, time, unittest
from unittest.mock import patch

from helpers import Case, ApiCase, wait_until
from agent import browser as bmod
from agent.tools import load_all
from agent.tools import browser as btools
load_all()

HAS_PW = importlib.util.find_spec("playwright") is not None
PW_SKIP = "没有安装 playwright"


class Pure(unittest.TestCase):
    def test_resized_cast_checks_jpeg_before_replacing_the_frame(self):
        # 实际遇到的过渡帧：CDP 已报新视口，JPEG 仍可能是旧比例，或少了底部 87 像素。
        from unittest.mock import Mock
        driver = bmod.PlaywrightDriver(None, None)
        driver.headless = True
        driver.responsive = lambda t: True
        page = Mock(viewport_size={"width": 1300, "height": 900})
        page.is_closed.return_value = False
        cdp = page.context.new_cdp_session.return_value
        cdp.send.return_value = {"windowId": 1}
        received = []
        self.assertTrue(driver.cast({"page": page}, lambda data, meta: received.append(data), (1300, 900)))
        event, push = cdp.on.call_args.args
        self.assertEqual(event, "Page.screencastFrame")
        sizes = {b"old": (1300, 873), b"full": (1300, 900), b"late": (1300, 813),
                 b"scaled": (650, 450), b"rounded": (649, 449), b"narrow": (612, 450)}
        with patch("agent.ocr.image_size", side_effect=sizes.__getitem__):
            for i, data in enumerate(sizes):
                push({"sessionId": i, "metadata": {"deviceWidth": 1300, "deviceHeight": 900},
                      "data": base64.b64encode(data).decode("ascii")})
        self.assertEqual(received, [b"full", b"scaled", b"rounded"])
        self.assertEqual([c.args[1]["sessionId"] for c in cdp.send.call_args_list
                          if c.args[0] == "Page.screencastFrameAck"], list(range(len(sizes))))

    def test_reconnect_ignores_late_frames_and_retries_only_while_waiting(self):
        # 静止页面或第一帧被裁切后，只有面板有人看才短暂重订阅。绝不轮询网页截图。
        from unittest.mock import Mock
        manager = bmod.BrowserManager(None)
        sid = "local"
        tab = manager.tabs[sid] = bmod.Tab(sid, {})
        driver = manager.driver = Mock(spec=["cast", "uncast", "pump"])
        driver.cast.return_value = True
        manager.watch(sid)
        manager.set_size(sid, 1280, 860)
        with patch("agent.browser.time.monotonic") as clock:
            clock.return_value = 100.0
            manager._tick()
            first = driver.cast.call_args.args[1]
            manager.set_size(sid, 1320, 960)
            manager.set_size(sid, 1280, 860)
            first(b"old", {})
            self.assertNotIn(sid, manager.frames)
            manager._tick()
            self.assertEqual(driver.uncast.call_count, 1)
            second = driver.cast.call_args.args[1]
            # 不误断其它时候的流；同一尺寸只有一次无首帧重试。
            clock.return_value = 100.35
            manager._tick()
            self.assertEqual(driver.uncast.call_count, 1)
            clock.return_value = 103.0
            manager._tick()
            self.assertEqual(driver.uncast.call_count, 2)
            second(b"late", {})
            self.assertNotIn(sid, manager.frames)
            current = driver.cast.call_args.args[1]
            clock.return_value = 150.0
            manager._tick()
            self.assertEqual(driver.uncast.call_count, 2)
            current(b"current", {})
            self.assertEqual(manager.frames[sid]["jpeg"], b"current")
            manager.set_size(sid, 1290, 868)
            manager._tick()
            self.assertEqual(driver.uncast.call_count, 3)
            driver.cast.call_args.args[1](b"ready", {})
            clock.return_value = 170.0
            manager._tick()
            self.assertEqual(driver.uncast.call_count, 3)
            manager.unwatch(sid)
            driver.reset_mock()
            manager._tick()
            driver.cast.assert_not_called()
            self.assertIs(manager.tabs[sid], tab)

    def test_normalize(self):
        n = bmod.normalize_user_url
        self.assertEqual(n("https://oa.example.com/x"), "https://oa.example.com/x")
        self.assertEqual(n("oa.example.com/a b"), "https://www.baidu.com/s?wd=oa.example.com/a%20b")     # 有空格：当成要搜的
        self.assertEqual(n("oa.example.com"), "https://oa.example.com")
        self.assertEqual(n("localhost:3000"), "http://localhost:3000")
        self.assertEqual(n("10.0.0.5:8080/oa"), "http://10.0.0.5:8080/oa")
        self.assertEqual(n("天气 上海"), "https://www.baidu.com/s?wd=%E5%A4%A9%E6%B0%94%20%E4%B8%8A%E6%B5%B7")
        self.assertTrue(n("javascript:alert(1)").startswith("https://www.baidu.com/s?wd="))
        self.assertTrue(n("file:///etc/passwd").startswith("https://www.baidu.com/s?wd="))

        class C:
            def get(self, *k, **kw):
                return "https://cn.bing.com/search?q={q}" if k == ("browser", "search_url") else kw.get("default")
        self.assertEqual(n("报销", C()), "https://cn.bing.com/search?q=%E6%8A%A5%E9%94%80")
        with self.assertRaises(bmod.BrowserError):
            n("  ")

    def test_headless_mode(self):
        class C:
            def __init__(self, view, headless=False):
                self.v = {"view": view, "headless": headless}

            def get(self, a, b, default=None):
                return self.v.get(b, default)
        self.assertTrue(bmod.headless_mode(C("panel")))
        self.assertFalse(bmod.headless_mode(C("window")))
        self.assertTrue(bmod.headless_mode(C("window", headless=True)))

    def test_human_check(self):
        class T:
            def __init__(self, title, snap):
                self.title, self.snap = title, snap
        self.assertTrue(btools.human_check(T("Just a moment...", "- heading \"请稍候\"")))
        self.assertTrue(btools.human_check(T("登录", "- text: 请拖动滑块完成验证")))
        self.assertFalse(btools.human_check(T("费用报销", "- textbox \"事由\"")))
        # 正文很后面提到"验证码"不算（只看开头 60 行）
        self.assertFalse(btools.human_check(T("制度", "\n".join(["- paragraph: 第%d条" % i for i in range(80)] + ["- text: captcha"]))))
        # 网址本身就是验证页
        t = T("https://www.google.com/sorry/index?continue=…", "- text: Our systems have detected unusual traffic")
        t.url = "https://www.google.com/sorry/index?continue=x"
        self.assertTrue(btools.human_check(t))
        t2 = T("地图", "- textbox \"搜索\"")
        t2.url = "https://www.google.com/maps/dir//Hwy+407"
        self.assertFalse(btools.human_check(t2))


class HandoffRecovery(Case):
    def test_restart_before_fresh_read_keeps_original_action_unconfirmed(self):
        for answer_already_saved in (False, True):
            with self.subTest(answer_already_saved=answer_already_saved):
                e = self.env()
                sid = e.new_session()
                rt, store = e.rt, e.rt.store
                rt.emit(sid, "user_message", {"text": "继续核实本机登录页"})
                call = {"id": "web1", "name": "browser_do", "arguments": {"action": "click", "ref": "e2"}}
                rt.emit(sid, "assistant_message", {"content": "", "tool_calls": [call]})
                a = store.add_action(sid, 0, call["id"], call["name"], call["arguments"], "read", "running")
                q = rt.emit(sid, "question", {"kind": "human_check", "what": "password", "call_id": call["id"],
                                             "options": [btools.HANDOFF_DONE, btools.HANDOFF_GIVEUP]})
                if answer_already_saved:
                    rt.emit(sid, "answer", {"call_id": call["id"], "text": btools.HANDOFF_DONE})
                store.set_session(sid, status="running" if answer_already_saved else "waiting_input")

                rt.recover()
                rt.recover()
                if answer_already_saved:
                    self.assertEqual(e.status(sid), "paused")
                else:
                    self.assertEqual(e.status(sid), "waiting_input")
                    self.assertFalse(e.results(sid))
                    self.assertFalse(e.events(sid, ("answer",)))
                    epoch = store.session(sid)["meta"]["handoff_epoch"]
                    self.assertTrue(rt.answer_handoff(sid, q["seq"], call["id"], btools.HANDOFF_DONE, epoch))
                    self.assertTrue(rt.wait_idle(sid, 8))
                self.assertEqual(store.action(a["id"])["state"], "unknown")
                result, = e.results(sid)
                self.assertEqual((result["ok"], result["question_seq"], result["action_id"]), (False, q["seq"], a["id"]))
                self.assertIn("无法核实", result["content"])
                answer, = e.events(sid, ("answer",))
                self.assertEqual(answer["payload"]["text"], btools.HANDOFF_DONE)


@unittest.skipUnless(HAS_PW, PW_SKIP)
class Panel(ApiCase):
    env_kw = {"mode": "full", "browser": {"allow_local": True, "allowed_domains": ["127.0.0.1"]}}

    def setUp(self):
        super().setUp()
        from websites import Site
        self.site = Site()
        self.addCleanup(self.site.close)
        self.m = bmod.get(self.e.rt)
        self.sid = self.e.new_session()

    def tearDown(self):
        try:
            self.m.close()
        finally:
            super().tearDown()

    def state(self):
        st, b = self.req("GET", "/api/browser/state?session_id=%s" % self.sid)
        self.assertEqual(st, 200, b)
        return b

    def inp(self, **kw):
        return self.req("POST", "/api/browser/input", dict(kw, session_id=self.sid))

    def center(self, selector, sid=None):
        """元素中心在画面上的位置（0 到 1）。"""
        def run(d):
            page = self.m.tab(sid or self.sid).handle["page"]
            box = page.locator(selector).first.bounding_box()
            vp = page.viewport_size
            return (box["x"] + box["width"] / 2) / vp["width"], (box["y"] + box["height"] / 2) / vp["height"]
        return self.m.call(run)

    def page_eval(self, js):
        return self.m.call(lambda d: self.m.tab(self.sid).handle["page"].evaluate(js))

    def watch(self):
        self.m.watch(self.sid)
        self.addCleanup(self.m.unwatch, self.sid)

    def test_no_tab_yet(self):
        b = self.state()
        self.assertEqual((b["available"], b["open"], b["view"]), (True, False, "panel"))
        self.assertEqual(self.req("POST", "/api/browser/input", {"session_id": self.sid, "kind": "click", "x": 0.5, "y": 0.5})[0], 409)
        self.assertEqual(self.req("GET", "/api/browser/state?session_id=nope")[0], 404)

    def test_static_panel_can_reacquire_first_frame_after_sizes_bounce(self):
        # 连续两次布局发生在同一次服务刷新内。缓存已被撤掉，浏览器看到的最终大小却没变。
        t = self.m.open(self.sid, self.site.url("/table"))
        self.m.set_size(self.sid, 1280, 860)
        self.watch()
        first = self.m.wait_frame(self.sid, 0, 6)
        self.assertIsNotNone(first)
        self.page_eval("window.panelTestValue = 42")
        time.sleep(.4)

        def resize(d):
            self.m.set_size(self.sid, 1300, 900)
            self.m.set_size(self.sid, 1280, 860)
            self.assertNotIn(self.sid, self.m.frames)

        self.m.call(resize)
        frame = self.m.wait_frame(self.sid, first["seq"], 5)
        self.assertIsNotNone(frame, "面板换回原尺寸后静止网页没有新帧")
        self.assertEqual((frame["w"], frame["h"]), (1280, 860))
        self.assertIs(self.m.tab(self.sid), t)
        self.assertEqual(self.page_eval("window.panelTestValue"), 42)

    def test_frames_click_and_refs_dropped(self):
        t = self.m.open(self.sid, self.site.url("/"))
        self.assertTrue(self.m.driver.headless)                 # 面板模式：不开窗口
        t.refs = {"e5": ("link", "费用报销")}                     # 假装 Agent 看过这一页
        self.watch()
        f = self.m.wait_frame(self.sid, 0, 10)
        self.assertIsNotNone(f)
        self.assertEqual(f["jpeg"][:2], b"\xff\xd8")             # JPEG
        self.assertEqual((f["w"], f["h"]), (1280, 860))
        x, y = self.center("text=费用报销")
        self.assertEqual(self.inp(kind="click", x=x, y=y)[0], 200)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 10), self.state())
        self.assertEqual(t.refs, {})                             # Agent 手里那份页面概况作废了
        self.assertTrue(wait_until(lambda: (self.m.frames[self.sid]["seq"] > f["seq"]), 10))
        b = self.state()
        self.assertEqual(b["title"], "费用报销 - 测试 OA")
        self.assertGreater(b["frame"], 1)
        # 打字：点输入框，再输中文
        x, y = self.center("input[name=reason]")
        self.inp(kind="click", x=x, y=y)
        self.assertEqual(self.inp(kind="text", text="去上海出差")[0], 200)
        self.assertEqual(self.inp(kind="key", key="Backspace")[0], 200)
        self.assertEqual(self.page_eval("document.querySelector('input[name=reason]').value"), "去上海出")
        # 滚动
        self.assertEqual(self.inp(kind="wheel", x=0.5, y=0.5, dx=0, dy=300)[0], 200)
        # 后退、前进、刷新
        self.assertEqual(self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "back"})[0], 200)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/"), 10))
        self.assertEqual(self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "forward"})[0], 200)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 10))
        self.assertEqual(self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "reload"})[0], 200)

    def test_size_follows_panel(self):
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        st, b = self.req("POST", "/api/browser/size", {"session_id": self.sid, "width": 700, "height": 1000})
        self.assertEqual((st, b), (200, {"width": 1024, "height": 1463}))         # 窄面板：网页还按 1024 宽排，缩小显示
        self.assertTrue(wait_until(lambda: (self.m.frames.get(self.sid) or {}).get("w") == 1024
                                   and self.m.frames[self.sid].get("h") == 1463, 10), self.m.frames.get(self.sid, {}).get("w"))
        self.assertEqual(self.m.call(lambda d: self.m.tab(self.sid).handle["page"].viewport_size), {"width": 1024, "height": 1463})
        st, b = self.req("POST", "/api/browser/size", {"session_id": self.sid, "width": 1300, "height": 900})
        self.assertEqual(b, {"width": 1300, "height": 900})                       # 够宽：一比一
        self.assertTrue(wait_until(lambda: self.m.frames.get(self.sid, {}).get("w") == 1300, 10))
        # 点的位置按新的大小换算
        x, y = self.center("text=费用报销")
        self.inp(kind="click", x=x, y=y)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 10))
        self.assertEqual(self.req("POST", "/api/browser/size", {"session_id": self.sid, "width": 5, "height": 900})[0], 400)

    def test_new_size_retires_the_old_cached_frame(self):
        self.m.open(self.sid, self.site.url("/"))
        tab = self.m.tab(self.sid)
        self.m._frame(self.sid, b"old", {"deviceWidth": 1280, "deviceHeight": 860}, tab)
        self.assertEqual(self.m.frames[self.sid]["jpeg"], b"old")
        self.m.set_size(self.sid, 700, 1000)
        self.assertNotIn(self.sid, self.m.frames)
        self.m._frame(self.sid, b"new", {"deviceWidth": 1024, "deviceHeight": 1463}, tab, (1024, 1463))
        self.m._frame(self.sid, b"late", {"deviceWidth": 1280, "deviceHeight": 860}, tab)
        self.m.set_size(self.sid, 700, 1000)
        self.assertEqual(self.m.frames[self.sid]["jpeg"], b"new")

    def test_small_button_at_bottom_of_resized_frame(self):
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        self.req("POST", "/api/browser/size", {"session_id": self.sid, "width": 1300, "height": 900})
        self.page_eval("""() => {
            const b = document.createElement('button');
            b.style.cssText = 'position:fixed;right:10px;bottom:10px;width:14px;height:14px;' +
                              'border:0;padding:0;background:#ff00ff';
            b.onclick = () => document.body.dataset.clicked = 'yes';
            document.body.appendChild(b);
        }""")
        # 使用面板实际收到的 JPEG 取像素及坐标。仅查 DOM 视口会漏掉“视口正确，视频底部被裁切”。
        sample = """async src => {
            const img = new Image(); img.src = src; await img.decode();
            const w = img.naturalWidth, h = img.naturalHeight, x = w - 17, y = h - 17;
            const ctx = document.createElement('canvas').getContext('2d');
            ctx.drawImage(img, x, y, 1, 1, 0, 0, 1, 1);
            const [r,g,b] = ctx.getImageData(0,0,1,1).data;
            return r > 195 && g < 55 && b > 195 ? [x/w, y/h] : null;
        }"""
        seq = 0
        def visible_button():
            nonlocal seq
            frame = self.m.frames.get(self.sid)
            if not frame or frame["seq"] == seq:
                return None
            seq = frame["seq"]
            src = "data:image/jpeg;base64," + base64.b64encode(frame["jpeg"]).decode("ascii")
            return self.m.call(lambda d: self.m.tab(self.sid).handle["page"].evaluate(sample, src))
        xy = wait_until(visible_button, 5)
        self.assertTrue(xy, "JPEG 底部看不到按钮")
        self.assertEqual(self.inp(kind="click", x=xy[0], y=xy[1])[0], 200)
        self.assertEqual(self.page_eval("document.body.dataset.clicked"), "yes")

    def test_address_bar_and_guards(self):
        st, b = self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "go", "url": self.site.url("/table")})
        self.assertEqual(st, 200, b)                              # 还没有标签页：地址栏会开一个
        self.assertTrue(wait_until(lambda: self.state().get("url", "").endswith("/table"), 10))
        own = "http://127.0.0.1:%d/" % self.srv.port
        self.e.rt.http_port = self.srv.port
        st, b = self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "go", "url": own})
        self.assertEqual(st, 409)
        self.assertIn("不能在这里打开", b["error"])
        bad = [({"kind": "type"}, 400), ({"kind": "click", "x": 2, "y": 0}, 400), ({"kind": "click", "x": True, "y": 0}, 400),
               ({"kind": "dragstart", "x": .5, "y": .5}, 400), ({"kind": "dragend", "drag_id": "x", "x": .5}, 400),
               ({"kind": "key", "key": "Meta+q"}, 400), ({"kind": "text", "text": ""}, 400), ({"kind": "text", "text": "x" * 2001}, 400)]
        for body, code in bad:
            self.assertEqual(self.inp(**body)[0], code, body)
        self.assertEqual(self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "go", "url": ""})[0], 400)
        self.assertEqual(self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "delete"})[0], 400)
        self.assertEqual(self.req("POST", "/api/browser/dialog", {"session_id": self.sid, "accept": "yes"})[0], 400)

    def test_manual_drag_slider_and_focus_after_cancel(self):
        self.m.open(self.sid, self.site.url("/form"))
        self.watch()
        self.page_eval("""() => {
            document.body.insertAdjacentHTML('afterbegin', '<input id="volume" type="range" style="width:500px">');
            window.ups = 0;
            document.addEventListener('pointerup', () => ++window.ups);
            document.addEventListener('mousemove', e => { window.buttons = e.buttons; });
            document.addEventListener('keydown', e => { if (e.key === 'Escape') document.body.dataset.escaped = 'yes'; });
        }""")
        x, y = self.center("#volume")
        def drag(kind, i, offset=0):
            return self.inp(kind=kind, drag_id=i, x=x+offset, y=y)[0]
        self.assertEqual(drag("dragstart", "one", -.12), 200)
        self.assertEqual(drag("dragmove", "one", .03), 200)
        self.assertEqual(self.page_eval("window.buttons"), 1)
        self.assertEqual(drag("dragend", "one", .12), 200)
        self.assertGreater(self.page_eval("document.querySelector('#volume').valueAsNumber"), 75)
        self.assertEqual(self.page_eval("window.ups"), 1)
        self.assertEqual(drag("dragstart", "one"), 409)  # 重发旧的按下不能重新按住
        self.assertEqual(drag("dragstart", "two"), 200)
        self.assertEqual(self.inp(kind="dragcancel", drag_id="one")[0], 200)
        self.assertEqual(drag("dragend", "one"), 409)
        self.assertEqual(drag("dragmove", "two", .08), 200)
        self.assertEqual(self.page_eval("window.buttons"), 1)   # 迟到的取消不会打断新的手势
        last_value = self.page_eval("document.querySelector('#volume').valueAsNumber")
        self.assertEqual(self.inp(kind="dragcancel", drag_id="two")[0], 200)
        self.assertEqual(self.inp(kind="dragcancel", drag_id="two")[0], 200)
        self.assertEqual(self.page_eval("document.querySelector('#volume').valueAsNumber"), last_value)
        self.assertEqual(self.page_eval("window.ups"), 2)
        fx, fy = self.center("input[name=reason]")
        self.assertEqual(self.inp(kind="move", x=fx, y=fy)[0], 200)
        self.assertEqual(self.page_eval("window.buttons"), 0)
        self.assertEqual(self.inp(kind="click", x=fx, y=fy)[0], 200)
        self.assertEqual(self.inp(kind="text", text="差旅")[0], 200)
        self.assertEqual(self.page_eval("document.activeElement.value"), "差旅")
        self.page_eval("""() => {
            const btn = document.createElement('button');
            btn.id = 'cancel-target'; btn.textContent = '确认';
            btn.onclick = () => document.body.dataset.submitted = 'yes';
            document.body.prepend(btn);
        }""")
        bx, by = self.center("#cancel-target")
        self.assertEqual(self.inp(kind="dragstart", drag_id="three", x=bx, y=by)[0], 200)
        self.assertEqual(self.inp(kind="dragcancel", drag_id="three")[0], 200)
        self.assertIsNone(self.page_eval("document.body.dataset.submitted"))
        self.assertIsNone(self.page_eval("document.body.dataset.escaped"))

    def test_drag_stops_on_navigation_disconnect_and_timeout(self):
        from unittest.mock import patch
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        def drag(kind, i):
            return self.inp(kind=kind, drag_id=i, x=.82, y=.76)[0]
        self.assertEqual(drag("dragstart", "before-navigation"), 200)
        self.page_eval("() => { setTimeout(() => location.assign('/form'), 10); }")
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 5))
        self.page_eval("""() => {
            window.ups = 0;
            document.addEventListener('pointerup', () => ++window.ups);
        }""")
        self.assertEqual(drag("dragend", "before-navigation"), 409)
        self.assertEqual(self.page_eval("window.ups"), 0)
        self.assertEqual(drag("dragstart", "closed-panel"), 200)
        self.m.unwatch(self.sid)
        self.assertTrue(wait_until(lambda: self.page_eval("window.ups") == 1, 5))
        self.m.watch(self.sid)
        self.assertEqual(drag("dragmove", "closed-panel"), 409)
        with patch.object(bmod, "DRAG_TIMEOUT", .15):
            self.assertEqual(drag("dragstart", "lost-end"), 200)
            self.assertTrue(wait_until(lambda: self.page_eval("window.ups") == 2, 5))
        self.assertEqual(drag("dragend", "lost-end"), 409)

    def test_navigation_drag_cleanup_cannot_swallow_the_next_press(self):
        # 故意延长忽略输入的窗口。旧网页清理尚在响应时，下一次按下不能看似成功却丢在中途。
        from playwright.sync_api import CDPSession
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        page = self.m.tab(self.sid).handle["page"]
        send = CDPSession.send
        delayed = []

        def hold(session, method, params=None):
            result = send(session, method, params)
            if method == "Input.setIgnoreInputEvents" and params["ignore"] and not delayed:
                delayed.append(True)
                page.wait_for_timeout(900)
            return result

        with patch.object(CDPSession, "send", hold):
            self.assertEqual(self.inp(kind="dragstart", drag_id="previous", x=.82, y=.76)[0], 200)
            self.page_eval("() => { setTimeout(() => location.assign('/form'), 10); }")
            self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 5))
            self.page_eval("""() => {
                window.pointers = [];
                for (const k of ['pointerup', 'pointerdown'])
                    document.addEventListener(k, () => window.pointers.push(k));
            }""")
            self.assertEqual(self.inp(kind="dragend", drag_id="previous", x=.82, y=.76)[0], 409)
            self.assertEqual(self.inp(kind="dragstart", drag_id="new", x=.82, y=.76)[0], 200)
            self.assertEqual(self.page_eval("window.pointers"), ["pointerdown"])
            self.m.unwatch(self.sid)
            self.m.watch(self.sid)
            self.assertEqual(self.page_eval("window.pointers"), ["pointerdown", "pointerup"])

    def test_disconnect_during_a_failed_ping_releases_before_next_move(self):
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        self.page_eval("""() => {
            window.ups = 0;
            document.addEventListener('pointerup', () => ++window.ups);
            document.addEventListener('mousemove', e => { window.buttons = e.buttons; });
        }""")
        self.assertEqual(self.inp(kind="dragstart", drag_id="stale", x=.5, y=.5)[0], 200)
        with patch.object(self.m.driver, "responsive", return_value=False):
            self.m.unwatch(self.sid)
        self.m.watch(self.sid)
        self.assertEqual(self.inp(kind="move", x=.4, y=.5)[0], 200)
        self.assertEqual(self.page_eval("[window.ups, window.buttons]"), [1, 0])
        self.assertEqual(self.inp(kind="dragend", drag_id="stale", x=.7, y=.5)[0], 409)

    def test_failed_mouse_release_is_cleared_before_the_next_move(self):
        from playwright.sync_api import Mouse
        self.m.open(self.sid, self.site.url("/form"))
        self.watch()
        self.page_eval("""() => {
            window.ups=0; window.activations=0; window.buttons=-1;
            addEventListener('mouseup',()=>window.ups++);
            addEventListener('click',()=>window.activations++);
            addEventListener('mousemove',e=>window.buttons=e.buttons);
        }""")
        original = Mouse.up
        for i, (kind, delivered) in enumerate((("dragend", False), ("dragcancel", False),
                                                ("dragend", True), ("dragcancel", True)), 1):
            with self.subTest(kind=kind, delivered=delivered):
                # 分开模拟松开请求丢失和仅回执丢失。不能给网页重复发送鼠标事件。
                self.page_eval("() => { window.ups=0; window.activations=0; window.buttons=-1; }")

                def failed_up(mouse, *args, **kwargs):
                    if delivered:
                        original(mouse, *args, **kwargs)
                    raise RuntimeError("模拟松开失败")

                pos = dict(drag_id="fault%d" % i, x=.72, y=.63)
                self.assertEqual(self.inp(kind="dragstart", **pos)[0], 200)
                with patch.object(Mouse, "up", failed_up):
                    self.assertEqual(self.inp(kind=kind, **pos)[0], 409)
                    self.assertEqual(self.inp(kind="move", x=.74, y=.62)[0], 409)
                self.assertEqual(self.inp(kind="move", x=.68, y=.64)[0], 200)
                self.assertEqual(self.page_eval("[window.ups, window.buttons, window.activations]"),
                                 [int(delivered), 0, 0])
                self.assertEqual(self.inp(kind="dragend", **pos)[0], 409)
                self.assertFalse(self.m.call(lambda d: bool(self.m.tab(self.sid).handle.get("drag"))))

    def test_failed_cancel_channel_retries_without_blocking_frames(self):
        from playwright.sync_api import BrowserContext
        self.m.open(self.sid, self.site.url("/form"))
        self.watch()
        self.page_eval("() => { window.buttons=-1; addEventListener('mousemove',e=>window.buttons=e.buttons); }")
        self.assertEqual(self.inp(kind="dragstart", drag_id="lost", x=.7, y=.6)[0], 200)

        def delayed(driver):
            handle = self.m.tab(self.sid).handle
            handle["drag"]["cancel_pending"] = True
            with patch.object(BrowserContext, "new_cdp_session", side_effect=RuntimeError("模拟清理通道断开")) as cdp:
                with self.assertRaises(bmod.BrowserError):
                    driver.expire_drag(handle, background=True)
                driver.expire_drag(handle, background=True)
                self.assertEqual(cdp.call_count, 1)
                self.assertTrue(handle["drag"]["cancel_pending"])

        self.m.call(delayed)
        self.assertEqual(self.inp(kind="move", x=.71, y=.62)[0], 200)
        self.assertEqual(self.page_eval("window.buttons"), 0)
        self.assertEqual(self.inp(kind="dragend", drag_id="lost", x=.71, y=.62)[0], 409)

    def test_drag_html_card_and_select_text(self):
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        self.page_eval("""() => {
            document.body.innerHTML =
                '<div id="card" draggable="true" style="width:100px;height:60px">任务卡</div>' +
                '<div id="target" style="width:200px;height:150px">放在这里</div>' +
                '<div id="line">Alpha Beta Gamma Delta</div>';
            const target = document.querySelector('#target');
            target.ondragover = e => e.preventDefault();
            target.ondrop = e => { e.preventDefault(); target.appendChild(document.querySelector('#card')); };
        }""")
        x, y = self.center("#card")
        tx, ty = self.center("#target")
        def send(kind, i, x, y):
            self.assertEqual(self.inp(kind=kind, drag_id=i, x=x, y=y)[0], 200)
        send("dragstart", "cancel-card", x, y)
        send("dragmove", "cancel-card", x + .02, y)
        send("dragmove", "cancel-card", tx, ty)
        self.assertEqual(self.inp(kind="dragcancel", drag_id="cancel-card")[0], 200)
        self.assertNotEqual(self.page_eval("document.querySelector('#card').parentElement.id"), "target")
        send("dragstart", "card", x, y)
        send("dragmove", "card", x + .02, y)
        send("dragmove", "card", tx, ty)
        send("dragend", "card", tx+.01, ty)
        self.assertEqual(self.page_eval("document.querySelector('#card').parentElement.id"), "target")
        coords = self.page_eval("""() => {
            const text = document.createRange();
            text.selectNodeContents(document.querySelector('#line'));
            const r = text.getBoundingClientRect();
            return [(r.x+1)/innerWidth, (r.right-1)/innerWidth, (r.y+r.height/2)/innerHeight];
        }""")
        start, end, line_y = coords
        send("dragstart", "text", start, line_y)
        send("dragmove", "text", (start+end)/2, line_y)
        send("dragend", "text", end, line_y)
        self.assertEqual(self.page_eval("getSelection().toString()"), "Alpha Beta Gamma Delta")

    def test_new_tab_does_not_inherit_old_drag(self):
        self.m.open(self.sid, self.site.url("/"))
        self.watch()
        self.page_eval("""() => {
            document.onmousedown = () => window.open('/form', '_blank');
        }""")
        self.assertEqual(self.inp(kind="dragstart", drag_id="old", x=.5, y=.5)[0], 200)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 5))
        self.page_eval("() => { window.moves = 0; document.onmousemove = () => ++window.moves; }")
        self.assertEqual(self.inp(kind="dragmove", drag_id="old", x=.6, y=.5)[0], 409)
        self.assertEqual(self.inp(kind="dragend", drag_id="old", x=.7, y=.5)[0], 409)
        self.assertEqual(self.page_eval("window.moves"), 0)

    def test_dialog_goes_to_user(self):
        self.m.open(self.sid, self.site.url("/confirm"))
        self.watch()
        x, y = self.center("text=群发通知")
        import threading
        clicks = []
        th = threading.Thread(target=lambda: clicks.append(self.inp(kind="click", x=x, y=y)[0]))
        th.start()
        self.assertTrue(wait_until(lambda: (self.state().get("dialog") or {}).get("type") == "confirm", 10), self.state())
        self.assertEqual(self.state()["dialog"]["message"], "确定要群发通知吗？")
        first = self.state()["dialog"]
        # 弹框在事件流里也推了一次（不写账本）
        self.assertFalse(self.e.rt.store.events(self.sid, types=("browser_view",)))
        st, b = self.req("POST", "/api/browser/dialog", {"session_id": self.sid, "accept": True})
        self.assertEqual((st, b), (200, {"ok": True}))
        th.join(10)
        self.assertEqual(clicks, [200])                          # 答完了，那一下点击才算做完
        self.assertTrue(wait_until(lambda: self.page_eval("document.getElementById('r').textContent") == "已群发", 10))
        self.assertIsNone(self.state().get("dialog"))
        self.assertEqual(self.req("POST", "/api/browser/dialog", {"session_id": self.sid, "accept": True})[1], {"ok": False})
        # 再点一次、选取消
        th = threading.Thread(target=lambda: clicks.append(self.inp(kind="click", x=x, y=y)[0]))
        th.start()
        self.assertTrue(wait_until(lambda: (self.state().get("dialog") or {}).get("type") == "confirm", 10))
        second = self.state()["dialog"]
        try:
            self.assertEqual(first["message"], second["message"])
            self.assertNotEqual(first["dialog_id"], second["dialog_id"])
            self.assertEqual(self.req("POST", "/api/browser/dialog", {
                "session_id": self.sid, "accept": True, "dialog_id": first["dialog_id"]}), (200, {"ok": False}))
            self.assertEqual(self.state()["dialog"], second)
        finally:
            self.req("POST", "/api/browser/dialog", {"session_id": self.sid, "accept": False,
                                                      "dialog_id": second.get("dialog_id")})
            th.join(10)
        self.assertTrue(wait_until(lambda: self.page_eval("document.getElementById('r').textContent") == "没有发送", 10))

    def test_exclusive_dialog_survives_disconnect_and_blocks_handback(self):
        self.sid = sid = self.login_handoff()
        q = self.e.rt.store.pending_handoff(sid)
        target = self.m.current_handoff(sid)
        other = self.e.new_session()
        self.m.open(other, self.site.url("/table"))
        self.assertFalse(self.m.viewers.get(sid))
        with patch.object(bmod, "DIALOG_WAIT", 0.04):
            self.page_eval("() => { setTimeout(() => { window.choice = confirm('员工决定') }, 20) }")
            self.m.call(lambda d: d.pump(150))
            self.assertEqual((self.state().get("dialog") or {}).get("message"), "员工决定")
            self.m.watch(sid)
            self.m.unwatch(sid)
            self.assertEqual(self.state()["dialog"]["type"], "confirm")
            with self.assertRaisesRegex(bmod.BrowserError, "弹框"):
                self.m.verify_handoff(sid, target)
            st, receipt = self.req("POST", "/api/sessions/%s/handoff-answer" % sid, {
                "question_seq": q["seq"], "call_id": q["payload"]["call_id"], "text": btools.HANDOFF_DONE})
            self.assertEqual(st, 409, receipt)
            self.assertEqual(self.e.rt.store.pending_handoff(sid)["seq"], q["seq"])
            self.assertIsNotNone(self.m.look(other))
            self.assertEqual(self.req("POST", "/api/browser/dialog", {"session_id": sid, "accept": True}),
                             (200, {"ok": True}))
            self.assertTrue(wait_until(lambda: not self.state().get("dialog"), 4))
            self.assertTrue(self.page_eval("window.choice"))
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 8))

    def test_exclusive_beforeunload_needs_employee_choice(self):
        self.sid = sid = self.login_handoff()
        self.page_eval("() => { window.onbeforeunload = e => { e.preventDefault(); e.returnValue = '' } }")
        tab = self.m.tab(sid)
        self.m.call(lambda d: tab.handle["page"].mouse.click(20, 20))
        self.m.call(lambda d: tab.handle["page"].close(run_before_unload=True))
        self.m.call(lambda d: d.pump(100))
        self.assertEqual((self.state().get("dialog") or {}).get("type"), "beforeunload")
        self.assertTrue(self.m.answer_dialog(sid, False))
        self.assertTrue(wait_until(lambda: not self.state().get("dialog"), 4))
        self.assertFalse(self.m.call(lambda d: tab.handle["page"].is_closed()))
        self.hand_back(sid, btools.HANDOFF_GIVEUP)
        self.assertTrue(self.e.rt.wait_idle(sid, 8))

    def test_exclusive_dialog_closed_with_native_page(self):
        self.sid = sid = self.login_handoff()
        self.page_eval("() => { setTimeout(() => alert('员工查看'), 10) }")
        self.m.call(lambda d: d.pump(80))
        self.assertEqual((self.state().get("dialog") or {}).get("type"), "alert")
        self.m.call(lambda d: self.m.tab(sid).handle["page"].close())
        self.assertFalse(self.m.has_employee_dialog(sid))
        self.assertFalse(self.m.answer_dialog(sid, True))
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 8))
        self.assertFalse(self.e.results(sid)[-1]["ok"])

    def test_agent_inflight_dialog_cannot_block_employee_takeover(self):
        from threading import Event, Thread
        sid = self.sid
        tab = self.m.open(sid, self.site.url("/confirm"))
        entered, fire = Event(), Event()
        outcome, token = [], []

        def read(d, check):
            entered.set()
            if fire.wait(4):
                tab.handle["page"].evaluate("confirm('无人可代答')")
            check()

        def run_agent():
            try:
                self.m._agent_call(sid, read, 8)
            except bmod.EmployeeControl:
                outcome.append("discarded")

        agent = Thread(target=run_agent, daemon=True)
        takeover = Thread(target=lambda: token.append(self.m.take_handoff(sid, tab)), daemon=True)
        agent.start()
        self.assertTrue(entered.wait(4))
        takeover.start()
        self.assertTrue(wait_until(lambda: self.m.current_handoff(sid), 4))
        fire.set()
        try:
            self.assertTrue(wait_until(lambda: self.m.has_employee_dialog(sid), 4))
            takeover.join(1)
            self.assertTrue(token, "未决弹框不能阻碍原卡出现")
            self.assertEqual(self.state()["dialog"]["message"], "无人可代答")
        finally:
            self.m.answer_dialog(sid, True)
            agent.join(3)
            takeover.join(3)
        self.assertEqual(outcome, ["discarded"])

    def test_agent_dialogs_unchanged(self):
        """Agent 自己点出来的弹框照旧由 Agent 那边处理（批准过的接受、其余取消），不留给用户。"""
        t = self.m.open(self.sid, self.site.url("/confirm"))
        from agent import pageview
        self.m.look(self.sid)
        refs = pageview.refs(pageview.parse(t.snap))
        ref = next(r for r, (role, name) in refs.items() if name == "群发通知")
        r = self.m.act(self.sid, "click", ref, None, accept_dialogs=False)
        self.assertEqual([d["type"] for d in r["dialogs"]], ["confirm"])
        self.assertIsNone(self.state().get("dialog"))

    def test_new_tab_and_download(self):
        self.m.open(self.sid, self.site.url("/newtab"))
        self.watch()
        x, y = self.center("text=在新窗口打开报销表单")
        self.inp(kind="click", x=x, y=y)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form"), 10), self.state())   # 跟着新开的页面走
        self.req("POST", "/api/browser/nav", {"session_id": self.sid, "action": "go", "url": self.site.url("/download")})
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/download"), 10))
        x, y = self.center("text=下载报表")
        q = self.e.rt.subscribe() if hasattr(self.e.rt, "subscribe") else None
        self.inp(kind="click", x=x, y=y)
        path = os.path.join(self.e.root, "下载", "report.csv")
        self.assertTrue(wait_until(lambda: os.path.exists(path), 10))
        with open(path, encoding="utf-8") as f:
            self.assertIn("BX-001", f.read())
        if q is not None:
            notes = []
            end = time.time() + 5
            while time.time() < end and not notes:
                try:
                    ev = q.get(timeout=0.5)
                except Exception:
                    continue
                if ev and ev.get("type") == "browser_view" and (ev.get("payload") or {}).get("note"):
                    notes.append(ev["payload"]["note"])
            self.e.rt.unsubscribe(q)
            self.assertEqual(notes, ["下载好了：下载/report.csv"])

    def test_mjpeg_stream(self):
        self.m.open(self.sid, self.site.url("/"))
        c = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
        c.putrequest("GET", "/api/browser/view?session_id=%s&t=%s" % (self.sid, self.srv.token), skip_host=True)
        c.putheader("Host", "127.0.0.1:%d" % self.srv.port)
        c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertIn("multipart/x-mixed-replace", r.getheader("Content-Type"))
        head = b""
        while b"\r\n\r\n" not in head:
            head += r.read(1)
        self.assertIn(b"--frame", head)
        n = int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0])
        data = r.read(n)
        self.assertEqual(data[:2], b"\xff\xd8")
        self.assertEqual(self.m.viewers.get(self.sid), 1)
        r.close()
        c.close()
        # 界面关了面板：服务端发下一帧时发现连接断了，不再算在看
        self.inp(kind="wheel", x=0.5, y=0.5, dx=0, dy=200)
        self.m._frame(self.sid, b"\xff\xd8x", {})
        self.assertTrue(wait_until(lambda: not self.m.viewers.get(self.sid), 15))
        # 没带令牌不行
        st, _ = self.req("GET", "/api/browser/view?session_id=%s" % self.sid, token=False)
        self.assertEqual(st, 403)

    def test_settings_view(self):
        self.assertEqual(self.req("POST", "/api/settings", {"browser": {"view": "both"}})[0], 400)
        self.m.open(self.sid, self.site.url("/"))
        self.assertEqual(self.req("POST", "/api/settings", {"browser": {"view": "window"}})[0], 200)
        self.assertEqual(self.e.cfg.get("browser", "view"), "window")
        self.assertIsNone(self.m.tab(self.sid))                  # 换了显示方式：浏览器关掉，下次按新方式开
        self.assertEqual(self.state()["view"], "window")
        self.e.cfg.update({"browser": {"view": "panel"}})

    # ---- 人机验证交给用户（docs/操控电脑.md 9.8） ----
    def handoff_q(self, sid):
        e = self.e
        self.assertTrue(e.wait_status(sid, "waiting_input", timeout=60))
        q = e.events(sid, ("question",))[-1]["payload"]
        self.assertEqual((q["kind"], q["host"], q["options"]), ("human_check", "127.0.0.1", [btools.HANDOFF_DONE, btools.HANDOFF_GIVEUP]))
        return q

    def hand_back(self, sid, text=btools.HANDOFF_DONE):
        q = self.e.events(sid, ("question",))[-1]
        status, receipt = self.req("POST", "/api/sessions/%s/handoff-answer" % sid, {
            "question_seq": q["seq"], "call_id": q["payload"]["call_id"], "text": text})
        self.assertEqual((status, receipt), (200, {"ok": True, "applied": True}))

    def test_employee_has_exclusive_browser_until_card_handback(self):
        self.e.mock.script[:] = [{"content": "", "tool_calls": [("browser_open", {"url": self.site.url("/gate")})]},
                                 {"content": "看到报销记录了"}]
        sid = self.e.start("打开")
        q = self.handoff_q(sid)
        self.assertTrue(q["exclusive"])
        driver = self.m.driver
        with patch.object(driver, "snapshot", wraps=driver.snapshot) as snapshots, \
             patch.object(driver, "screenshot", wraps=driver.screenshot) as screenshots, \
             patch.object(driver, "act", wraps=driver.act) as actions:
            original = self.m.tab(sid)
            original.last_used = 0
            self.m.call(lambda d: self.m._idle())
            self.assertIs(self.m.tab(sid), original)
            for attempt in (lambda: self.m.open(sid, self.site.url("/")),
                            lambda: self.m.look(sid), lambda: self.m.screenshot(sid),
                            lambda: self.m.inspect(sid, "e1"), lambda: self.m.act(sid, "back", None, None)):
                with self.assertRaisesRegex(bmod.BrowserError, "员工"):
                    attempt()
            x, y = self.center("#hc", sid)
            status, _ = self.req("POST", "/api/browser/input", {"session_id": sid, "kind": "click", "x": x, "y": y})
            self.assertEqual(status, 200)
            self.assertFalse(self.e.rt.wait_idle(sid, 2.4))
            self.assertFalse(self.e.events(sid, ("answer",)))
            self.assertEqual((snapshots.call_count, screenshots.call_count, actions.call_count), (0, 0, 0))
            self.hand_back(sid)
            self.assertTrue(self.e.rt.wait_idle(sid, 8))
            self.assertEqual(snapshots.call_count, 1)
        self.assertIn("报销记录", self.e.results(sid)[0]["content"])
        self.assertEqual(self.e.status(sid), "done")

    def test_human_check_give_up_and_no_second_ask(self):
        """从原卡选择放弃，模型再看同一页时不重复提问。"""
        self.e.mock.script[:] = [{"content": "", "tool_calls": [("browser_open", {"url": self.site.url("/gate")})]},
                                 {"content": "", "tool_calls": [("browser_look", {})]},
                                 {"content": "那我换个网站"}]
        sid = self.e.start("打开")
        self.handoff_q(sid)
        self.hand_back(sid, btools.HANDOFF_GIVEUP)
        self.assertTrue(self.e.rt.wait_idle(sid, 30))
        res = self.e.results(sid)
        self.assertIn(btools.HANDOFF_GIVEUP, res[0]["content"])
        self.assertIn("不要自己去做，也不要想办法绕过验证", res[0]["content"])
        self.assertIn(btools.HUMAN_TEXT, res[1]["content"])
        self.assertEqual(len(self.e.events(sid, ("question",))), 1)
        self.assertEqual([ev["payload"]["text"] for ev in self.e.events(sid, ("user_message",))], ["打开"])   # 回答不算一句新消息

    def test_pause_preserves_control_and_handback_checks_gate(self):
        self.e.mock.script[:] = [{"content": "", "tool_calls": [("browser_open", {"url": self.site.url("/verify")})]},
                                 {"content": "还在验证页"}]
        sid = self.e.start("打开")
        self.handoff_q(sid)
        for op in ("pause", "resume"):
            self.e.rt.control(sid, op)
            self.assertEqual(self.e.status(sid), "waiting_input")
            self.assertFalse(self.e.events(sid, ("answer",)))
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 8))
        result = self.e.results(sid)[0]
        self.assertFalse(result["ok"])
        self.assertIn("页面看起来还在验证", result["content"])

    def login_handoff(self, what="password"):
        from test_browser import call, do, ref
        label = "密码" if what == "password" else "验证码"
        self.e.mock.script[:] = [call("browser_open", {"url": self.site.url("/login")}),
                                 do(lambda msgs: {"action": "type", "ref": ref(msgs, label), "text": "fixture"}),
                                 {"content": "本机测试结束"}]
        sid = self.e.start("打开本机办公登录页")
        self.assertEqual(self.handoff_q(sid)["what"], what)
        return sid

    def test_return_checks_reloaded_forms_and_same_address_success(self):
        from websites import PAGES, table
        for what, move, success in (("password", "reload", False), ("code", "retry", False),
                                    ("password", "advance", True), ("code", "same", True)):
            with self.subTest(what=what, move=move):
                sid = self.login_handoff(what)
                if move == "same":
                    with patch.dict(PAGES, {"/login": table}):
                        self.m.user_nav(sid, "reload")
                elif move == "reload":
                    self.m.user_nav(sid, "reload")
                else:
                    self.m.user_nav(sid, "go", self.site.url("/table" if success else "/login?error=retry"))
                self.assertEqual(self.e.status(sid), "waiting_input")
                self.hand_back(sid)
                self.assertTrue(self.e.rt.wait_idle(sid, 5))
                result = self.e.results(sid)[-1]
                self.assertEqual(result["ok"], success)
                self.assertIn("报销记录" if success else "无法核实", result["content"])

    def test_hiding_panel_and_closing_target_preserve_control_until_card(self):
        from playwright.sync_api import sync_playwright
        sid = self.login_handoff()
        with sync_playwright() as pw:
            exe, _ = bmod.pick_browser(self.e.cfg)
            chrome = pw.chromium.launch(headless=True, executable_path=exe)
            page = chrome.new_page(viewport={"width": 1440, "height": 900})
            base = "http://127.0.0.1:%d/" % self.srv.port
            page.route("http*://**", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            page.goto(self.srv.url() + "#/task/" + sid, wait_until="domcontentloaded")
            toggle = page.locator("#btn-web-toggle")
            if toggle.get_attribute("aria-expanded") != "true":
                toggle.click()
            page.locator("#wp-close").click()
            reopen = page.get_by_role("button", name="打开网页", exact=True)
            reopen.wait_for(timeout=3000)
            self.assertEqual(self.e.status(sid), "waiting_input")
            self.assertEqual(self.m.view_state(sid)["url"], self.site.url("/login"))
            reopen.click()
            self.m.call(lambda d: self.m.tab(sid).handle["page"].close())
            self.assertFalse(self.e.events(sid, ("answer",)))
            self.hand_back(sid)
            self.assertTrue(self.e.rt.wait_idle(sid, 4))
            self.assertFalse(self.m.view_state(sid)["open"])
            self.assertEqual(self.e.events(sid, ("answer",))[-1]["payload"].get("source"), "card")
            self.assertFalse(self.e.results(sid)[-1]["ok"])
            self.assertNotIn("登录 - 测试 OA", self.e.results(sid)[-1]["content"])
            page.get_by_text("任务网页已关闭，请重新打开网页。", exact=True).wait_for(timeout=3000)

    def test_unverified_site_is_not_asked_again(self):
        """用户反馈"卡在死循环"：页面一直要求验证时，原来每看一眼就再出一张卡，点完又报"还在验证"。
        现在同一个网站处理过一次没过去，10 分钟内不再出第二张卡（网址换了也算同一个网站），模型拿到的是"换个办法"。"""
        look = {"content": "", "tool_calls": [("browser_look", {})]}
        self.e.mock.script[:] = [{"content": "", "tool_calls": [("browser_open", {"url": self.site.url("/gate")})]}, look,
                                 {"content": "", "tool_calls": [("browser_open", {"url": self.site.url("/gate?again=1")})]},
                                 {"content": "这个网站一直要验证，我换个办法。"}]
        sid = self.e.start("打开")
        self.handoff_q(sid)
        self.hand_back(sid)                                    # 点了"我做完了，继续"，其实页面还是验证页
        self.assertTrue(self.e.rt.wait_idle(sid, 30))
        self.assertEqual(self.e.status(sid), "done")
        self.assertEqual(len(self.e.events(sid, ("question",))), 1)          # 只请了一次
        r = self.e.results(sid)
        self.assertFalse(r[0]["ok"])
        self.assertIn("页面看起来还在验证", r[0]["content"])
        self.assertIn("不要反复打开、查看或重试这个网站", r[0]["content"])
        for later in r[1:]:                                                    # 再看、换个网址再开：都不再出卡，直接告诉模型换办法
            self.assertTrue(later["ok"])
            self.assertIn("用户已经处理过这个网站的验证了，没有过去", later["content"])
        # 别的对话不受影响：各记各的
        self.e.mock.script[:] = [{"content": "", "tool_calls": [("browser_open", {"url": self.site.url("/gate")})]}, {"content": "好"}]
        other = self.e.start("另一个对话也打开")
        self.handoff_q(other)
        self.hand_back(other, btools.HANDOFF_GIVEUP)
        self.assertTrue(self.e.rt.wait_idle(other, 30))

    def test_frozen_page_does_not_take_everything_down(self):
        """用户截图：在 Google 地图上"打开超时"，之后每一步都是"浏览器 N 秒没有响应"，直到连错 4 次停下。
        原因：网页的主线程不答应了，而面板每 0.4 秒去问一次标题（page.title()，没有超时）——专用线程永远停在那儿，
        后面所有的事都排不上。现在：卡住的页面不去碰；看页面明说"卡住了"；再打开网址时换一个新的标签页。"""
        old = (bmod.PING_MS, bmod.FROZEN_AFTER, bmod.FROZEN_RECHECK)
        bmod.PING_MS, bmod.FROZEN_AFTER, bmod.FROZEN_RECHECK = 600, 1.2, 0.8
        self.addCleanup(lambda: setattr(bmod, "PING_MS", old[0]) or setattr(bmod, "FROZEN_AFTER", old[1]) or setattr(bmod, "FROZEN_RECHECK", old[2]))
        m, sid = self.m, self.sid
        m.open(sid, self.site.url("/hang"))
        self.watch()                                              # 面板开着：出事的就是这种时候
        self.assertTrue(wait_until(lambda: self.state().get("frozen"), 15), self.state())   # 面板知道它卡住了
        t0 = time.time()
        with self.assertRaises(bmod.BrowserError) as cm:
            m.look(sid)
        self.assertIn("这个网页卡住了", str(cm.exception))        # 明说，而不是"浏览器 15 秒没有响应"
        self.assertLess(time.time() - t0, 8)
        st, r = self.inp(kind="click", x=0.5, y=0.5)               # 用户在卡住的画面上点：马上告诉他，不把专用线程搭进去
        self.assertEqual(st, 409)
        self.assertIn("点上面的刷新", r["error"])
        st, r = self.req("POST", "/api/browser/size", {"session_id": sid, "width": 1100, "height": 800})   # 拉面板大小也一样
        self.assertEqual(st, 200)
        t0 = time.time()
        t = m.open(sid, self.site.url("/table"))                  # 再打开一个网址：换一个新的标签页，照常打开
        self.assertLess(time.time() - t0, 12)
        self.assertIn("报销记录", t.snap)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/table") and not self.state().get("frozen"), 10), self.state())
        self.assertIn("报销记录", m.look(sid).snap)
        seq = self.state()["frame"]
        self.assertTrue(wait_until(lambda: self.state()["frame"] > seq or self.state()["frame"] > 0, 10))    # 新页面的画面接上了

    def test_frozen_page_user_reload(self):
        """用户自己点刷新 / 输网址：卡住的页面换成新的再打开；后退、前进给一句提示。"""
        old = (bmod.PING_MS, bmod.FROZEN_AFTER, bmod.FROZEN_RECHECK)
        bmod.PING_MS, bmod.FROZEN_AFTER, bmod.FROZEN_RECHECK = 600, 1.2, 0.8
        self.addCleanup(lambda: setattr(bmod, "PING_MS", old[0]) or setattr(bmod, "FROZEN_AFTER", old[1]) or setattr(bmod, "FROZEN_RECHECK", old[2]))
        m, sid = self.m, self.sid
        m.open(sid, self.site.url("/table"))
        m.open(sid, self.site.url("/hang"))
        self.watch()
        self.assertTrue(wait_until(lambda: self.state().get("frozen"), 15))
        st, r = self.req("POST", "/api/browser/nav", {"session_id": sid, "action": "back"})
        self.assertEqual(st, 409)
        self.assertIn("卡住了", r["error"])
        st, r = self.req("POST", "/api/browser/nav", {"session_id": sid, "action": "stop"})       # 停止：不经过网页的脚本
        self.assertEqual(st, 200, r)
        st, r = self.req("POST", "/api/browser/nav", {"session_id": sid, "action": "go", "url": self.site.url("/form")})
        self.assertEqual(st, 200, r)
        self.assertTrue(wait_until(lambda: self.state()["url"].endswith("/form") and not self.state().get("frozen"), 10), self.state())
        self.assertIn("费用报销", m.look(sid).snap)

    def test_missing_tab_after_handoff(self):
        sid = self.login_handoff()
        self.m.close_tab(sid)
        self.assertEqual(self.e.status(sid), "waiting_input")
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 4))
        self.assertEqual(self.e.events(sid, ("answer",))[-1]["payload"].get("source"), "card")
        self.assertFalse(self.e.results(sid)[-1]["ok"])

    def test_losing_site_connection_does_not_verify_login(self):
        sid = self.login_handoff()
        self.m.call(lambda d: d.ctx.set_offline(True))
        with self.assertRaises(bmod.BrowserError):
            self.m.user_nav(sid, "go", self.site.url("/table"))
        self.m.call(lambda d: self.m.tab(sid).handle["page"].wait_for_function("document.documentURI.startsWith('chrome-error:')", timeout=5000))
        self.assertFalse(self.e.rt.wait_idle(sid, 1), "浏览器显示断网页时不应自动确认")
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 4))
        self.assertFalse(self.e.results(sid)[-1]["ok"])
        self.assertIn("无法核实", self.e.results(sid)[-1]["content"])

    def test_closed_target_discards_panel_frame_until_new_tab_streams(self):
        tab = self.m.open(self.sid, self.site.url("/login"))
        self.watch()
        previous = self.m.wait_frame(self.sid, 0, 8)
        self.assertIsNotNone(previous)
        self.m.call(lambda d: tab.handle["page"].close())
        with self.assertRaises(bmod.TabClosed):
            self.m.look(self.sid)
        state = self.state()
        self.assertEqual((state["open"], state["url"], state["frame"]), (False, "", 0))
        self.assertNotIn(self.sid, self.m.frames)
        self.m.open(self.sid, self.site.url("/table"))
        self.assertIsNotNone(self.m.wait_frame(self.sid, previous["seq"], 8))

    def test_handback_after_replacing_closed_tab(self):
        sid = self.login_handoff()
        self.m.close_tab(sid)
        self.m.user_nav(sid, "go", self.site.url("/table"))
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 5))
        result = self.e.results(sid)[-1]
        self.assertFalse(result["ok"])
        self.assertIn("无法核实", result["content"])
        self.assertNotIn("报销记录", result["content"])
        self.assertEqual(self.m.look(sid).url, self.site.url("/table"))

    def open_login_help(self, sid):
        original = self.m.tab(sid).handle["page"]
        self.m.call(lambda d: original.evaluate("""() => {
          const link = document.createElement("a");
          link.href = "/form"; link.target = "_blank"; link.textContent = "填写帮助";
          document.body.appendChild(link);
        }"""))
        x, y = self.center("text=填写帮助", sid)
        self.m.user_input(sid, "click", x=x, y=y)
        self.assertTrue(wait_until(lambda: self.m.tab(sid).handle["page"] is not original, 3))
        return original, self.m.tab(sid).handle["page"]

    def test_closed_original_login_cannot_be_verified_by_its_popup(self):
        sid = self.login_handoff()
        original, popup = self.open_login_help(sid)
        self.m.call(lambda d: original.close())
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 5))
        result = self.e.results(sid)[-1]
        self.assertFalse(result["ok"])
        self.assertIn("任务网页已关闭", result["content"])
        self.assertNotIn("费用报销", result["content"])
        self.assertEqual(self.m.look(sid).url, self.site.url("/form"))

    def test_login_popup_closes_and_handoff_checks_real_office_opener(self):
        sid = self.login_handoff()
        original, popup = self.open_login_help(sid)
        with self.assertRaises(bmod.EmployeeControl):
            self.m.look(sid)
        self.assertEqual(self.e.status(sid), "waiting_input")
        self.assertFalse(self.e.events(sid, ("answer",)))
        self.m.call(lambda d: original.goto(self.site.url("/table")))
        self.m.call(lambda d: popup.close())
        self.hand_back(sid)
        self.assertTrue(self.e.rt.wait_idle(sid, 5))
        self.assertEqual(self.e.events(sid, ("answer",))[-1]["payload"]["source"], "card")
        result = self.e.results(sid)[-1]
        self.assertTrue(result["ok"], result["content"])
        self.assertIn("报销记录", result["content"])
        self.assertEqual(self.m.look(sid).url, self.site.url("/table"))

    def test_opening_another_tasks_tab_during_manual_login(self):
        sid = self.login_handoff()
        status, _ = self.req("POST", "/api/browser/input", {"session_id": sid, "kind": "click", "x": 0.94, "y": 0.88})
        self.assertEqual(status, 200)
        other = self.e.new_session()
        second = self.m.open(other, self.site.url("/table"))
        first = self.m.tab(sid)
        self.assertIsNot(first.handle["page"], second.handle["page"])
        self.assertEqual(first.url, self.site.url("/login"))
        self.assertEqual(self.e.status(sid), "waiting_input")
        self.hand_back(sid, btools.HANDOFF_GIVEUP)
        self.assertTrue(self.e.rt.wait_idle(sid, 5))
        self.assertNotIn("报销记录", self.e.results(sid)[-1]["content"])

    def test_cached_text_and_other_tasks_desktop_are_inaccessible(self):
        from types import SimpleNamespace
        from agent.tools import desktop, ToolError
        sid = self.login_handoff()
        ctx = SimpleNamespace(rt=self.e.rt, sid=sid)
        self.m.tab(sid).more = ["只在上一份快照中"]
        for kw in ({"more": True}, {"find": "密码"}, {"image": True}):
            with self.assertRaisesRegex(ToolError, "员工"):
                btools.browser_look(ctx, **kw)
        with patch.object(desktop, "_driver") as driver:
            for task in (sid, self.e.new_session()):
                ctx.sid = task
                for fn, args in ((desktop.desktop_look, {"image": True}), (desktop.desktop_open, {"app": "office"}),
                                 (desktop.desktop_do, {"action": "key", "text": "Enter"})):
                    with self.assertRaisesRegex(ToolError, "员工"):
                        fn(ctx, **args)
            driver.assert_not_called()
        self.hand_back(sid, btools.HANDOFF_GIVEUP)
        self.assertTrue(self.e.rt.wait_idle(sid, 6))

    def test_inflight_page_read_is_fenced_even_after_employee_returns(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        sid = self.sid
        tab = self.m.open(sid, self.site.url("/login"))
        read = self.m.driver.snapshot
        for original_fails in (False, True):
            started, finish = threading.Event(), threading.Event()
            def delayed(handle):
                started.set()
                self.assertTrue(finish.wait(4))
                if original_fails:
                    raise bmod.BrowserError("驱动报错里包含交接前的网页内容")
                return read(handle)
            with self.subTest(original_fails=original_fails), ThreadPoolExecutor(2) as pool, \
                 patch.object(self.m.driver, "snapshot", side_effect=delayed):
                old_read = pool.submit(self.m.look, sid)
                self.assertTrue(started.wait(3))
                take = pool.submit(self.m.take_handoff, sid, tab)
                self.assertTrue(wait_until(lambda: self.m.current_handoff(sid), 2))
                self.assertFalse(take.done())
                finish.set()
                token = take.result(3)
                self.m.release_handoff(sid, token)
                with self.assertRaisesRegex(bmod.EmployeeControl, "员工"):
                    old_read.result(3)

    def test_late_render_cannot_repopulate_old_page_fragments(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from types import SimpleNamespace
        ctx = SimpleNamespace(rt=self.e.rt, sid=self.sid, cfg=self.e.rt.cfg)
        tab = self.m.open(self.sid, self.site.url("/table"))
        entered, finish = Event(), Event()

        def render(*args):
            entered.set()
            self.assertTrue(finish.wait(4))
            return "之前的内容", ["已经被清理的旧缓存"]

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(btools.pageview, "render", render):
            lookup = pool.submit(btools.browser_look, ctx)
            self.assertTrue(entered.wait(4))
            token = self.m.take_handoff(self.sid, tab)
            self.m.verify_handoff(self.sid, token)
            self.m.release_handoff(self.sid, token)
            finish.set()
            with self.assertRaisesRegex(btools.ToolError, "员工"):
                lookup.result(4)
            self.assertFalse(tab.more)
            self.assertFalse(tab.refs)

    def test_old_refs_and_remaining_text_are_discarded_on_takeover(self):
        from types import SimpleNamespace
        tab = self.m.open(self.sid, self.site.url("/table"))
        tab.refs, tab.more = {"old": ("link", "旧链接")}, ["旧页面的剩余内容"]
        tab.inspect_cache[(tab.version, "old")] = {"name": "旧链接"}
        self.m.assess_cache[(self.sid, tab.version, "previous")] = {"display": {"page": "旧标题"}}
        token = self.m.take_handoff(self.sid, tab)
        self.assertFalse(tab.refs or tab.more or tab.inspect_cache)
        self.assertFalse(any(key[0] == self.sid for key in self.m.assess_cache))
        self.m.verify_handoff(self.sid, token)
        self.m.release_handoff(self.sid, token)
        ctx = SimpleNamespace(rt=self.e.rt, sid=self.sid)
        self.assertNotIn("旧页面", btools.browser_look(ctx, more=True))
        self.assertIsNone(self.m.inspect(self.sid, "old"))

    def test_giveup_preserves_employee_choice_after_close(self):
        sid = self.login_handoff()
        self.m.close_tab(sid)
        self.hand_back(sid, btools.HANDOFF_GIVEUP)
        self.assertTrue(self.e.rt.wait_idle(sid, 4))
        answers = self.e.events(sid, ("answer",))
        self.assertEqual([a["payload"]["text"] for a in answers], [btools.HANDOFF_GIVEUP])
        result = self.e.results(sid)[-1]
        self.assertTrue(result["ok"])
        self.assertIn(btools.HANDOFF_GIVEUP, result["content"])
        self.assertNotIn("登录 - 测试 OA", result["content"])

    def test_reopen_client_finds_live_handoff_and_continue_only_reveals_page(self):
        from playwright.sync_api import sync_playwright
        sid = self.login_handoff()
        self.e.rt.mq.add(sid, "核对清单")
        path = "/api/sessions/" + sid
        before = self.req("GET", path)[1]
        with sync_playwright() as pw:
            exe, _ = bmod.pick_browser(self.e.cfg)
            chrome = pw.chromium.launch(executable_path=exe, headless=True)
            context = chrome.new_context(viewport={"width": 1440, "height": 900})
            base = "http://127.0.0.1:%d/" % self.srv.port
            context.route("http*://**", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            first = context.new_page()
            first.goto(self.srv.url() + "#/task/" + sid, wait_until="domcontentloaded")
            first.locator(".hc-card").wait_for()
            first.close()

            page = context.new_page()
            page.set_default_timeout(5000)
            posts = []
            page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and path + "/" in r.url else None)
            page.goto(self.srv.url(), wait_until="domcontentloaded")
            def submit(selector, text):
                field = page.locator(selector)
                field.fill(text)
                field.press("Enter")

            submit("#home-input", "/resume")
            page.locator(".hc-card").wait_for()
            page.locator("#task-status").filter(has_text="等你输入密码").wait_for()
            # 也从已打开的同一对话查找；不换路由仍要显示找到的卡。
            found = page.locator("#toasts .toast").filter(has_text="已找回任务，等你输入密码。输入“继续”打开任务网页。")
            found.get_by_role("button", name="关闭").click()
            submit("#composer-input", "/resume")
            found.wait_for()
            toggle = page.locator("#btn-web-toggle")
            if toggle.get_attribute("aria-expanded") == "true":
                page.locator("#wp-close").click()
            submit("#composer-input", "继续")
            page.locator("#wp-handoff").get_by_role("button", name=btools.HANDOFF_DONE).wait_for()
            current = self.req("GET", path)[1]
            self.assertEqual(current["session"]["status"], "waiting_input")
            self.assertEqual((current["queue"], current["events"]), (before["queue"], before["events"]))
            self.assertEqual(self.m.view_state(sid)["url"], self.site.url("/login"))

            # 普通暂停/继续均不能替员工交还，队列仍在。
            self.e.rt.control(sid, "pause")
            self.e.rt.control(sid, "resume")
            after = self.req("GET", path)[1]
            self.assertEqual(after["session"]["status"], "waiting_input")
            self.assertEqual(after["queue"], before["queue"])
            self.assertFalse(self.e.events(sid, ("answer",)))
            self.assertEqual(posts, [])

    def test_chat_handoff_done_after_closed_tab_survives_reload(self):
        from playwright.sync_api import sync_playwright
        sid = self.login_handoff()
        q = self.e.events(sid, ("question",))[-1]
        with sync_playwright() as pw:
            exe, _ = bmod.pick_browser(self.e.cfg)
            chrome = pw.chromium.launch(executable_path=exe, headless=True)
            page = chrome.new_page(viewport={"width": 1440, "height": 900})
            base = "http://127.0.0.1:%d/" % self.srv.port
            page.route("http*://**", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            page.goto(self.srv.url() + "#/task/" + sid, wait_until="domcontentloaded")
            done = page.locator(".hc-card").get_by_role("button", name=btools.HANDOFF_DONE)
            done.wait_for(timeout=10000)
            self.m.close_tab(sid)
            with page.expect_response(lambda r: r.url.endswith("/handoff-answer"), timeout=5000) as answer:
                done.click()
            self.assertEqual(answer.value.request.post_data_json, {
                "question_seq": q["seq"], "call_id": q["payload"]["call_id"], "text": btools.HANDOFF_DONE})
            self.assertEqual(answer.value.json(), {"ok": True, "applied": True})
            self.assertTrue(self.e.rt.wait_idle(sid, 8))
            closed = page.get_by_text("任务网页已关闭，请重新打开网页。", exact=True)
            closed.wait_for(timeout=5000)
            page.reload(wait_until="domcontentloaded")
            closed.wait_for(timeout=5000)
            self.assertEqual(page.locator(".hc-card").count(), 0)
            self.assertEqual(len(self.e.events(sid, ("answer",))), 1)
            self.assertEqual(len(self.e.events(sid, ("user_message",))), 1)

    def test_completed_answer_with_unreadable_page(self):
        sid = self.login_handoff()
        with patch.object(self.m, "verify_handoff", side_effect=bmod.BrowserError("暂时读不到办公页面")):
            self.hand_back(sid)
            self.assertTrue(self.e.rt.wait_idle(sid, 4))
        result = self.e.results(sid)[-1]
        self.assertFalse(result["ok"])
        self.assertIn("用户已交还", result["content"])
        self.assertIn("无法核实", result["content"])
        self.assertNotIn("登录 - 测试 OA", result["content"])

    def test_human_check_restart_preserves_original_card(self):
        e = self.e
        sid = e.new_session()
        e.rt.emit(sid, "user_message", {"text": "打开"})
        q = e.rt.emit(sid, "question", {"call_id": "c_hc", "question": btools.HANDOFF_Q,
                                        "options": [btools.HANDOFF_DONE, btools.HANDOFF_GIVEUP], "kind": "human_check"})
        e.rt.store.set_session(sid, status="waiting_input")
        e.rt.recover()
        self.assertEqual(e.status(sid), "waiting_input")
        self.assertEqual(e.rt.store.pending_handoff(sid)["seq"], q["seq"])
        self.assertFalse(e.events(sid, ("answer",)))
        self.assertIn(sid, [task["id"] for task in e.rt.recoverable_sessions()])


if __name__ == "__main__":
    unittest.main()
