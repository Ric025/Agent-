"""真实 Chrome 中从右侧面板拖动普通音量控件。画面、输入、目标网页全部经过本机服务。"""
from __future__ import annotations

from contextlib import closing, contextmanager
import importlib.util
import unittest
from unittest.mock import patch

from helpers import ApiCase, wait_until
from agent import browser as bmod
from websites import PAGES, Site


VOLUME_PAGE = """<!doctype html><meta charset="utf-8"><title>音量</title>
<style>
body { background: white }
input { position: absolute; top: 120px; left: 100px; width: 550px; height: 28px;
        background: lime; appearance: none }
input::-webkit-slider-thumb { appearance: none; background: magenta; width: 32px; height: 32px }
button { position: absolute; top: 190px; left: 110px; padding: 20px 50px; background: blue; border: none }
</style>
<input type="range" aria-label="音量" value="10"><button aria-label="保存"></button>
<script>
window.result = {down: 0, up: 0, heldMoves: 0, saved: 0};
const slider = document.querySelector('input');
slider.onpointerdown = () => result.down++;
slider.onpointermove = ev => { if (ev.buttons === 1) result.heldMoves++ };
slider.onpointerup = () => result.up++;
document.querySelector('button').onclick = () => result.saved++;
</script>"""


# 根据用户实际看到的 JPEG 找滑块、轨道末端和按钮，坐标落在外层页面；不借用目标 DOM 的位置。
FRAME_POINTS = """() => {
    const image = document.querySelector('#wp-img');
    if (!image || !image.complete || !image.naturalWidth || !image.getBoundingClientRect().width) return null;
    const w = image.naturalWidth, h = image.naturalHeight, canvas = document.createElement('canvas');
    canvas.width = w; canvas.height = h;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(image, 0, 0);
    const data = ctx.getImageData(0, 0, w, h).data, marks = {};
    for (let y=0; y<h; y+=4) for (let x=0; x<w; x+=4) {
        const i=(y*w+x)*4, r=data[i], g=data[i+1], b=data[i+2];
        const color = r>210 && g<40 && b>210 ? 'thumb'
                    : g>210 && r<40 && b<40 ? 'track'
                    : b>210 && g<40 && r<40 ? 'save' : null;
        if (!color) continue;
        const m = marks[color] || (marks[color]={left:x,right:x,top:y,bottom:y});
        m.left=Math.min(m.left,x); m.right=Math.max(m.right,x); m.bottom=y;
    }
    if (!marks.thumb || !marks.track || !marks.save) return null;
    const box=image.getBoundingClientRect(), out={};
    for (const [key, m] of Object.entries(marks)) {
        const x = key === 'track' ? m.right-16 : (m.left+m.right)/2;
        out[key]=[box.left+x/w*box.width, box.top+(m.top+m.bottom)/2/h*box.height];
    }
    return out;
}"""


