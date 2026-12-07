"""联网搜索（版本 21）：开箱能用，不用自己搭服务。

以前只有一种：公司自己搭一个兼容 SearXNG 的搜索服务，把地址填进设置。没搭就搜不了。
别家的做法是多家可选，其中至少一家不用钥匙：OpenClaw 列了 Brave、DuckDuckGo、Exa、Firecrawl、Perplexity、SearXNG、Tavily 等；
Hermes 是多家搜索加自建 SearXNG，没配钥匙时退到 DuckDuckGo；DeerFlow、QwenPaw 用 Tavily / DuckDuckGo。

这里四种：
- duckduckgo：不用钥匙（默认）。读的是它给无脚本浏览器用的结果页 html.duckduckgo.com，自己从网页里取结果。
- searxng：公司自己搭的（设置里填了地址就用它）。
- tavily、brave：要钥匙（web.api_key），结果质量更稳。

只发搜索词出去，只连这一家搜索服务的网站。结果里的标题和摘要是别人写的，当数据用。只用标准库。"""
from __future__ import annotations
import html, json, re, urllib.parse

from . import skillhub

PROVIDERS = ("auto", "duckduckgo", "searxng", "tavily", "brave")
DDG_URL = "https://html.duckduckgo.com/html/"            # 测试里换成本机地址
TAVILY_URL = "https://api.tavily.com/search"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
MAX_RESULTS = 8
UA = {"User-Agent": "CompanyAgent/1.0 (web_search)", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
BLOCKED_TEXT = ("搜索服务这会儿不让查（多半是把这台电脑当成了机器人，或者查得太勤）。过几分钟再试；"
                "知道是哪个网站的就直接用 web_fetch 读那个网址；实在急再用 browser_open 打开搜索引擎（会在对话右边打开网页）。")


class SearchError(Exception):
    """预期内的失败：原话给模型。"""


def _host(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _text(fragment, n):
    t = re.sub(r"(?s)<[^>]+>", "", fragment or "")
    return skillhub._clean(html.unescape(t), n)


def _plain_get(url):
    """公司自己搭的搜索服务：多半在内网、走明文 http，所以不走"只认 https"的那套。地址是用户或公司自己填的。"""
    import urllib.error, urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
            return r.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        raise SearchError("搜索服务回了一个错误（http %d）" % e.code)
    except Exception as e:
        raise SearchError("搜索服务连不上（%s）" % str(getattr(e, "reason", e))[:120])


def _get(url, headers=None, data=None):
    hosts = {_host(url)}
    try:
        if data is None:
            return skillhub.download(url, hosts, limit=2 * 1024 * 1024, timeout=20, headers=dict(UA, **(headers or {})))
        return _post(url, hosts, headers or {}, data)
    except skillhub.HttpError as e:
        if e.code in (202, 403, 418, 429):
            raise SearchError(BLOCKED_TEXT)
        raise SearchError("搜索服务回了一个错误（http %d）" % e.code)
    except skillhub.HubError as e:
        raise SearchError("搜索没成功：%s" % e)


def _post(url, hosts, headers, data):
    """带 JSON 的 POST（Tavily）。证书、网站名单的规矩和 skillhub.download 一样。"""
    import ssl, urllib.error, urllib.request
    if not skillhub._host_ok(url, hosts):
        raise skillhub.HubError("这个网站不在名单里")
    req = urllib.request.Request(url, data=json.dumps(data).encode("utf-8"), method="POST",
                                 headers=dict(UA, **dict({"Content-Type": "application/json"}, **headers)))
    for ctx in skillhub._ssl_contexts():
        opener = urllib.request.build_opener(skillhub._Redirects(hosts), urllib.request.HTTPSHandler(context=ctx))
        try:
            with opener.open(req, timeout=20) as r:
                return r.read(2 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            raise skillhub.HttpError(e.code, dict(e.headers or {}))
        except Exception as e:
            if skillhub._cert_failed(e):
                continue
            raise skillhub.HubError("连不上（%s）" % str(getattr(e, "reason", e))[:120])
    raise skillhub.HubError(skillhub.CERT_TEXT)


def _row(title, url, snippet):
    url = str(url or "").strip()
    if not re.match(r"^https?://", url):
        return None
    return {"title": skillhub._clean(title, 120) or url, "url": url[:500], "snippet": skillhub._clean(snippet, 300)}


# ---- DuckDuckGo：从结果页里取 ----
_DDG_LINK = re.compile(r'(?is)<a\b[^>]*\bclass="[^"]*\bresult__a\b[^"]*"[^>]*>(.*?)</a>')
_DDG_HREF = re.compile(r'(?is)\bhref="([^"]+)"')
_DDG_SNIP = re.compile(r'(?is)<a\b[^>]*\bclass="[^"]*\bresult__snippet\b[^"]*"[^>]*>(.*?)</a>')


def _ddg_target(href):
    """结果里的链接是 //duckduckgo.com/l/?uddg=<真正的网址>&rut=…：取出真正的网址。广告的不要。"""
    href = html.unescape(href or "")
    if href.startswith("//"):
        href = "https:" + href
    u = urllib.parse.urlsplit(href)
    if u.hostname and u.hostname.endswith("duckduckgo.com"):
        if u.path.startswith("/y.js"):
            return ""
        real = urllib.parse.parse_qs(u.query).get("uddg", [""])[0]
        return real
    return href


def parse_ddg(page):
    """结果页 → [{title, url, snippet}]。一条结果 = 一个 result__a 链接，加它后面最近的一个 result__snippet。"""
    out, seen = [], set()
    for m in _DDG_LINK.finditer(page):
        tag = page[m.start():m.start(1)]
        h = _DDG_HREF.search(tag)
        url = _ddg_target(h.group(1) if h else "")
        nxt = _DDG_LINK.search(page, m.end())
        sn = _DDG_SNIP.search(page, m.end(), nxt.start() if nxt else len(page))
        row = _row(_text(m.group(1), 200), url, _text(sn.group(1), 400) if sn else "")
        if row and row["url"] not in seen:
            seen.add(row["url"])
            out.append(row)
    return out


def _ddg(query):
    page = _get(DDG_URL + "?" + urllib.parse.urlencode({"q": query})).decode("utf-8", "replace")
    rows = parse_ddg(page)
    if not rows and re.search(r"anomaly|unusual traffic|challenge-form|bots use DuckDuckGo", page, re.I):
        raise SearchError(BLOCKED_TEXT)
    return rows


def _searxng(query, base):
    url = base + ("&" if "?" in base else "?") + urllib.parse.urlencode({"q": query, "format": "json"})
    try:
        j = json.loads(_plain_get(url).decode("utf-8", "replace"))
    except ValueError:
        raise SearchError("搜索服务回的不是能看懂的数据（要兼容 SearXNG 的 JSON 接口）")
    return [r for r in (_row(x.get("title"), x.get("url"), x.get("content")) for x in (j.get("results") or []) if isinstance(x, dict)) if r]


def _tavily(query, key):
    try:
        j = json.loads(_get(TAVILY_URL, headers={"Authorization": "Bearer " + key},
                            data={"query": query, "max_results": MAX_RESULTS}).decode("utf-8", "replace"))
    except ValueError:
        raise SearchError("Tavily 回的不是能看懂的数据")
    return [r for r in (_row(x.get("title"), x.get("url"), x.get("content")) for x in (j.get("results") or []) if isinstance(x, dict)) if r]


def _brave(query, key):
    url = BRAVE_URL + "?" + urllib.parse.urlencode({"q": query, "count": str(MAX_RESULTS)})
    try:
        j = json.loads(_get(url, headers={"X-Subscription-Token": key, "Accept": "application/json"}).decode("utf-8", "replace"))
    except ValueError:
        raise SearchError("Brave 回的不是能看懂的数据")
    rows = ((j.get("web") or {}).get("results") or []) if isinstance(j, dict) else []
    return [r for r in (_row(x.get("title"), x.get("url"), x.get("description")) for x in rows if isinstance(x, dict)) if r]


def provider_of(cfg):
    """这次用哪一家：设置里点了名的用点名的；auto 时填了 SearXNG 地址用它，否则 DuckDuckGo。"""
    p = str(cfg.get("web", "provider", default="auto") or "auto").strip().lower()
    if p not in PROVIDERS or p == "auto":
        return "searxng" if str(cfg.get("web", "search_url", default="") or "").strip() else "duckduckgo"
    return p


def search(cfg, query):
    """按设置里选的那一家搜。返回 {"provider", "results": [...]}。失败抛 SearchError。"""
    q = re.sub(r"\s+", " ", str(query or "")).strip()[:300]
    if not q:
        raise SearchError("搜索词是空的")
    p = provider_of(cfg)
    key = str(cfg.get("web", "api_key", default="") or "").strip()
    if p == "searxng":
        base = str(cfg.get("web", "search_url", default="") or "").strip()
        if not base:
            raise SearchError("选了自建的搜索服务，但没有填它的地址（设置 → 联网 → 搜索服务地址）")
        rows = _searxng(q, base)
    elif p in ("tavily", "brave"):
        if not key:
            raise SearchError("选了 %s，但没有填钥匙（设置 → 联网）。不想用钥匙就把搜索服务改回“自动”。" % p)
        rows = _tavily(q, key) if p == "tavily" else _brave(q, key)
    else:
        rows = _ddg(q)
    return {"provider": p, "results": rows[:MAX_RESULTS]}
