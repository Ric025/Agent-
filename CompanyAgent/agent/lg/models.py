"""模型接入：真实模型用 langchain-openai 的 ChatOpenAI；测试和演示模式用假模型。
另外负责两件小事：把模型的流式片段转成界面的 assistant_delta；在 LangChain 消息和 OpenAI 格式之间互转。"""
from __future__ import annotations
import contextvars, json, os, threading, weakref
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, SystemMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult as LCChatResult
from .. import toolstream


# ---------------- 流式片段 ----------------

def _summary_meta(message, info=None):
    meta = getattr(message, "response_metadata", None) or {}
    reason = meta.get("finish_reason") or meta.get("stop_reason") or (info or {}).get("finish_reason")
    calls = getattr(message, "tool_calls", None) or getattr(message, "invalid_tool_calls", None)
    extra = getattr(message, "additional_kwargs", None) or {}
    return reason, calls or extra.get("tool_calls") or extra.get("function_call")


def summary_reply(ai):
    """交接前保留模型的原始结束原因。不能先转成字符串，否则无法区分正常结束与截断。"""
    from ..llm import ChatResult
    finish, calls = _summary_meta(ai)
    usage = getattr(ai, "usage_metadata", None) or {}
    return ChatResult(content=text_of(getattr(ai, "content", "")), tool_calls=calls, finish=finish,
                      usage={"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens")})


class ToolStreamGuard(BaseCallbackHandler):
    """LangChain 允许按部分 JSON 生成预览。执行前还要比对每个调用收到的完整原文。"""
    run_inline = True
    raise_error = True

    def __init__(self):
        self.runs = {}
        self.lock = threading.Lock()

    def on_llm_new_token(self, token, *, run_id, chunk=None, **kwargs):
        chunks = getattr(getattr(chunk, "message", None), "tool_call_chunks", None)
        if not chunks:
            return
        with self.lock:
            if run_id not in self.runs:
                self.runs[run_id] = toolstream.ToolDeltas()
            parts = self.runs[run_id]
            if parts is None:
                return
            try:
                for i, part in enumerate(chunks):
                    index = part.get("index")
                    parts.add(index if index is not None else i, part.get("id"), part.get("name"), part.get("args"))
            except toolstream.Invalid:
                self.runs[run_id] = None

    def on_llm_end(self, response, *, run_id, **kwargs):
        with self.lock:
            received = run_id in self.runs
            parts = self.runs.pop(run_id, None)
        for turn in response.generations:
            for gen in turn:
                msg = gen.message
                if not (getattr(msg, "tool_calls", None) or getattr(msg, "invalid_tool_calls", None) or received):
                    continue
                try:
                    valid = parts is not None and parts.matches(msg)
                except (ValueError, TypeError, AttributeError, RecursionError):
                    valid = False
                if not valid:
                    # 回调不抛网络异常，避免 SDK 把格式问题当作网关掉线。
                    msg.response_metadata["invalid_tool_stream"] = True

    def on_llm_error(self, error, *, run_id, **kwargs):
        with self.lock:
            self.runs.pop(run_id, None)


class DeltaHandler(BaseCallbackHandler):
    """收到模型的流式片段就推给界面。

    只转发"当前这次模型调用"所在线程产生的片段：被用户打断而丢下的旧调用还在后台跑，
    它的片段不能混进新回复里。见 kernel.TaskKernel.call_model。"""

    def __init__(self, kernel):
        super().__init__()
        self.kernel = kernel

    def on_llm_new_token(self, token, **kwargs):     # 签名：token, *, chunk=None, run_id, parent_run_id=None, **kwargs
        k = self.kernel
        if (not token or not isinstance(token, str) or getattr(k, "reading_batch", False)
                or getattr(k, "hold_draft", False)):
            return
        if k.worker is None or threading.current_thread() is not k.worker:
            return
        k.rt.emit(k.sid, "assistant_delta", {"text": token, "base": getattr(k, "delta_base", None)}, store=False)


# ---------------- 消息格式 ----------------

