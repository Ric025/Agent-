"""版本 40："交互界面：动画效果、操作简捷程度优化"。真的前端 + 临时本机服务 + 假模型，在无界面浏览器里走一遍。

两件事：
1. 该动的地方在动（换页、菜单、侧栏、步骤、新出来的一条），不该动的不动（看历史、系统选了"减少动态效果"）。
2. 少点一下：光标自己回到输入框、几个快捷键、键盘批准只限平常的动作、成品卡片上的"打开"。
"""
import importlib.util
import os
from pathlib import Path
import unittest
from unittest import mock
from urllib.parse import urlsplit

from helpers import ApiCase, wait_until

from agent import sysopen


def tc(*calls, content="", delay=0.0):
    return {"content": content, "tool_calls": list(calls), "delay": delay}


# 这一刻正在跑的动画、过渡：["<元素 id 或 class>:<动画名或属性>", …]
RUNNING = """() => document.getAnimations().filter(a => a.playState === 'running' || a.pending).map(a => {
  const t = a.effect && a.effect.target;
  return ((t && (t.id || (typeof t.className === 'string' ? t.className : ''))) || '?') + ':' + (a.animationName || a.transitionProperty || 'script');
})"""

# 改地址、等界面换完页，再看哪些动画在跑
GO = """async (hash) => {
  const done = new Promise(r => addEventListener('hashchange', () => requestAnimationFrame(() => r()), { once: true }));
  location.hash = hash;
  await done;
  return (%s)();
}""" % RUNNING

# 没有东西在动了（跑完、留着最后一帧的不算）
SETTLED = "() => !document.getAnimations().some(a => a.playState === 'running' || a.pending)"

# 先装好"看见了就记一笔"的探子，再去触发动作：动画只有两三百毫秒，等触发完再去看，慢的机器上会错过。
WATCH = """([name, test]) => {
  window.__seen = window.__seen || {};
  window.__seen[name] = false;
  const hit = new Function('a', 'return ' + test);
  const tick = () => {
    if (document.getAnimations().some(a => { try { return hit(a); } catch (e) { return false; } })) window.__seen[name] = true;
    else requestAnimationFrame(tick);
  };
  tick();
}"""

ACTIVE = "() => { const a = document.activeElement; return a ? a.tagName + '#' + (a.id || '') : ''; }"


@unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
class MotionCase(ApiCase):
    env_kw = {"mode": "auto"}
    reduced = False

    def setUp(self):
        super().setUp()
        from playwright.sync_api import sync_playwright, expect
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        if not Path(pw.chromium.executable_path).is_file():
            self.skipTest("没有已安装的 Chromium")
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.expect = expect
        ctx = browser.new_context(viewport={"width": 1300, "height": 860},
                                  reduced_motion="reduce" if self.reduced else "no-preference")
        self.page = page = ctx.new_page()
        page.set_default_timeout(8000)
        self.errors, self.posts = [], []
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        host = urlsplit(self.srv.url()).netloc

        def gate(route):
            req = route.request
            url = urlsplit(req.url)
            if url.netloc != host:
                self.errors.append("请求了外面的地址：" + str(url.hostname))
                return route.abort()
            if req.method == "POST":
                self.posts.append((url.path, req.post_data or ""))
            return route.continue_()
        page.route("**/*", gate)
        self.opened, self.revealed = [], []
        for name, target in (("open_file", self.opened), ("reveal", self.revealed)):
            p = mock.patch.object(sysopen, name, lambda path, t=target: t.append(os.path.basename(path)))
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        try:
            self.assertEqual(self.errors, [])
        finally:
            super().tearDown()

    # ---- 帮手

    def home(self):
        self.page.goto(self.srv.url() + "#/cariai/new")
        self.expect(self.page.locator("#home-input")).to_be_visible()

    def play(self, *items):
        self.e.mock.script[:] = list(items)

    def send(self, text="做一份本周汇总"):
        page = self.page
        page.fill("#home-input", text)
        page.keyboard.press("Enter")
        page.wait_for_url("**/task/**")
        return page.url.rsplit("/", 1)[-1].split("?")[0]

    def wait(self, sid, *statuses, timeout=20.0):
        self.assertTrue(wait_until(lambda: self.e.status(sid) in statuses, timeout), self.e.status(sid))

    def watch(self, name, test):
        """从现在起盯着：出现过满足 test（一段以动画 a 为参数的 JS 表达式）的动画，就记下来。"""
        self.page.evaluate(WATCH, [name, test])

    def seen(self, name):
        self.page.wait_for_function("name => window.__seen && window.__seen[name]", arg=name)

    def running(self):
        return self.page.evaluate(RUNNING)

    def active(self):
        return self.page.evaluate(ACTIVE)

    def decides(self):
        return [p for p in self.posts if p[0].endswith("/decide")]


