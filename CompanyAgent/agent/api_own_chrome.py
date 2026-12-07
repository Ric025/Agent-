"""用你自己的 Chrome 的接口（版本 30，agent/chrome_relay.py、CompanyAgent/chrome-extension/）。

- GET  /api/browser/own        开没开、扩展连上没有、Chrome 和扩展的版本、配对码、扩展所在的文件夹、允许的网站
- POST /api/browser/own/renew  换一个配对码（旧的立刻作废，扩展要重新贴）
- 设置 browser.view = "own" 时启动本机中转（扩展才连得上）；换走时停掉。换了显示方式也把正在用的浏览器关掉，下次按新的方式开。
配对码等于"谁能让助手在你的 Chrome 里操作"：只有带令牌的本机界面看得到。"""
from __future__ import annotations

from .server import route, SETTINGS_AFTER
from . import chrome_relay


@route("GET", "/api/browser/own")
def api_own(h, qs):
    h.send_json(chrome_relay.status(h.rt))


@route("POST", "/api/browser/own/renew")
def api_own_renew(h, qs):
    err = chrome_relay.renew_key(h.rt)
    h.send_json(dict(chrome_relay.status(h.rt), error=err or ""))


def _after(h, b):
    br = b.get("browser") if isinstance(b, dict) else None
    if not isinstance(br, dict):
        return
    if "view" in br:
        h.rt.close_browser()            # 换了显示方式：下次按新的方式开（登录状态留着）
    if "view" in br or "own" in br:
        chrome_relay.sync(h.rt)


SETTINGS_AFTER.append(_after)
