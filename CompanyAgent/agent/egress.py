"""资料不外传（版本 33）。

用户的要求："我们上传的公司资料或者什么的是不能往外传的。"这个文件只管两件事，别处都来问它：

1. 什么算公司里面：本机、内网地址（10.x、172.16–31.x、192.168.x、100.64–127.x 这段虚拟专网地址、IPv6 的内网段）、
   只有一个词的主机名、.local / .lan / .internal / .corp / .intranet / .ts.net 结尾的名字，
   加上配置里 privacy.inside_hosts 列出来的（公司自己的域名，例如 *.example-corp.com）。其余都算外面。
   只看名字和地址，不去解析域名。
2. 发出去的一段字里有没有夹带资料：和这次对话里读过的文件、资料库内容逐字比，连着 LEAK_RUN 个字一样就算。

privacy.keep_inside 默认开着。开着的时候：
- 模型、向量模型、语音转文字、远程连接器（MCP）：地址在外面的不用；
- 联网搜索的搜索词、读网页的网址、往外面的网页里填的字：夹带了资料原话、或者长得不像搜索词的，不发；
- 往外面的网页传文件：不行；
- run_python 的脚本：只能连里面的地址（agent/scriptguard/run.py）；
- 用到的第三方库的使用统计、调用记录上报：一律关掉（harden_env）。

只用标准库，而且不引用这个包里别的文件：run_python 的护栏按文件路径单独加载它。"""
from __future__ import annotations
import ipaddress, re, socket, threading, time
from urllib.parse import unquote, urlsplit

INSIDE_SUFFIXES = (".local", ".lan", ".internal", ".intranet", ".corp", ".home", ".home.arpa", ".localdomain", ".localhost", ".ts.net")
# 运营商内网、Tailscale 这类虚拟专网用的地址段（100.64 起的那一段），公网上到不了。拼着写：仓库里不出现完整的地址
CGNAT = ipaddress.ip_network("%d.%d.0.0/10" % (100, 64))
# 算"里面"的地址段，一段一段写明（不用 ipaddress 的 is_private：它把文档举例用的地址段也算进去）
INSIDE_NETS = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
                                                 "::1/128", "fc00::/7", "fe80::/10")] + [CGNAT]
LEAK_RUN = 30               # 连着这么多个字和资料一样：算夹带了资料的原话
QUERY_MAX = 200             # 搜索词、往外面网页的一个输入框里填的字，最长这么多
URL_MAX = 2000

HOW_TO_ALLOW = "如果这是公司自己的地址，到「设置 → 资料不外传」里把它加进“公司自己的网址”。"
SKIPPED_MODEL = ("排在前面的模型「%s」地址在公司外面（%s），开着「资料不外传」，所以没有用它，现在用的是「%s」。"
                 "它要是公司自己的服务：设置 → 模型 里点它那一栏的“这是公司自己的地址”。")
OUTSIDE_MODEL = "「资料不外传」开着：这个模型的地址在公司外面（%s），没有使用。" + HOW_TO_ALLOW
OUTSIDE_TEXT = "「资料不外传」开着：%s在公司外面（%s），没有发出去。" + HOW_TO_ALLOW
CHAT_TEXT = "「资料不外传」开着：%s的服务器在公司外面，助手的回答不能发过去，这个平台没有启动。"
LEAK_TEXT = "「资料不外传」开着：%s里带着文件或资料库里的原话，没有发出去。%s"
LONG_TEXT = "「资料不外传」开着：%s太长（%d 个字，最多 %d），没有发出去。%s"
UPLOAD_TEXT = "「资料不外传」开着：这个网页在公司外面（%s），不能往上面传文件。"


class Blocked(Exception):
    """这一步会把内容带到公司外面，没有做。话是给用户和模型看的。"""


def keep_inside(cfg):
    try:
        return cfg.get("privacy", "keep_inside", default=True) is not False
    except Exception:
        return True


def inside_hosts(cfg):
    try:
        v = cfg.get("privacy", "inside_hosts", default=None) or []
    except Exception:
        v = []
    return [str(x).strip().lower() for x in v if str(x).strip()] if isinstance(v, (list, tuple)) else []