class Motion(MotionCase):
    def test_changing_page_fades_the_new_page_in(self):
        self.home()
        anims = self.page.evaluate(GO, "#/cariai/memory")
        self.assertIn("view-page:view-enter", anims)
        anims = self.page.evaluate(GO, "#/cariai/skills")
        self.assertIn("view-page:view-enter", anims, "页面之间互相换也要有")
        anims = self.page.evaluate(GO, "#/cariai/new")
        self.assertIn("view-home:view-enter", anims)
        # 动画不留尾巴：跑完以后页面上不能多出一层变换（会带歪里面固定定位的东西）
        self.page.wait_for_function("() => !document.getAnimations().some(a => a.animationName === 'view-enter')")
        self.assertEqual(self.page.evaluate("() => getComputedStyle(document.getElementById('view-home')).translate"), "none")

    def test_menu_fades_out_instead_of_vanishing_and_then_is_really_gone(self):
        self.home()
        page = self.page
        page.locator("#home-composer .mode-pill, #home-composer [aria-haspopup='menu']").first.click()
        menu = page.locator(".menu:not([hidden])").first
        self.expect(menu).to_be_visible()
        mid = menu.get_attribute("id")
        page.wait_for_function(SETTLED)
        self.assertEqual(page.evaluate("id => getComputedStyle(document.getElementById(id)).opacity", mid), "1")
        state = page.evaluate("""id => {
          const el = document.getElementById(id);
          document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
          return { hidden: el.hidden, display: getComputedStyle(el).display, events: getComputedStyle(el).pointerEvents };
        }""", mid)
        self.assertTrue(state["hidden"], "关掉这件事是立刻生效的")
        self.assertNotEqual(state["display"], "none", "还在淡出，不是一下没了")
        self.assertEqual(state["events"], "none", "淡出的这一小会儿点不到它")
        page.wait_for_function("id => getComputedStyle(document.getElementById(id)).display === 'none'", arg=mid)

    def test_popups_do_not_scale(self):
        """脚本要在菜单刚出来时量它里面的位置；一缩放就量不准（选中的行会露半截在外面）。"""
        css = (Path(__file__).resolve().parent.parent / "ui" / "app.css").read_text(encoding="utf-8")
        part = css[css.index("版本 40：动效补齐"):]
        start = part[part.index("@starting-style"):part.index("/* 弹窗（<dialog>）")]
        self.assertNotIn("scale", start)

    def test_sidebar_and_right_panel_slide(self):
        self.home()
        page = self.page
        self.watch("cols", "a.transitionProperty === 'grid-template-columns'")
        page.keyboard.press("Control+Shift+S")
        self.seen("cols")
        self.assertTrue(page.evaluate("() => document.body.classList.contains('side-mini')"))
        page.wait_for_function(SETTLED)
        wide = page.evaluate("() => document.querySelector('.sidebar').getBoundingClientRect().width")
        page.keyboard.press("Control+Shift+S")
        page.wait_for_function("() => !document.body.classList.contains('side-mini')")
        page.wait_for_function(SETTLED)
        self.assertGreater(page.evaluate("() => document.querySelector('.sidebar').getBoundingClientRect().width"), wide + 100)

    def test_new_entries_arrive_but_history_does_not_replay(self):
        self.play(tc(("write_file", {"path": "本周汇总.md", "content": "# 本周\n\n- 一\n"}), delay=0.2),
                    {"content": "做好了，存成了 本周汇总.md。", "delay": 0.2})
        self.home()
        page = self.page
        page.fill("#home-input", "做一份本周汇总")
        # 输入框从首页的位置落到对话底下（脚本做的动画：没有动画名，也不是过渡）
        self.watch("dock", "a.effect && a.effect.target && a.effect.target.id === 'task-composer' && !a.animationName && !a.transitionProperty")
        page.keyboard.press("Enter")
        self.seen("dock")
        page.wait_for_url("**/task/**")
        sid = page.url.rsplit("/", 1)[-1].split("?")[0]
        self.wait(sid, "done")
        self.expect(page.locator(".file-card")).to_have_count(1)
        self.assertGreater(page.locator("#timeline .tl-enter").count(), 0, "新出来的回答、成品卡片要有进场")
        self.assertEqual(page.locator("#timeline .msg-user.tl-enter").count(), 0, "自己发的那条有它自己的动画，不叠两个")
        page.reload()
        self.expect(page.locator(".file-card")).to_have_count(1)
        self.assertEqual(page.locator("#timeline .tl-enter").count(), 0, "回头看以前的对话：整页一起出来，不逐条再演一遍")
        self.assertNotIn("task-composer:script", self.running(), "不是刚发出去的，输入框不用再落一次")

    def test_steps_slide_open_and_closed(self):
        self.play(tc(("write_file", {"path": "a.md", "content": "一"})), tc(("write_file", {"path": "b.md", "content": "二"})),
                    {"content": "两个文件都写好了。"})
        self.home()
        sid = self.send("写两个文件")
        self.wait(sid, "done")
        page = self.page
        line = page.locator(".steps-line").first
        self.expect(line).to_be_visible()
        page.wait_for_function(SETTLED)
        line.click()
        body = page.locator(".steps-body").first
        self.expect(body).to_be_visible()
        page.wait_for_function(SETTLED)
        self.assertEqual(body.evaluate("e => e.style.height"), "", "展开完不留写死的高度（里面的内容还会变长）")
        full = body.bounding_box()["height"]
        self.assertGreater(full, 20)
        page.locator(".steps-line").first.click()
        self.expect(page.locator(".steps-body")).to_have_count(0)
        page.locator(".steps-line").first.click()
        self.expect(page.locator(".steps-body").first).to_be_visible()


