"""多端接入的接口（版本 28，agent/gateway/）。

- GET  /api/gateway                    总开关、每个平台的情况（开没开、填没填好、连上没有、报什么错、要填哪几项）、等着批准的和已经批准的人
- POST /api/gateway/test               {"platform": "telegram"}：用现在存着的凭据试连一下，不收发消息
- POST /api/gateway/pairing/approve    {"platform", "code"}：输入对方在聊天里拿到的配对码
- POST /api/gateway/pairing/revoke     {"platform", "user_id"}：取消一个人
- 设置 gateway：{"enabled": bool, "progress": bool, "platforms": {平台: {"enabled", 各项凭据, "allowed_users": [...]}}}
  凭据（token、secret）读设置时打码；改设置时没带的键保持原样。保存之后网关重新连一遍。
聊天软件的凭据等于"谁能通过它指挥这台电脑上的助手"：只有带令牌的本机界面能改，公司共享目录不能下发。"""
from __future__ import annotations

from .server import route, HTTPError, SETTINGS_EXT, SETTINGS_AFTER, mask_key
from .gateway import platforms
from .gateway.pairing import PairingError


def _gw(h):
    gw = getattr(h.rt, "gateway", None)
    if gw is None:
        raise HTTPError(400, "多端接入没有启动")
    return gw


def _clean(h, v):
    if not isinstance(v, dict):
        raise HTTPError(400, "gateway 应该是对象")
    bad = [k for k in v if k not in ("enabled", "progress", "platforms")]
    if bad:
        raise HTTPError(400, "多端设置里不认识：%s" % "、".join(bad))
    out = {}
    for k in ("enabled", "progress"):
        if k in v:
            if not isinstance(v[k], bool):
                raise HTTPError(400, "gateway.%s 应该是 true 或 false" % k)
            out[k] = v[k]
    if "platforms" in v:
        if not isinstance(v["platforms"], dict):
            raise HTTPError(400, "gateway.platforms 应该是对象")
        out["platforms"] = {}
        for name, conf in v["platforms"].items():
            cls = platforms.ADAPTERS.get(name)
            if cls is None:
                raise HTTPError(400, "不认识的平台：%s。现在有：%s" % (name, "、".join(platforms.ADAPTERS)))
            if not isinstance(conf, dict):
                raise HTTPError(400, "%s 的设置应该是对象" % cls.LABEL)
            keys = {f["key"]: f for f in cls.FIELDS}
            one = {}
            for k, val in conf.items():
                if k == "enabled":
                    if not isinstance(val, bool):
                        raise HTTPError(400, "%s 的 enabled 应该是 true 或 false" % cls.LABEL)
                    one[k] = val
                elif k == "allowed_users":
                    if not (isinstance(val, list) and all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in val) and len(val) <= 200):
                        raise HTTPError(400, "%s 的白名单应该是一组编号（最多 200 个）" % cls.LABEL)
                    one[k] = [str(x).strip() for x in val if str(x).strip()]
                elif k in keys:
                    if not isinstance(val, str) or len(val) > 500:
                        raise HTTPError(400, "%s 的「%s」应该是一段文字" % (cls.LABEL, keys[k]["label"]))
                    val = val.strip()
                    if keys[k].get("secret") and val.startswith(mask_key("x" * 9)[:3]) and val == mask_key(_cur(h, name).get(k) or ""):
                        continue                 # 界面把打了码的原样送回来：就是没改
                    one[k] = val
                else:
                    raise HTTPError(400, "%s 的设置里不认识：%s" % (cls.LABEL, k))
            out["platforms"][name] = one
    return out


def _cur(h, name):
    v = (h.rt.cfg.get("gateway") or {}).get("platforms") or {}
    return v.get(name) if isinstance(v.get(name), dict) else {}


def _after(h, b):
    if "gateway" in b and getattr(h.rt, "gateway", None) is not None:
        h.rt.gateway.reload()


SETTINGS_EXT["gateway"] = _clean
SETTINGS_AFTER.append(_after)


@route("GET", "/api/gateway")
def api_gateway(h, qs):
    gw = _gw(h)
    rows = gw.status()
    for r in rows:
        cls, conf = platforms.ADAPTERS[r["platform"]], gw.platform_conf(r["platform"])
        r["fields"] = [{"key": f["key"], "label": f["label"], "secret": bool(f.get("secret")), "required": bool(f.get("required")),
                        "hint": f.get("hint") or "",
                        "value": mask_key(conf.get(f["key"]) or "") if f.get("secret") else (conf.get(f["key"]) or "")} for f in cls.FIELDS]
    h.send_json(dict({"enabled": gw.enabled(), "progress": bool(gw.conf().get("progress", True)), "platforms": rows}, **gw.pairing.listing()))


@route("POST", "/api/gateway/test")
def api_gateway_test(h, qs):
    gw = _gw(h)
    name = h.body().get("platform")
    cls = platforms.ADAPTERS.get(name)
    if cls is None:
        raise HTTPError(400, "不认识的平台")
    ad = cls(gw, gw.platform_conf(name))
    if not ad.configured():
        return h.send_json({"ok": False, "detail": "还没填好：" + "、".join(f["label"] for f in cls.FIELDS if f.get("required") and not ad.conf.get(f["key"]))})
    try:
        h.send_json({"ok": True, "detail": ad.probe()})
    except platforms.AdapterError as e:
        h.send_json({"ok": False, "detail": str(e)})
    except Exception as e:
        h.send_json({"ok": False, "detail": "连不上：%s" % str(e)[:200]})


@route("POST", "/api/gateway/pairing/approve")
def api_gateway_approve(h, qs):
    gw = _gw(h)
    b = h.body()
    if b.get("platform") not in platforms.ADAPTERS or not isinstance(b.get("code"), str) or not b["code"].strip():
        raise HTTPError(400, "要给平台和配对码")
    try:
        who = gw.approve(b["platform"], b["code"])
    except PairingError as e:
        raise HTTPError(400, str(e))
    h.send_json({"ok": True, "user_id": who["user_id"], "user_name": who["user_name"]})


@route("POST", "/api/gateway/pairing/revoke")
def api_gateway_revoke(h, qs):
    gw = _gw(h)
    b = h.body()
    if b.get("platform") not in platforms.ADAPTERS or not isinstance(b.get("user_id"), str):
        raise HTTPError(400, "要给平台和那个人的编号")
    h.send_json({"ok": gw.pairing.revoke(b["platform"], b["user_id"])})