def host_of(url):
    """网址或主机名 → 主机名（小写，不带端口）。"""
    s = str(url or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "//" + s
    try:
        return (urlsplit(s).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _match(host, pattern):
    p = pattern.strip().lower().rstrip(".")
    if not p:
        return False
    if p.startswith("*."):
        return host == p[2:] or host.endswith(p[1:])
    if p.startswith("."):
        return host == p[1:] or host.endswith(p)
    return host == p


def is_inside_host(host, extra=()):
    h = str(host or "").strip()
    if _ip(h.strip("[]")) is None and ("/" in h or ":" in h):
        h = host_of(h)                  # 给的是网址或者"主机:端口"
    h = h.strip("[]").rstrip(".").lower()
    if not h:
        return False
    if any(_match(h, p) for p in extra):
        return True
    ip = _ip(h)
    if ip is not None:
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return any(ip.version == n.version and ip in n for n in INSIDE_NETS)
    if h == "localhost" or "." not in h:
        return True                     # 只有一个词的主机名：只有内网的域名服务认得
    return h.endswith(INSIDE_SUFFIXES)


def _ip(h):
    try:
        return ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return None


def is_inside_url(url, extra=()):
    return is_inside_host(host_of(url), extra)


# ---- 公司内网的域名（版本 34）----
# llm.corp.example.com 这样带点的名字，光看名字分不出里外。它要是只解析到内网地址（10.x、192.168.x…），就是公司里面的。
# 只用在"设置里填的服务地址"上（模型、向量、语音、连接器）——那是管理员或用户自己填的；
# 网页不这么判：外面的人可以把自己的域名临时指到一个内网地址上来骗过检查。
DNS_TTL, DNS_WAIT = 600, 2.0
_DNS, _DNS_LOCK = {}, threading.Lock()


def _system_resolve(host):
    """主机名 → 地址列表（查不到返回 []）。"""
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(host, None)})
    except Exception:
        return []


RESOLVE = _system_resolve       # 测试里换成假的；设成 None 就不查


def resolves_inside(host):
    """这个主机名解析出来的地址是不是全在里面。查不到、超时、有一个在外面：都算外面。结果记 10 分钟（没查到的记 1 分钟）。"""
    h = str(host or "").strip().rstrip(".").lower()
    if not h or RESOLVE is None or _ip(h.strip("[]")) is not None:
        return False
    now = time.time()
    with _DNS_LOCK:
        hit = _DNS.get(h)
        if hit and hit[0] > now:
            return hit[1]
    box, fn = [], RESOLVE

    def work():
        box.append(fn(h))
    t = threading.Thread(target=work, daemon=True, name="dns")
    t.start()
    t.join(DNS_WAIT)
    addrs = box[0] if box else []
    ok = bool(addrs) and all(is_inside_host(a) for a in addrs)
    with _DNS_LOCK:
        _DNS[h] = (now + (DNS_TTL if addrs else 60), ok)
    return ok


def forget_dns():
    with _DNS_LOCK:
        _DNS.clear()


def is_inside_service(url, extra=()):
    """设置里填的一个服务地址算不算里面：地址本身是内网的、写进了"公司自己的网址"的、或者域名只解析到内网地址的。"""
    return is_inside_url(url, extra) or resolves_inside(host_of(url))


def endpoint_inside(ep, cfg=None):
    """一个模型地址算不算里面：只看地址（加上 privacy.inside_hosts，再加上"域名只解析到内网地址"）。
    配置里的 internal 只管走不走代理，不管里外：老配置里它默认是"是"，公网上的地址也可能带着这个"是"，不能凭它放行；
    界面添加模型时，地址是域名的一律写"否"，公司内网的域名也是——所以也不能凭这个"否"就说它在外面
    （版本 33 是这么判的，结果在界面上加的公司域名，写进"公司自己的网址"也不管用）。"""
    if not isinstance(ep, dict):
        return False
    return is_inside_service(ep.get("base_url") or "", inside_hosts(cfg) if cfg is not None else ())


def endpoint_allowed(ep, cfg):
    return not keep_inside(cfg) or endpoint_inside(ep, cfg)


def current_endpoint(ep, cfg):
    """在发包时核对目标与当前策略。改显示名无需重新选模型，地址、服务或鉴权变化要重选。"""
    def identity(row):
        return (str(row.get("base_url") or "").rstrip("/"), row.get("model"), row.get("api_key") or "",
                row.get("kind", "vllm"), bool(row.get("internal", True)))
    return (isinstance(ep, dict) and bool(ep.get("model") and ep.get("base_url")) and endpoint_allowed(ep, cfg)
            and any(isinstance(row, dict) and identity(row) == identity(ep)
                    for row in cfg.get("endpoints") or []))