class ReducedMotion(MotionCase):
    """系统里选了"减少动态效果"：什么都不动，功能一样。"""
    reduced = True

    def test_nothing_moves_and_everything_still_works(self):
        self.play(tc(("write_file", {"path": "a.md", "content": "一"})), {"content": "写好了。"})
        self.home()
        page = self.page
        self.assertEqual(page.evaluate(GO, "#/cariai/memory"), [])
        self.assertEqual(page.evaluate(GO, "#/cariai/new"), [])
        page.keyboard.press("Control+/")
        self.expect(page.locator("#keys-dialog")).to_be_visible()
        page.keyboard.press("Escape")
        self.expect(page.locator("#keys-dialog")).to_be_hidden()
        sid = self.send()
        self.wait(sid, "done")
        self.expect(page.locator(".file-card")).to_have_count(1)
        self.assertEqual(page.locator("#timeline .tl-enter").count(), 0)
        self.assertEqual([a for a in self.running() if "script" in a], [], "脚本做的动画也都不跑")
        page.locator(".steps-line").first.click()
        self.expect(page.locator(".steps-body").first).to_be_visible()
        page.locator(".steps-line").first.click()
        self.expect(page.locator(".steps-body")).to_have_count(0)
        page.keyboard.press("Control+Shift+S")
        self.assertTrue(page.evaluate("() => document.body.classList.contains('side-mini')"))


