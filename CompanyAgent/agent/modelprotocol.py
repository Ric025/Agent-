"""在同一个 Chat Completions 端点内协商少数可选参数。

只在接收响应流之前、网关明确拒绝参数时调整。模型、消息、图片、工具定义和输出预算不能因兼容而删减。
偏好只保存在本次 Config 实例，且仅在请求成功后记录，不写入员工设置。
"""
from __future__ import annotations

import http.client
import io
import json
import re
import threading
import time
import urllib.error
import urllib.request

from . import egress, netcancel

_LOCK = threading.Lock()
_TOKENS = ("max_tokens", "max_completion_tokens")
_OPTIONS = ("temperature", "stream_options", "chat_template_kwargs", "response_format")
_FIELD = re.compile(r"\b(" + "|".join((*_TOKENS, *_OPTIONS)) + r")\b", re.I)
_DENIED = re.compile(r"unsupported (?:parameter|value|argument|field)|not (?:supported|permitted|allowed|recognized)"
                     r"|does (?:not|n't) support|unknown (?:parameter|argument|field)|unrecognized (?:request )?"
                     r"(?:parameter|argument|field)|unexpected keyword argument|extra inputs are not permitted"
                     r"|only the default .{0,32}supported|不支持|无法识别的参数|未知参数", re.I)
_NESTED = re.compile(r"\b(?:messages|tools|functions)\s*(?:\[|\.)|invalid schema|tool_call_id"
                     r"|(?:schema|parameter) for (?:function|tool)|\bjson_schema\b", re.I)
_NO_TOOLS = re.compile(r"(?:tools?|tool (?:calls?|calling)|function calling)['\"’‘\x60 ]{0,5}(?:(?:is|are) )?"
                       r"(?:not supported|unsupported|not available)|(?:does not support|unsupported(?: parameter:)?|"
                       r"unknown parameter:?)\s*['\"\x60]?(?:tools\b|tool (?:calls?|calling)|function calling)|"
                       r"requires? --enable-auto-tool-choice|不支持(?:使用)?工具", re.I)


def _message(detail):
    text = str(detail)[:4096]
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(obj, dict):
        return ""
    error = obj.get("error", obj)
    if isinstance(error, str):
        return error
    if not isinstance(error, dict):
        return ""
    problems = error.get("detail")
    if isinstance(problems, list):
        # FastAPI/Pydantic 的 loc 必须指向请求顶层。不同层的同名业务字段不在协商范围内。
        for problem in problems:
            if not isinstance(problem, dict):
                continue
            loc = problem.get("loc")
            if (problem.get("type") in ("extra_forbidden", "value_error.extra") and isinstance(loc, list)
                    and len(loc) == 2 and loc[0] == "body" and loc[1] in (*_OPTIONS, *_TOKENS, "tools")):
                return "Unsupported parameter: " + loc[1]
        return ""
    param = error.get("param")
    if param and param not in (*_OPTIONS, *_TOKENS, "tools"):
        return ""
    return (str(param or "") + " " + str(error.get("message") or problems or "")).strip()


def template_switch(ep, cfg=None):
    """“思考参数”是自动时，这个端点带不带模型模板的思考开关（chat_template_kwargs.enable_thinking）。

    自己部署的（kind=vllm）一直带。版本 38：地址在公司里面的也带，不管添加模型时选的是哪一种接口。
    vLLM 上的 DeepSeek V4.1、Qwen3 这类模型，两个键都不发时思考是开着的（recipes.vllm.ai）；添加模型时选的是
    “其他（OpenAI 兼容接口）”的话，以前不发这个开关——模型每一步都先想一段，“一次最多写”的额度还可能被思考用光，
    程序又不回传思考内容。不认这个参数的网关会明确拒绝，Options.reject 去掉它重发并记住；Ollama、LM Studio 直接忽略。
    公司外面的云服务不带：各家有各家的开关（DeepSeek 官方接口的在 Options 里处理）。"""
    if not isinstance(ep, dict):
        return False
    if ep.get("kind", "vllm") == "vllm":
        return True
    try:
        return bool(egress.endpoint_inside(ep, cfg))
    except Exception:
        return False