def text_of(content):
    """消息内容可能是字符串，也可能是内容块列表。取出其中的文字。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict):
                if b.get("type") in ("text", None) and isinstance(b.get("text"), str):
                    out.append(b["text"])
            else:
                t = getattr(b, "text", None)
                if isinstance(t, str):
                    out.append(t)
        return "".join(out)
    return str(content)


def _norm_content(c):
    """全是文字的内容块列表合成一个字符串（假模型和估算都按字符串处理）。"""
    if isinstance(c, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in c):
        return "".join(b.get("text") or "" for b in c)
    return c


def to_openai(messages):
    """LangChain 消息 → OpenAI Chat Completions 格式的 dict 列表。"""
    from langchain_core.messages import convert_to_openai_messages
    out = []
    for m in convert_to_openai_messages(list(messages)):
        m = dict(m)
        if "content" in m:
            m["content"] = _norm_content(m["content"])
        if m.get("role") == "assistant" and m.get("tool_calls") and not m.get("content"):
            m["content"] = None
        out.append(m)
    return out


def from_openai(m):
    """OpenAI 格式的一条消息（来自 context.project）→ LangChain 消息。用于把旧内核留下的任务接过来。"""
    role = m.get("role")
    if role == "user":
        return HumanMessage(content=m.get("content") or "",
                            id=f"ledger-user-{m['ledger_seq']}" if m.get("ledger_seq") else None,
                            additional_kwargs={"lc_source": "summarization"} if m.get("summary") else {})
    if role == "assistant":
        calls = []
        for tc in m.get("tool_calls") or []:
            f = tc.get("function") or {}
            try:
                args = json.loads(f.get("arguments") or "{}")
            except Exception:
                args = {}
            calls.append({"name": f.get("name") or "", "args": args if isinstance(args, dict) else {},
                          "id": tc.get("id"), "type": "tool_call"})
        return AIMessage(content=m.get("content") or "", tool_calls=calls)
    if role == "tool":
        return ToolMessage(content=m.get("content") or "", tool_call_id=m.get("tool_call_id") or "",
                           name=m.get("name"), status="success" if m.get("ok", True) else "error")
    if role == "system":
        return SystemMessage(content=m.get("content") or "")
    raise ValueError("不认识的消息角色：%s" % role)


def human_from_event(p):
    """账本里的 user_message → HumanMessage。图片用 OpenAI 的 image_url 内容块；附了文件时文字后面加一行文件说明。"""
    from ..context import user_text
    text = user_text(p)
    imgs = p.get("images") or []
    if not imgs:
        return HumanMessage(content=text)
    parts = [{"type": "text", "text": text}]
    for url in imgs:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return HumanMessage(content=parts)


# ---------------- 假模型 ----------------

class ScriptedChatModel(GenericFakeChatModel):
    """LangChain 自带的 GenericFakeChatModel 不实现 bind_tools（官方测试文档原话），这里写一个最小的子类。

    它把请求转成 OpenAI 格式交给一个"后端"对象（agent/llm.py 里的 MockLLM，或任何有同样 chat() 方法的对象），
    再把后端的回复转成 AIMessage。这样旧内核的测试脚本、--mock 演示模式在新内核上原样可用，
    假模型收到的每次请求也照样记在 MockLLM.calls 里，可以检查消息顺序是否合法。"""

    backend: Any = None
    specs: Any = None          # 只属于本次绑定的工具（OpenAI 格式）

    def __init__(self, backend, **kwargs):
        kwargs.setdefault("disable_streaming", True)     # 不走父类的 _stream（它读 messages 迭代器）
        super().__init__(messages=iter(()), backend=backend, specs=None, **kwargs)

    @property
    def _llm_type(self):
        return "scripted-fake-chat-model"

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        from langchain_core.utils.function_calling import convert_to_openai_tool
        # 和 ChatOpenAI 一样返回新对象。无工具请求可能直接使用原对象，不能继承上次的工具。
        specs = [convert_to_openai_tool(t) for t in tools] if tools else None
        return self.model_copy(update={"specs": specs})

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        oa = to_openai(messages)

        def on_delta(t):
            if run_manager is not None and t:
                run_manager.on_llm_new_token(t)
        res = self.backend.chat(oa, tools=self.specs or None, on_delta=on_delta)
        return LCChatResult(generations=[ChatGeneration(message=result_to_ai(res))])


def result_to_ai(res):
    """agent.llm.ChatResult → AIMessage。解析失败的参数放进 invalid_tool_calls（和 ChatOpenAI 的行为一致）。"""
    calls, bad = [], []
    for c in res.tool_calls or []:
        if isinstance(c.get("arguments"), dict) and not c.get("error"):
            calls.append({"name": c.get("name") or "", "args": c["arguments"], "id": c.get("id"), "type": "tool_call"})
        else:
            bad.append({"name": c.get("name") or "", "args": c.get("raw") or "", "id": c.get("id"),
                        "error": c.get("error") or "参数不是合法的 JSON 对象", "type": "invalid_tool_call"})
    u = res.usage or {}
    pi, po = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
    return AIMessage(content=res.content or "", tool_calls=calls, invalid_tool_calls=bad,
                     usage_metadata={"input_tokens": pi, "output_tokens": po, "total_tokens": pi + po},
                     response_metadata={"model_name": res.endpoint or "", "finish_reason": getattr(res, "finish", None)})


# ---------------- 真实模型 ----------------

model_cancel = contextvars.ContextVar("model_cancel", default=None)


class JsonToolBackend:
    """兼容没有原生工具调用的端点。仅使用当前模型和本次绑定的工具，不在协议转换中重新选台。"""

    def __init__(self, cfg, ep, max_tokens):
        from ..llm import OpenAIClient
        self.client = OpenAIClient(cfg)
        self.ep = dict(ep)
        self.max_tokens = max_tokens

    def chat(self, messages, tools=None, on_delta=None):
        from ..llm import Cancelled, LLMError
        cancel = model_cancel.get()
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if not tools:
            raise LLMError("本次没有可用的工具定义，无法使用工具兼容模式。", "http")
        return self.client._call(self.ep, messages, tools, on_delta, cancel, self.max_tokens, None, use_json=True)


def chat_openai(cfg, ep, callbacks=None, streaming=True, window=None, full=None, for_summary=False, boost=1):
    """按一个端点的配置建 ChatOpenAI。参数名见 reference.langchain.com 的 ChatOpenAI 页面。
    window：这个端点实际的上下文窗口（版本 22）；给了就让最大输出不超过它的四分之一。
    boost：上一次回复写到一半被长度上限截断，这一次把输出上限放大几倍（版本 39），仍然不超过窗口的四分之一。"""
    from langchain_openai import ChatOpenAI
    from .. import context, egress, modelprotocol
    ep = dict(ep)                          # 地址、模型和凭据固定在建客户端的这一刻。
    if not egress.endpoint_allowed(ep, cfg):                 # 「资料不外传」：外面的模型，任何路走到这里都不建
        raise NoModel(egress.OUTSIDE_MODEL % (egress.host_of(ep.get("base_url")) or "地址没填"))
    mc = cfg.get("model") or {}
    kw = dict(model=ep["model"], base_url=ep["base_url"], api_key=ep.get("api_key") or "EMPTY",
              temperature=mc.get("temperature", 0.3), timeout=mc.get("timeout", 180),
              max_tokens=context.max_output(cfg, window, None, ep, full), max_retries=0,    # 重试交给 ModelRetryMiddleware
              streaming=bool(streaming), use_responses_api=False)        # vLLM 只有 Chat Completions
    if boost and boost > 1:
        kw["max_tokens"] = min(kw["max_tokens"] * int(boost), max(kw["max_tokens"], int(window) // 4) if window else kw["max_tokens"] * int(boost))
    if streaming:
        kw["stream_usage"] = True
    if for_summary:
        kw["max_tokens"] = min(kw["max_tokens"], context.SUMMARY_OUTPUT)
    if mc.get("thinking") is not None and modelprotocol.template_switch(ep, cfg):
        # vLLM 的私有参数必须放 extra_body（官方文档的警告：不要放 model_kwargs）
        kw["extra_body"] = {"chat_template_kwargs": {"enable_thinking": bool(mc.get("thinking"))}}
    # 重试由中间件在 handler 内发起，摘要、回顾也各有客户端。发包时仍要重验当前授权。
    def check_target(request, sync=True):
        cancel = model_cancel.get()
        if cancel is not None and cancel.is_set():
            raise NoModel("当前模型调用已取消。")
        if not egress.current_endpoint(ep, cfg):
            raise NoModel("模型设置或资料外传权限已变化，已停止向原端点发送请求。")
        if busy := modelprotocol.deferred(cfg, ep):
            raise busy
        if sync and hasattr(cancel, "bind_httpx"):
            cancel.bind_httpx(request)

    async def check_async(request):
        check_target(request, sync=False)

    # 内网端点不走代理，其他端点保留系统代理和显式的 OPENAI_PROXY。禁止重定向带走请求体。
    external = not ep.get("internal", True)
    opts = dict(trust_env=external, timeout=mc.get("timeout", 180), follow_redirects=False)
    if external and os.environ.get("OPENAI_PROXY"):
        opts["proxy"] = os.environ["OPENAI_PROXY"]
    kw["openai_proxy"] = ""
    client, async_client = modelprotocol.http_clients(cfg, ep, opts, check_target, check_async)
    kw["http_client"], kw["http_async_client"] = client, async_client
    if callbacks or streaming:
        kw["callbacks"] = list(callbacks or [])
        if streaming:
            kw["callbacks"].append(ToolStreamGuard())
    try:
        model = ChatOpenAI(**kw)
    except Exception:
        client.close()
        raise
    weakref.finalize(model.root_client, client.close)
    return model


class NoModel(Exception):
    pass


def _usable(cfg):
    """填好了、而且能用的端点（「资料不外传」开着时，地址在公司外面的不算）。一个都没有抛 NoModel。"""
    from .. import egress, llm as _llm
    eps = [e for e in (cfg.get("endpoints") or []) if e.get("base_url") and e.get("model")]
    if not eps:
        raise NoModel(_llm.NO_MODEL)
    ok = [e for e in eps if egress.endpoint_allowed(e, cfg)]
    if not ok:
        raise NoModel(egress.OUTSIDE_MODEL % (egress.host_of(eps[0].get("base_url")) or "地址没填"))
    return ok


class ChatAdapter:
    """把 LangChain 模型包成 agent.llm 的 chat 接口（手动整理时 context.compress 用；不带工具、不流式）。"""

    def __init__(self, model):
        self.model = model

    def chat(self, messages, tools=None, on_delta=None, cancel=None, max_tokens=None, temperature=None):
        from ..llm import Cancelled
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        options = {"max_tokens": max_tokens} if max_tokens else {}
        ai = self.model.invoke([from_openai(m) for m in messages], **options)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        return summary_reply(ai)


def summary_target(kernel, default, size, limit, tried):
    """摘要无需视觉和工具。按本次可用窗口和权限选服务，重连时优先尝试其余合格端点。"""
    saved = getattr(kernel, "summary_endpoint", None)
    if not saved:
        return default, limit, None
    from .. import capability, egress
    caps = capability.get(kernel.rt)
    endpoints = caps.endpoints()
    order, _ = caps.candidates(size=size, max_output=limit)
    if endpoints != caps.endpoints():
        raise NoModel("整理期间模型设置已变化")
    from ..modelprotocol import deferred
    pool = [endpoints[i] for i in order if egress.current_endpoint(endpoints[i], kernel.cfg)
            and not deferred(kernel.cfg, endpoints[i])]
    if not pool:
        raise NoModel("没有获准的摘要端点")
    last = getattr(kernel, "_current_ep", None)
    if last in pool and caps.context_of(last) - min(limit, caps.output_of(last)) - 1024 >= size:
        # 最近实际处理过会话的模型优先，仍需满足当前授权、可用性及本次窗口。
        pool = [last] + [p for p in pool if p != last]
    ep = next((p for p in pool if capability.ep_key(p) not in tried), pool[0])
    model = default
    if ep != saved:
        plan = caps.context_plan(ep)
        model = chat_openai(kernel.cfg, ep, streaming=False, window=plan["window"],
                            full=plan["full"], for_summary=True)
    return model, min(limit, caps.output_of(ep)), capability.ep_key(ep)


def review_model(rt):
    """后台回顾用的模型（docs/记忆设计.md 5.3）。运行时带了 review_llm_factory 时用它
    （LangChain 模型直接用，MockLLM 一类包成 ScriptedChatModel）；否则按第一个端点建一个不流式的 ChatOpenAI。"""
    if getattr(rt, "review_custom", False):
        obj = rt.review_llm_factory()
        return obj if isinstance(obj, BaseChatModel) else ScriptedChatModel(obj)
    eps = _usable(rt.cfg)
    return chat_openai(rt.cfg, eps[0], None, streaming=False)


def build(rt, kernel):
    """返回 (主模型, [后备模型], 压缩用的模型)。

    运行时带了自定义 llm_factory（测试、--mock）时：工厂给的是 LangChain 模型就直接用，
    否则（MockLLM 一类）包成 ScriptedChatModel。"""
    cbs = [DeltaHandler(kernel)]
    if getattr(rt, "llm_factory_custom", False):
        obj = rt.llm_factory()
        if isinstance(obj, BaseChatModel):
            return obj.model_copy(update={"callbacks": cbs}), [], obj.model_copy(update={"callbacks": []})
        return ScriptedChatModel(obj, callbacks=cbs), [], ScriptedChatModel(obj, callbacks=[])
    eps = _usable(rt.cfg)
    from .. import capability
    plan = capability.get(rt).context_plan(eps[0])
    win, full = plan["window"], plan["full"]
    main = chat_openai(rt.cfg, eps[0], cbs, window=win, full=full)
    # 端点可以是不同的模型（docs/操控电脑.md 第 7 节）：换台和"按需要选端点"都在 kernel.model_call 里做，
    # 只在够格的端点之间换，所以这里不再给 ModelFallbackMiddleware 后备模型
    kernel.endpoint_models = {}
    kernel.endpoint_callbacks = cbs
    kernel.summary_endpoint = dict(eps[0])
    summary = chat_openai(rt.cfg, eps[0], streaming=False, window=win, full=full, for_summary=True)
    return main, [], summary