class Focus(MotionCase):
    def test_after_sending_you_can_keep_typing(self):
        self.play({"content": "好的。", "delay": 0.3})
        self.home()
        self.expect(self.page.locator("#home-input")).to_be_focused()
        sid = self.send("你好")
        self.expect(self.page.locator("#composer-input")).to_be_focused()
        self.page.keyboard.type("再补充一句")
        self.assertEqual(self.page.input_value("#composer-input"), "再补充一句")
        self.wait(sid, "done")
        self.expect(self.page.locator("#composer-input")).to_be_focused()
        self.assertEqual(self.page.input_value("#composer-input"), "再补充一句", "做完时不动已经打的字")

    def test_opening_a_conversation_from_the_list_puts_the_cursor_in_the_input(self):
        self.play({"content": "好的。"})
        sid = self.e.start("第一件事")
        self.wait(sid, "done")
        self.home()
        page = self.page
        page.locator("#home-input").evaluate("e => e.blur()")
        page.locator("a[href*='/task/%s']" % sid).first.click()
        page.wait_for_url("**/task/" + sid)
        self.expect(page.locator("#composer-input")).to_be_focused()

    def test_does_not_take_the_cursor_from_another_field_or_an_open_popup(self):
        self.play({"content": "好的。", "delay": 0.8})
        self.home()
        page = self.page
        sid = self.send("你好")
        page.keyboard.press("Control+K")
        box = page.locator("#palette input").first
        self.expect(box).to_be_focused()
        page.keyboard.type("设")
        self.wait(sid, "done")
        page.wait_for_timeout(250)
        self.expect(box).to_be_focused()
        self.assertEqual(box.input_value(), "设")
        page.keyboard.press("Escape")
        self.expect(page.locator("#palette")).to_be_hidden()

    def test_does_not_disturb_a_text_selection(self):
        self.play({"content": "这一段话是给你复制用的。", "delay": 0.1}, {"content": "第二次回答。", "delay": 0.8})
        self.home()
        page = self.page
        sid = self.send("你好")
        self.wait(sid, "done")
        self.expect(page.locator(".msg-agent").first).to_contain_text("复制用的")
        page.fill("#composer-input", "再来一次")
        page.keyboard.press("Enter")
        self.wait(sid, "running", "done")
        page.evaluate("""() => {
          document.activeElement && document.activeElement.blur();
          const r = document.createRange();
          r.selectNodeContents(document.querySelector('.msg-agent'));
          const s = getSelection(); s.removeAllRanges(); s.addRange(r);
        }""")
        self.wait(sid, "done")
        self.expect(page.locator(".msg-agent")).to_have_count(2)
        page.wait_for_timeout(250)
        self.assertIn("复制用的", page.evaluate("() => String(getSelection())"))
        self.assertEqual(self.active(), "BODY#")

    def test_choosing_from_the_inputs_own_menu_returns_the_cursor_to_the_input(self):
        """选完批准方式就是要接着打字：光标回输入框。按 Esc 不选就关：焦点回到那个按钮（键盘用户照旧）。"""
        self.home()
        page = self.page
        pill = page.locator("#home-mode")
        pill.click()
        menu = page.locator("#mode-menu")
        self.expect(menu).to_be_visible()
        menu.locator(".menu-item", has_text="每步都问").click()
        self.expect(menu).to_be_hidden()
        self.expect(page.locator("#home-input")).to_be_focused()
        self.expect(pill).to_contain_text("每步都问")
        pill.click()
        self.expect(menu).to_be_visible()
        page.keyboard.press("Escape")
        self.expect(menu).to_be_hidden()
        self.expect(pill).to_be_focused()

    def test_touch_screens_are_left_alone(self):
        """触屏上把光标放进输入框会把键盘顶出来、挡住半个屏幕。"""
        js = (Path(__file__).resolve().parent.parent / "ui" / "app.js").read_text(encoding="utf-8")
        body = js[js.index("function focusComposer(how)"):js.index("function toggleSide()")]
        self.assertIn("(pointer: coarse)", body)
        self.assertLess(body.index("how !== 'key'"), body.index("(pointer: coarse)"), "人自己按快捷键要的，照给")