@unittest.skipUnless(importlib.util.find_spec("playwright"), "没有安装 playwright")
class PanelDrag(ApiCase):
    env_kw = {"browser": {"view": "panel", "allow_local": True, "allowed_domains": ["127.0.0.1"]}}

    @contextmanager
    def live_panel(self, *, reopen=False, fail_first_size=False, mjpeg=False):
        from playwright.sync_api import sync_playwright

        allowed, why = bmod.component_ok(self.e.cfg)
        if not allowed:
            self.skipTest(why)
        self.manager = bmod.get(self.e.rt)
        self.sid = self.e.new_session()
        with patch.dict(PAGES, {"/volume": lambda _: VOLUME_PAGE}), closing(Site()) as site:
            try:
                self.manager.open(self.sid, site.url("/volume"))
                if reopen:
                    # 另一个尺寸的面板刚刚关闭，本机已有可立刻重放的旧画面。
                    self.manager.watch(self.sid)
                    try:
                        old = self.manager.wait_frame(self.sid, 0, 10)
                        self.assertIsNotNone(old)
                    finally:
                        self.manager.unwatch(self.sid)
                with sync_playwright() as pw:
                    exe, _ = bmod.pick_browser(self.e.cfg)
                    chrome = pw.chromium.launch(executable_path=exe, headless=True)
                    page = chrome.new_page(viewport={"width": 1440, "height": 900})
                    if mjpeg:
                        page.add_init_script("window.ReadableStream = undefined")
                    base = "http://127.0.0.1:%d/" % self.srv.port
                    page.route("http*://**", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
                    if fail_first_size:
                        requests = []

                        def interrupt_once(route):
                            requests.append("size")
                            if len(requests) == 1:
                                route.abort()
                            else:
                                route.continue_()

                        page.route(base + "api/browser/size", interrupt_once)
                        page.on("request", lambda r: requests.append("view")
                                if r.url.startswith(base + "api/browser/view?") else None)
                    page.goto(self.srv.url() + "#/task/" + self.sid, wait_until="domcontentloaded")
                    toggle = page.locator("#btn-web-toggle")
                    toggle.wait_for(state="visible")
                    if toggle.get_attribute("aria-expanded") != "true":
                        toggle.click()
                    coords = page.wait_for_function(FRAME_POINTS, timeout=15000).json_value()
                    if fail_first_size:
                        self.assertEqual(requests[:3], ["size", "size", "view"])
                    yield page, coords
            finally:
                self.manager.close()

    def target(self, expression):
        return self.manager.call(lambda _: self.manager.tab(self.sid).handle["page"].evaluate(expression))

    def test_reopen_uses_new_viewport_from_the_first_frame(self):
        with self.live_panel(reopen=True) as (page, coords):
            # 立即按员工看到的首帧点击，旧画面高度不同会点到别处。
            page.mouse.click(*coords["save"])
            self.assertTrue(wait_until(lambda: self.target("result.saved === 1"), 3))
            self.assertEqual(self.target("result.down"), 0)

    def test_retry_size_before_fetching_the_first_frame(self):
        with self.live_panel(fail_first_size=True) as (page, coords):
            page.mouse.click(*coords["save"])
            self.assertTrue(wait_until(lambda: self.target("result.saved === 1"), 3))

    def test_fallback_stream_enables_clicks_on_real_frame(self):
        with self.live_panel(mjpeg=True, reopen=True) as (page, coords):
            self.assertTrue(page.locator("#wp-img").evaluate(
                "e => e.src.includes('/api/browser/view?') && !e.src.includes('mode=frames')"))
            page.mouse.click(*coords["save"])
            self.assertTrue(wait_until(lambda: self.target("result.saved === 1"), 3))

    def test_drag_slider_then_click_once(self):
        with self.live_panel() as (page, coords):
            page.mouse.move(*coords["thumb"])
            page.mouse.down()
            try:
                page.mouse.move(*coords["track"], steps=10)
                held = wait_until(lambda: self.target("result.heldMoves > 0 && +document.querySelector('input').value > 75"), 4)
                self.assertTrue(held, "松开鼠标前，目标页应已收到按住移动，音量应随手势变化")
            finally:
                page.mouse.up()
            self.assertTrue(wait_until(lambda: self.target("result.up === 1"), 4))
            page.mouse.click(*coords["save"])
            self.assertTrue(wait_until(lambda: self.target("result.saved > 0"), 4))
            self.assertEqual(self.target("[result.down, result.up, result.saved]"), [1, 1, 1])

    def test_closing_panel_releases_held_pointer(self):
        with self.live_panel() as (page, coords):
            page.mouse.move(*coords["thumb"])
            page.mouse.down()
            try:
                page.mouse.move(*coords["track"], steps=4)
                self.assertTrue(wait_until(lambda: self.target("result.heldMoves > 0"), 4))
                # 通过界面的关闭按钮卸下面板，而外层浏览器的鼠标仍按着。
                page.locator("#wp-close").evaluate("button => button.click()")
                self.assertTrue(wait_until(lambda: self.target("result.up === 1"), 4),
                                "面板关闭时应在目标网页释放按住的鼠标")
            finally:
                page.mouse.up()
            self.assertEqual(self.target("[result.down, result.up, result.saved]"), [1, 1, 0])


if __name__ == "__main__":
    unittest.main()