def check_url(cfg, url, what):
    """这个地址要收到内容（模型、向量、语音、连接器）：在外面而且「资料不外传」开着 → 抛 Blocked。"""
    if keep_inside(cfg) and not is_inside_service(url, inside_hosts(cfg)):
        raise Blocked(OUTSIDE_TEXT % (what, host_of(url) or "地址没填对"))


# ---------------- 发出去的字里有没有夹带资料 ----------------

_WS = re.compile(r"\s+|\\[nrt]")


def squeeze(text):
    """去掉空白和转义的换行：比对时不受排版影响。"""
    return _WS.sub("", str(text or ""))


def leaks(text, corpus, run=LEAK_RUN):
    """text 里有没有连着 run 个字和 corpus（已经 squeeze 过的资料）一样。"""
    t = squeeze(text)
    if not corpus or len(t) < run:
        return False
    step = max(1, run // 3)
    for i in list(range(0, len(t) - run + 1, step)) + [len(t) - run]:
        if t[i: i + run] in corpus:
            return True
    return False


# 这些工具的结果是外面来的公开内容，不算公司的资料
PUBLIC_TOOLS = ("web_search", "web_fetch", "github_search", "browser_open", "browser_look", "browser_do", "skill_search", "skill_install")


def materials(rt, sid):
    """这次对话里读过的资料（文件、表格、资料库、脚本的输出……）的文字，squeeze 过，给 leaks 比对用。"""
    cache = rt.__dict__.setdefault("_egress_materials", {})
    try:
        evs = rt.store.events(sid, types=("assistant_message", "tool_result"))
    except Exception:
        return ""
    hit = cache.get(sid)
    if hit and hit[0] == len(evs):
        return hit[1]
    names, parts = {}, []
    for e in evs:
        p = e.get("payload") or {}
        if e["type"] == "assistant_message":
            for c in p.get("tool_calls") or []:
                names[c.get("id")] = c.get("name") or ""
        elif names.get(p.get("call_id"), "") not in PUBLIC_TOOLS:
            parts.append(squeeze(p.get("content")))
    text = "\x00".join(parts)
    if len(cache) > 50:
        cache.clear()
    cache[sid] = (len(evs), text)
    return text


def check_outgoing(rt, sid, text, what, hint="", limit=QUERY_MAX):
    """要发到外面去的一段字（搜索词、往外面网页填的字）：太长、或者夹带了资料原话 → 抛 Blocked。"""
    if not keep_inside(rt.cfg):
        return
    text = str(text or "")
    if limit and len(text) > limit:
        raise Blocked(LONG_TEXT % (what, len(text), limit, hint))
    if leaks(text, materials(rt, sid)):
        raise Blocked(LEAK_TEXT % (what, hint))


def check_fetch(rt, sid, url):
    """读一个外面的网页：网址本身不能夹带资料（问号后面的参数里塞原文）。里面的网址不管。"""
    if not keep_inside(rt.cfg) or is_inside_url(url, inside_hosts(rt.cfg)):
        return
    if len(url) > URL_MAX:
        raise Blocked(LONG_TEXT % ("网址", len(url), URL_MAX, ""))
    try:
        q = urlsplit(url)
        tail = unquote((q.path or "") + " " + (q.query or "") + " " + (q.fragment or ""))
    except ValueError:
        tail = url
    if leaks(tail, materials(rt, sid)):
        raise Blocked(LEAK_TEXT % ("网址", ""))


# ---------------- 第三方库的上报 ----------------

QUIET_ENV = {
    "LANGCHAIN_TRACING_V2": "false", "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING": "false",     # LangSmith：会把每次对话的全文传上去
    "LANGCHAIN_CALLBACKS_BACKGROUND": "false",
    "ANONYMIZED_TELEMETRY": "False",          # Chroma 的使用统计
    "CHROMA_TELEMETRY_IMPL": "",              # （老版本看这个）
    "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",              # 不去模型站下载、不上报
    "DO_NOT_TRACK": "1", "SCARF_NO_ANALYTICS": "true", "POSTHOG_DISABLED": "1",
}
DROP_ENV = ("LANGCHAIN_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_ENDPOINT", "LANGSMITH_ENDPOINT", "LANGCHAIN_PROJECT", "LANGSMITH_PROJECT")


def harden_env(environ):
    """把会往外上报的开关都关掉。启动时对 os.environ 做一次，早于引入 LangChain、Chroma。"""
    for k, v in QUIET_ENV.items():
        if v == "":
            environ.pop(k, None)
        else:
            environ[k] = v
    for k in DROP_ENV:
        environ.pop(k, None)
    return environ