class Shortcuts(MotionCase):
    def test_list_opens_and_closes_and_returns_the_cursor(self):
        self.home()
        page = self.page
        self.expect(page.locator("#home-input")).to_be_focused()
        page.keyboard.press("Control+/")
        dlg = page.locator("#keys-dialog")
        self.expect(dlg).to_be_visible()
        self.expect(page.locator("#scrim")).to_be_visible()
        rows = dlg.locator("dt")
        self.assertGreaterEqual(rows.count(), 8)
        self.assertEqual(rows.count(), dlg.locator("dd").count())
        self.expect(dlg).to_contain_text("开一个新对话")
        self.expect(page.locator("#keys-close")).to_be_focused()
        page.keyboard.press("Escape")
        self.expect(dlg).to_be_hidden()
        self.expect(page.locator("#scrim")).to_be_hidden()
        self.expect(page.locator("#home-input")).to_be_focused()
        page.keyboard.press("Control+/")
        self.expect(dlg).to_be_visible()
        page.keyboard.press("Control+/")
        self.expect(dlg).to_be_hidden()
        # 查找框里也找得到
        page.keyboard.press("Control+K")
        page.keyboard.type("快捷键")
        self.expect(page.locator("#palette")).to_contain_text("快捷键一览")
        page.keyboard.press("Enter")
        self.expect(dlg).to_be_visible()
        page.locator("#scrim").click(position={"x": 5, "y": 5})
        self.expect(dlg).to_be_hidden()

    def test_new_conversation_sidebar_and_back_to_the_input(self):
        self.play({"content": "好的。"})
        self.home()
        page = self.page
        sid = self.send("你好")
        self.wait(sid, "done")
        page.locator(".steps-line, .msg-act, #task-title").first.focus()
        page.keyboard.press("Shift+Escape")
        self.expect(page.locator("#composer-input")).to_be_focused()
        page.keyboard.press("Control+Shift+S")
        self.assertTrue(page.evaluate("() => document.body.classList.contains('side-mini')"))
        self.assertEqual(page.evaluate("() => localStorage.getItem('ca.side')"), "mini")
        page.keyboard.press("Control+Shift+S")
        self.assertFalse(page.evaluate("() => document.body.classList.contains('side-mini')"))
        page.keyboard.press("Control+Shift+O")
        page.wait_for_url("**/new")
        self.expect(page.locator("#home-input")).to_be_focused()

    def test_typing_chinese_never_triggers_a_shortcut(self):
        """输入法正在选字时按的键不算（isComposing）。"""
        self.home()
        page = self.page
        page.evaluate("""() => document.dispatchEvent(new KeyboardEvent('keydown',
          { key: '/', code: 'Slash', ctrlKey: true, isComposing: true, bubbles: true }))""")
        page.wait_for_timeout(100)
        self.expect(page.locator("#keys-dialog")).to_be_hidden()