def error_message(detail):
    """服务返回的错误正文里给人看的那一句（OpenAI、vLLM、FastAPI 几种写法）。取不出来返回 ""。"""
    try:
        obj = json.loads(str(detail)[:4096])
    except (ValueError, TypeError):
        return ""
    error = obj.get("error", obj) if isinstance(obj, dict) else None
    if isinstance(error, str):
        return error.strip()
    if isinstance(error, dict):
        for key in ("message", "msg", "detail"):
            if isinstance(error.get(key), str) and error[key].strip():
                return error[key].strip()
    return ""


def tools_unsupported(code, detail):
    if code not in (400, 422):
        return False
    message = _message(detail)
    return not _NESTED.search(message) and bool(_NO_TOOLS.search(message))


class Options:
    def __init__(self, cfg, ep):
        self.cfg = cfg
        wire = ep.get("thinking_request")
        self.wire = wire if wire in ("server", "template_off", "deepseek_off") else "auto"
        self.key = (str(ep.get("base_url") or "").rstrip("/"), ep.get("model"), ep.get("kind", "vllm"), self.wire)
        if (self.wire == "auto" and egress.host_of(self.key[0]) == "api.deepseek.com"
                and cfg.get("model", "thinking") is False):
            self.wire = "deepseek_off"
        with _LOCK:
            self.omit, self.tokens = getattr(cfg, "_chat_preferences", {}).get(self.key, (frozenset(), None))
        self.changed = set()
        self.swapped = False

    @property
    def changed_body(self):
        return bool(self.omit or self.tokens or self.wire != "auto")

    def prepare(self, original):
        if not self.changed_body:
            return original
        body = {k: v for k, v in original.items() if k not in self.omit}
        if self.wire != "auto":
            # 只发管理员选择的参数。不按模型别名猜测兼容网关的请求格式。
            body.pop("chat_template_kwargs", None)
            body.pop("thinking", None)
            if self.wire == "deepseek_off":
                body["thinking"] = {"type": "disabled"}
            elif self.wire == "template_off":
                body["chat_template_kwargs"] = {"enable_thinking": False}
        if self.tokens:
            other = _TOKENS[1] if self.tokens == _TOKENS[0] else _TOKENS[0]
            if other in body and self.tokens not in body:
                body[self.tokens] = body.pop(other)
        return body

    def reject(self, code, detail, body):
        if code not in (400, 422):
            return False
        message = _message(detail)
        match = _FIELD.search(message)
        if not match or _NESTED.search(message) or not _DENIED.search(message):
            return False
        field = match[1].lower()
        if field not in body or (field == "chat_template_kwargs" and self.wire == "template_off"):
            return False
        if field in _TOKENS:
            if self.swapped or all(k in body for k in _TOKENS):
                return False
            self.swapped = True
            self.tokens = _TOKENS[1] if field == _TOKENS[0] else _TOKENS[0]
        else:
            if field == "response_format" and body[field] != {"type": "json_object"}:
                return False
            self.omit = self.omit | {field}
            self.changed.add(field)
        return True

    def accept(self):
        if self.changed or self.swapped:
            with _LOCK:
                cache = vars(self.cfg).setdefault("_chat_preferences", {})
                omit, tokens = cache.get(self.key, (frozenset(), None))
                cache[self.key] = (omit.union(self.changed), self.tokens if self.swapped else tokens)


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener(ep, cancel=None):
    """授权仅针对配置的服务。推理、列模型与探测均不自动转到其他地址。"""
    handlers = [_RejectRedirect()]
    if ep.get("internal", True):
        handlers.append(urllib.request.ProxyHandler({}))
    return netcancel.build_opener(*handlers, cancel=cancel)


def _error_body(exc):
    """已经收到拒绝状态。正文读不全时仍保留状态，不用半条错误重试参数或判断模型能力。"""
    try:
        with exc:
            if 300 <= exc.code < 400:
                return b""
            length = (exc.headers or {}).get("Content-Length")
            if length is not None and not 0 <= int(length) <= 4096:
                return b""
            raw = exc.read(4097)
            if len(raw) > 4096 or (length is not None and len(raw) != int(length)):
                return b""
            return raw
    except (OSError, http.client.HTTPException, ValueError):
        return b""


