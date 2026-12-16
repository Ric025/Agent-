"""钩子的接口（docs/钩子.md）。

- GET  /api/hooks        开关、每条钩子和它最近一次的结果、六个时机的说明、最近的运行记录
- POST /api/hooks/test   {"rule": {…}} 或 {"id": "…"}：用一份样例情况跑一次，返回退出码、输出、会被怎么理解
- 设置 hooks：{"enabled": bool, "rules": [{id, name, event, match, command, timeout, required, enabled}]}，整项替换
钩子是要在这台电脑上执行的命令：只有带令牌的本机界面能改，公司共享目录不能下发（agent/shared.py 的 FORBIDDEN）。"""
from __future__ import annotations

from .server import route, HTTPError, SETTINGS_EXT
from . import hooks as hk


def _clean(h, v):
    try:
        return hk.clean(v)
    except ValueError as e:
        raise HTTPError(400, str(e))


SETTINGS_EXT["hooks"] = _clean


@route("GET", "/api/hooks")
def api_hooks(h, qs):
    h.send_json(hk.get(h.rt).public())


@route("POST", "/api/hooks/test")
def api_hooks_test(h, qs):
    b = h.body()
    rule = b.get("rule")
    if rule is None and b.get("id"):
        rule = next((r for r in (h.rt.cfg.get("hooks", "rules") or []) if isinstance(r, dict) and r.get("id") == b.get("id")), None)
        if rule is None:
            raise HTTPError(404, "没有这条钩子")
    try:
        h.send_json(hk.get(h.rt).test(rule))
    except ValueError as e:
        raise HTTPError(400, str(e))