class KeyboardApproval(MotionCase):
    env_kw = {"mode": "manual"}

    def test_ctrl_enter_approves_the_one_ordinary_step_waiting(self):
        self.play(tc(("write_file", {"path": "汇总.md", "content": "# 汇总\n"})), {"content": "写好了。"})
        self.home()
        page = self.page
        sid = self.send("写一份汇总")
        self.wait(sid, "waiting_approval")
        card = page.locator("section.approve")
        self.expect(card).to_be_visible()
        ok = card.get_by_role("button", name="批准", exact=True)
        self.expect(ok).to_be_visible()
        self.expect(ok.locator(".key-hint")).to_have_count(1)
        self.assertIn("Enter", ok.get_attribute("title") or "")
        self.expect(page.locator("#composer-input")).to_be_focused()
        page.keyboard.press("Control+Enter")
        self.wait(sid, "done")
        self.assertEqual(len(self.decides()), 1)
        self.assertIn('"allow":true', self.decides()[0][1].replace(" ", ""))
        self.assertNotIn('"always":true', self.decides()[0][1].replace(" ", ""), "键盘批准只管这一次")
        self.assertEqual(self.e.read("汇总.md"), "# 汇总\n")
        self.expect(page.locator("#composer-input")).to_be_focused()

    def test_not_while_there_is_text_in_the_input(self):
        self.play(tc(("write_file", {"path": "汇总.md", "content": "x"})), {"content": "写好了。"})
        self.home()
        page = self.page
        sid = self.send("写一份汇总")
        self.wait(sid, "waiting_approval")
        self.expect(page.locator("section.approve")).to_be_visible()
        page.fill("#composer-input", "等一下，先别写")
        page.keyboard.press("Control+Enter")
        page.wait_for_timeout(300)
        self.assertEqual(self.decides(), [], "输入框里有字：这一下是发消息，不是批准")

    def test_not_when_two_steps_wait_or_a_popup_is_open(self):
        self.play(tc(("write_file", {"path": "a.md", "content": "一"}), ("write_file", {"path": "b.md", "content": "二"})),
                    {"content": "写好了。"})
        self.home()
        page = self.page
        sid = self.send("写两个文件")
        self.wait(sid, "waiting_approval")
        cards = page.locator("section.approve")
        self.expect(cards.first).to_be_visible()
        if cards.count() >= 2:
            self.expect(page.locator("section.approve .key-hint")).to_have_count(0)
            page.keyboard.press("Control+Enter")
            page.wait_for_timeout(300)
            self.assertEqual(self.decides(), [], "两步在等：不猜是哪一步")
        else:
            page.keyboard.press("Control+/")
            self.expect(page.locator("#keys-dialog")).to_be_visible()
            page.keyboard.press("Control+Enter")
            page.wait_for_timeout(300)
            self.assertEqual(self.decides(), [], "快捷键表开着：不批准")


class KeyboardApprovalLimits(MotionCase):
    env_kw = {"mode": "auto"}

    def test_changing_your_own_file_must_be_clicked(self):
        """改你的原文件（还有删除、付款、替你提交）不能用键盘批准。"""
        self.e.write("汇总.md", "上周的汇总\n")
        self.play(tc(("write_file", {"path": "汇总.md", "content": "这周的\n"})), {"content": "改好了。"})
        self.home()
        page = self.page
        sid = self.send("把汇总改成这周的")
        self.wait(sid, "waiting_approval")
        card = page.locator("section.approve")
        self.expect(card).to_be_visible()
        self.expect(card.locator(".key-hint")).to_have_count(0)
        page.keyboard.press("Control+Enter")
        page.wait_for_timeout(400)
        self.assertEqual(self.decides(), [])
        self.assertEqual(self.e.status(sid), "waiting_approval")
        self.assertEqual(self.e.read("汇总.md"), "上周的汇总\n")
        card.get_by_role("button", name="批准", exact=True).click()
        self.wait(sid, "done")
        self.assertEqual(self.e.read("汇总.md"), "这周的\n")

    def test_ctrl_enter_continues_a_paused_task(self):
        self.play({"content": "第一段。", "delay": 1.5}, {"content": "接着做完了。"})
        self.home()
        page = self.page
        sid = self.send("做件事")
        self.wait(sid, "running")
        st, _ = self.req("POST", "/api/sessions/%s/control" % sid, {"op": "pause"})
        self.assertEqual(st, 200)
        self.wait(sid, "paused")
        self.expect(page.locator("#task-banner")).to_contain_text("继续")
        page.locator("#composer-input").focus()
        page.keyboard.press("Control+Enter")
        self.wait(sid, "running", "done")
        self.wait(sid, "done")
        self.assertTrue([p for p in self.posts if p[0].endswith("/control") and "resume" in p[1]])