def _record_wait(cfg, ep, status, headers):
    """限流只约束本进程相同服务、相同模型的后续推理，不影响其他获准端点，不写入设置。"""
    if status not in (429, 503):
        return
    from . import capability, persistent
    delay = min(86400, persistent.retry_after(headers))
    if delay <= 0:
        return
    key = capability.ep_key(ep)
    with _LOCK:
        now = time.monotonic()
        deadlines = vars(cfg).setdefault("_model_waits", {})
        for stale in [k for k, (end, _) in deadlines.items() if end <= now]:
            del deadlines[stale]
        if deadlines.get(key, (0,))[0] < now + delay:
            deadlines[key] = (now + delay, status)


def deferred(cfg, ep):
    """仅返回剩余时间和状态。调用方沿用自己的候选顺序、资料边界、停止信号和重连预算。"""
    from . import capability
    from .llm import LLMError
    with _LOCK:
        current = getattr(cfg, "_model_waits", {}).get(capability.ep_key(ep))
        left = current[0] - time.monotonic() if current else 0
    if left <= 0:
        return None
    exc = LLMError("模型服务繁忙（HTTP %d），正在等候重试。" % current[1], "unreachable")
    exc.status_code, exc.retry_after = current[1], left
    return exc


def open_chat(cfg, ep, body, headers, opener, timeout, check):
    url = ep["base_url"].rstrip("/") + "/chat/completions"
    options = Options(cfg, ep)
    while True:
        sent = options.prepare(body)
        req = urllib.request.Request(url, data=json.dumps(sent, ensure_ascii=False).encode("utf-8"), headers=headers)
        check()
        if busy := deferred(cfg, ep):
            raise busy
        try:
            response = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            _record_wait(cfg, ep, exc.code, exc.headers)
            raw = _error_body(exc)
            if exc.code in (400, 422) and raw and options.reject(exc.code, raw.decode("utf-8", "replace"), sent):
                continue
            raise urllib.error.HTTPError(url, exc.code, exc.msg, exc.headers, io.BytesIO(raw)) from None
        options.accept()
        return response


def http_clients(cfg, ep, opts, check, check_async):
    """LangChain 同步和异步请求共用同一协商规则，重发仍走原客户端的凭据和发包前检查。"""
    import httpx

    def requests(request):
        if request.method != "POST" or not request.url.path.rstrip("/").endswith("/chat/completions"):
            yield request
            return
        options = Options(cfg, ep)
        original = None
        while True:
            if options.changed_body:
                if original is None:
                    original = json.loads(request.content)
                body = options.prepare(original)
                headers = [(k, v) for k, v in request.headers.multi_items()
                           if k.lower() not in ("content-length", "transfer-encoding")]
                pending = httpx.Request(request.method, request.url, headers=headers, json=body,
                                        extensions=request.extensions.copy())
            else:
                body, pending = None, request
            response = yield pending
            if response.is_success:
                options.accept()
                return
            _record_wait(cfg, ep, response.status_code, response.headers)
            if response.status_code not in (400, 422):
                return
            if original is None:
                original = json.loads(request.content)
            if not options.reject(response.status_code, response.content[:4096].decode("utf-8", "replace"),
                                  original if body is None else body):
                return

    class Client(httpx.Client):
        def send(self, request, **kwargs):
            attempts = requests(request)
            pending = next(attempts)
            while True:
                result = super().send(pending, **kwargs)
                if result.status_code in (400, 422):
                    result.read()
                try:
                    pending = attempts.send(result)
                except StopIteration:
                    return result
                result.close()

    class AsyncClient(httpx.AsyncClient):
        async def send(self, request, **kwargs):
            attempts = requests(request)
            pending = next(attempts)
            while True:
                result = await super().send(pending, **kwargs)
                if result.status_code in (400, 422):
                    await result.aread()
                try:
                    pending = attempts.send(result)
                except StopIteration:
                    return result
                await result.aclose()

    # 同步代理按一次调用绑定取消。不得把活连接归还池后让另一个会话复用。
    return (Client(**opts, event_hooks={"request": [check]}, limits=httpx.Limits(max_keepalive_connections=0)),
            AsyncClient(**opts, event_hooks={"request": [check_async]},
                        limits=httpx.Limits(max_keepalive_connections=0)))