class OpenWithSystem(MotionCase):
    def test_file_card_opens_with_the_computers_program_and_shift_click_shows_the_folder(self):
        self.play(tc(("write_file", {"path": "成品/本周汇总.md", "content": "# 本周\n"})), {"content": "做好了。"})
        self.home()
        page = self.page
        sid = self.send()
        self.wait(sid, "done")
        card = page.locator(".file-card")
        self.expect(card).to_have_count(1)
        btn = card.get_by_role("button", name="用电脑上的程序打开 本周汇总.md")
        self.expect(btn).to_have_text("打开")
        before = len(self.e.events(sid))
        with page.expect_response(lambda r: r.url.endswith("/api/open")) as got:
            btn.click()
        self.assertEqual(got.value.status, 200)
        self.assertEqual((self.opened, self.revealed), (["本周汇总.md"], []))
        with page.expect_response(lambda r: r.url.endswith("/api/open")):
            btn.click(modifiers=["Shift"])
        self.assertEqual((self.opened, self.revealed), (["本周汇总.md"], ["本周汇总.md"]))
        sent = [p[1] for p in self.posts if p[0] == "/api/open"]
        self.assertIn("成品/本周汇总.md", sent[0])
        self.assertIn('"reveal":false', sent[0].replace(" ", ""))
        self.assertIn('"reveal":true', sent[1].replace(" ", ""))
        # 预览、下载都还在，各管各的
        self.expect(card.locator(".fc-open")).to_have_count(1)
        self.expect(card.locator(".fc-dl")).to_have_count(1)
        self.assertEqual(len(self.e.events(sid)), before, "人点的打开不算 Agent 的动作：对话记录里一条都不多")

    def test_right_panel_list_and_preview_have_it_too(self):
        self.play(tc(("write_file", {"path": "本周汇总.md", "content": "# 本周\n"})), {"content": "做好了。"})
        self.home()
        page = self.page
        sid = self.send()
        self.wait(sid, "done")
        self.expect(page.locator(".file-card")).to_have_count(1)
        if page.evaluate("() => document.body.classList.contains('right-closed')"):
            page.get_by_role("button", name="计划与成品").click()
        row = page.locator(".artifacts .art").first
        self.expect(row.locator(".art-sys")).to_have_text("打开")
        with page.expect_response(lambda r: r.url.endswith("/api/open")):
            row.locator(".art-sys").click()
        self.assertEqual(self.opened, ["本周汇总.md"])
        row.locator(".art-open").click()
        head = page.locator("#rp-preview .pv-head")
        self.expect(head.locator(".pv-sys")).to_have_text("打开")
        with page.expect_response(lambda r: r.url.endswith("/api/open")):
            head.locator(".pv-sys").click()
        self.assertEqual(self.opened, ["本周汇总.md", "本周汇总.md"])

    def test_a_script_is_pointed_at_not_run_and_the_reason_is_shown(self):
        self.play(tc(("write_file", {"path": "整理.bat", "content": "echo hi\n"})), {"content": "写好了。"})
        self.home()
        page = self.page
        sid = self.send("写一个批处理")
        self.wait(sid, "done", "waiting_approval")
        if self.e.status(sid) == "waiting_approval":
            page.locator("section.approve").get_by_role("button", name="批准", exact=True).click()
            self.wait(sid, "done")
        self.expect(page.locator(".file-card")).to_have_count(1)
        page.locator(".file-card .fc-sys").click()
        self.expect(page.locator("#toasts")).to_contain_text("不替你直接打开")
        self.assertEqual((self.opened, self.revealed), ([], ["整理.bat"]))

    def test_failure_is_said_in_words(self):
        self.play(tc(("write_file", {"path": "a.md", "content": "一"})), {"content": "写好了。"})
        self.home()
        page = self.page
        sid = self.send()
        self.wait(sid, "done")

        def boom(path):
            raise sysopen.OpenError("没能打开：没有关联的程序")
        with mock.patch.object(sysopen, "open_file", boom):
            page.locator(".file-card .fc-sys").click()
            self.expect(page.locator("#toasts")).to_contain_text("没有关联的程序")


if __name__ == "__main__":
    unittest.main()
