"""模型接入：OpenAI 兼容的 Chat Completions。端点池、失败换台、流式、工具调用。
服务端不支持原生工具调用时，自动退到"JSON 模式"：让模型每次输出一个 JSON 对象。"""
from __future__ import annotations
import http.client, json, re, time, urllib.request, urllib.error, socket, threading
from . import toolstream


class LLMError(Exception):
    def __init__(self, msg, kind="error"):
        super().__init__(msg)
        self.kind = kind          # unreachable | http | bad_response


class Cancelled(Exception):
    pass


class _ToolsUnsupported(Exception):
    pass


SHORTER_REPLY = ("上一条输出达到长度上限，整条已丢弃，其中的动作均未执行。"
                 "请精简说明，一次只做一个完整步骤。不能省略用户要求的明细，也不要重做已经执行的步骤。")
# 版本 39：按上面的提示重试之后还是写不下。再给一次机会，把怎么拆说清楚；这一次再不行才停。
LONGER_REPLY = ("输出再次达到长度上限，整条已丢弃，其中的动作均未执行。这一步要写的内容一次写不下，把它拆开："
                "长文档分成上、下两份文件分别生成，表格一次只写一个工作表或一部分行。每次调用只写其中一份，写完一份再写下一份，"
                "汇报里说明分成了哪几份。不要省略用户要求的明细。")
ARGUMENT_ERROR = "模型返回的工具参数不完整或有歧义，本批动作均未执行。"
RETRY_HINTS = {"output_limit": SHORTER_REPLY,
               "tool_arguments": ARGUMENT_ERROR + "请只发一个完整调用，参数必须是一个 JSON 对象，每个字段只填写一次。"}


def check_finish(reason, *, usage=None):
    """回复可能恰好在完整 JSON 后断开。只在协议确认正常结束后才解析、执行或提交。"""
    if reason in ("stop", "tool_calls", "function_call", "eos", "eos_token", "end_turn", "stop_sequence"):
        return
    if reason in ("length", "max_tokens"):
        error = LLMError("模型输出达到长度上限，已丢弃截断的回复。可缩小单步任务后继续。", "output_limit")
        error.usage = usage
        raise error
    if reason == "content_filter":
        raise LLMError("模型服务过滤了本次回复，未执行其中的动作。", "http")
    if reason in ("aborted", "insufficient_system_resource", "error", "cancelled"):
        raise LLMError("模型服务中断了生成，已丢弃未完成的回复。", "unreachable")
    raise LLMError("没有收到模型正常结束的标记，已丢弃未完成的回复。", "unreachable")


VISION_HINTS = ("image", "vision", "multimodal", "multi-modal", "图片", "图像")      # 留着给老代码引用；判断改用 capability.image_error
NO_MODEL = "还没有添加模型，现在不能对话。到「设置 → 模型」里点“添加模型”。"


class ChatResult:
    def __init__(self, content="", tool_calls=None, finish="stop", usage=None, reasoning="", endpoint=""):
        self.content = content or ""
        self.tool_calls = tool_calls or []   # [{"id","name","arguments":dict|None,"raw":str,"error":str|None}]
        self.finish = finish
        self.usage = usage or {}
        self.reasoning = reasoning or ""
        self.endpoint = endpoint
        self.model = ""


def _has_images(messages):
    for m in messages or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in c):
            return True
    return False


def parse_args(raw):
    """把模型给的参数字符串解析成 dict。返回 (dict|None, 错误信息|None)。"""
    if isinstance(raw, dict):
        return raw, None
    s = (raw or "").strip()
    if not s:
        return {}, None
    for cand in (s, s[s.find("{"): s.rfind("}") + 1] if "{" in s and "}" in s else s):
        try:
            v = json.loads(cand)
            if isinstance(v, dict):
                return v, None
        except Exception:
            continue
    return None, "参数不是合法的 JSON 对象"


JSON_MODE_RULES = """
你不能直接调用工具。每次回复必须只输出一个 JSON 对象，不要输出别的文字：
- 要用工具时：{"tool": "工具名", "args": {参数}}
- 可以直接回答用户时：{"final": "给用户的回答"}
一次只能用一个工具。可用工具如下（name：说明；参数为 JSON Schema）：
"""


def _tools_as_text(tools):
    lines = []
    for t in tools:
        f = t["function"]
        lines.append("- %s：%s 参数：%s" % (f["name"], f["description"],
                     json.dumps(f["parameters"], ensure_ascii=False, separators=(",", ":"))))
    return "\n".join(lines)


def to_json_mode(messages, tools):
    """把带工具调用的消息历史改写成纯文本协议。"""
    out = []
    for m in messages:
        role = m["role"]
        if role == "system":
            out.append({"role": "system", "content": m["content"] + "\n" + JSON_MODE_RULES + _tools_as_text(tools)})
        elif role == "assistant" and m.get("tool_calls"):
            c = m["tool_calls"][0]["function"]
            try:
                args = json.loads(c["arguments"])
            except Exception:
                args = {}
            out.append({"role": "assistant", "content": json.dumps({"tool": c["name"], "args": args}, ensure_ascii=False)})
            for extra in m["tool_calls"][1:]:
                pass  # JSON 模式下一次只有一个工具调用
        elif role == "assistant":
            out.append({"role": "assistant", "content": json.dumps({"final": m.get("content") or ""}, ensure_ascii=False)})
        elif role == "tool":
            out.append({"role": "user", "content": "【工具结果】\n" + (m.get("content") or "")})
        else:
            out.append(m)
    return out


class OpenAIClient:
    """一个任务用一个实例，这样它会粘在同一个端点上。

    端点列表里可以是不同的模型（docs/操控电脑.md 第 7 节）：每次请求按需要（工具、图片、大小）选第一个活着、够格的端点；
    一次运行里只往上换、不来回切（begin_run 时重新从头选）；换了模型在 note 里留一句话，由调用方发 notice。
    失败换台只在够格的端点之间换。rt 为 None 时（不知道能力）退回"同一个模型的故障池"。"""

    def __init__(self, cfg, rt=None):
        self.cfg = cfg
        self.rt = rt
        self.idx = 0
        self.json_mode = cfg.get("model", "tool_mode") == "json"
        self._json_endpoints = set()
        self.begin_run()

    def begin_run(self):
        """新的一次运行：从头选端点，换模型的提示重新算。"""
        self.sticky = 0
        self.noted = False
        self.note = None
        self.corrected = []        # 这次发现实际不支持看图的端点名（调用方发 notice）

    def take_note(self):
        """取走一条要告诉用户的话（换了模型、发现某个模型看不了图）。没有返回 None。"""
        out = []
        for name in self.corrected:
            out.append("模型「%s」实际不支持看图，已记下，以后不再把图片发给它。" % name)
        self.corrected = []
        if self.note:
            out.append(self.note)
            self.note = None
        return "\n".join(out) or None

    def _caps(self):
        if self.rt is None:
            return None
        from . import capability
        return capability.get(self.rt)

    def plan(self, messages, tools=None):
        """这次请求会用哪个端点（不发请求）。没有够格的端点时抛 LLMError(kind="no_vision")。"""
        caps = self._caps()
        eps = [e for e in (self.cfg.get("endpoints") or []) if isinstance(e, dict)]
        if caps is None or not eps:
            return eps[self.idx] if 0 <= self.idx < len(eps) else (eps[0] if eps else None)
        order, why = self._order(caps, messages, tools)
        if not order:
            raise self._unavailable(why)
        return eps[order[0]]

    def _unavailable(self, why):
        from . import egress
        eps = self.cfg.get("endpoints") or []
        if not any(egress.current_endpoint(ep, self.cfg) for ep in eps):
            return LLMError(why or "没有授权的可用模型，任务已暂停。", "blocked")
        return LLMError(why, "no_vision")

    def _order(self, caps, messages, tools):
        from . import capability, context
        size = context.estimate(messages) + context.estimate_tools(tools)
        return caps.candidates(need_tools=bool(tools), need_vision=capability.has_images(messages), size=size,
                               sticky=self.sticky, images=capability.count_images(messages))

    def _endpoints(self):
        eps = self.cfg.get("endpoints") or []
        if not eps:
            raise LLMError(NO_MODEL, "unreachable")
        return eps[self.idx:] + eps[:self.idx]

    def chat(self, messages, tools=None, on_delta=None, cancel=None, max_tokens=None, temperature=None, *,
             vision_ctx=None, page_batch=False):
        caps = self._caps()
        if caps is None:
            return self._chat_pool(self._endpoints(), messages, tools, on_delta, cancel, max_tokens, temperature)
        from . import capability
        all_eps = [e for e in (self.cfg.get("endpoints") or []) if isinstance(e, dict)]
        if not all_eps:
            raise LLMError(NO_MODEL, "unreachable")
        tried = set()
        last = None
        while True:
            order, why = self._order(caps, messages, tools)
            order = [i for i in order if i not in tried]
            if not order:
                if why:
                    raise self._unavailable(why)
                raise last or LLMError("所有模型端点都不可用", "unreachable")
            base = (caps.candidates()[0] or [0])[0]
            for i in order:
                ep = all_eps[i]
                tried.add(i)
                if tools and not caps.qualifies(ep, i, tools=True):
                    if self.cfg.get("model", "tool_mode") == "native":
                        last = LLMError("这一步需要工具，当前模型不支持原生工具调用。", "http")
                        continue
                    self._json_endpoints.add(capability.ep_key(ep))
                try:
                    from . import visionbatch
                    limit = caps.request_image_limit(ep)
                    for again in range(6):
                        total = capability.count_images(messages)
                        if page_batch and 0 < limit < total:
                            from .scanread import Rebatch
                            raise Rebatch(limit)
                        had = min(limit, total)
                        try:
                            staged = visionbatch.prepare(messages, limit, ep, self.cfg, caps, vision_ctx, cancel)
                            sent = capability.fit_images(staged, limit)
                            had = capability.count_images(sent)
                            # 摘要/回顾可能改用输出额度较小的后备服务，不能带着首台的额度重发。
                            limit_out = caps.output_of(ep)
                            res = self._chat_pool([ep], sent, tools, on_delta, cancel,
                                                  min(max_tokens, limit_out) if max_tokens else limit_out, temperature)
                            res.sent_images = had
                            break
                        except LLMError as e:
                            had = getattr(e, "sent", had)
                            if e.kind != "images" or again == 5 or had <= 1:
                                raise
                            # 模型服务说图片太多（版本 34）：记下它收几张，少带几张再发一次。这不是"看不了图"
                            n = caps.learn_image_limit(ep, getattr(e, "limit", None), had)
                            limit = min(n, had - 1)
                except LLMError as e:
                    last = e
                    if e.kind == "images":
                        e.kind = "http"            # 少带到只剩一张还说太多：当普通错误报出来，不换台、不记"掉线"
                        raise
                    if e.kind == "output_limit":
                        from . import context
                        e.window_exhausted = context.output_cut_at_window(
                            self.cfg, ep, caps.context_plan(ep), getattr(e, "usage", None))
                        raise
                    if e.kind == "context":
                        e.window = caps.learn_overflow(ep, getattr(e, "limit", None))
                        raise
                    if e.kind == "vision":
                        caps.correct(ep, "vision", False)
                        self.corrected.append(capability.ep_name(ep, i))
                        break               # 重新选：也许还有别的能看图的端点
                    if e.kind in ("http", "tool_arguments", "blocked"):
                        raise
                    if getattr(e, "status_code", None) != 429:
                        caps.mark_alive(ep, False)
                    continue
                caps.mark_alive(ep, True)
                if i != base and not self.noted:
                    self.noted = True
                    self.note = self._switch_note(caps, all_eps, base, i, messages, tools)
                self.sticky = i
                self.idx = i
                return res
            else:
                continue

    def _switch_note(self, caps, eps, base, i, messages, tools):
        from . import capability, context
        name = capability.ep_name(eps[i], i)
        b = eps[base] if 0 <= base < len(eps) else None
        if b is not None and caps.is_alive(b) is False:
            return "模型「%s」连不上，已改用 %s。" % (capability.ep_name(b, base), name)
        if capability.has_images(messages) and b is not None and not caps.qualifies(b, base, vision=True):
            return "这一步需要看图，已改用 %s。" % name
        if tools and b is not None and not caps.qualifies(b, base, tools=True):
            return "这一步需要调用工具，已改用 %s。" % name
        size = context.estimate(messages, b) + context.estimate_tools(tools)
        if b is not None and caps.context_of(b) - caps.output_of(b) - 1024 < size:
            return "这次的内容较多，已改用上下文更大的 %s。" % name
        return "已改用 %s。" % name

    def _chat_pool(self, eps, messages, tools, on_delta, cancel, max_tokens, temperature):
        """依次尝试端点。未设置时仍每台补试一次，显式 0 不重试。长任务的额外重连由外层负责。"""
        mode = self.cfg.get("model", "tool_mode", default="auto")
        retries = self.cfg.get("model", "retries", default=1)
        if type(retries) is not int or retries < 0:
            retries = 1
        last = None
        from .modelprotocol import deferred
        for ep in eps:
            if busy := deferred(self.cfg, ep):
                last = busy
                continue
            for attempt in range(retries + 1):
                try:
                    from .capability import ep_key
                    use_json = bool(tools) and (mode == "json" or mode == "auto" and ep_key(ep) in self._json_endpoints)
                    try:
                        res = self._call(ep, messages, tools, on_delta, cancel, max_tokens, temperature, use_json)
                    except _ToolsUnsupported:
                        if mode == "native":
                            raise LLMError("模型服务不支持工具调用", "http")
                        self.json_mode = True
                        self._json_endpoints.add(ep_key(ep))
                        res = self._call(ep, messages, tools, on_delta, cancel, max_tokens, temperature, True)
                    eps_all = self.cfg.get("endpoints")
                    self.idx = eps_all.index(ep) if ep in eps_all else 0
                    return res
                except Cancelled:
                    raise
                except LLMError as e:
                    last = e
                    if e.kind in ("http", "vision", "images", "context", "output_limit", "tool_arguments", "blocked"):
                        raise
                    if attempt < retries:
                        from . import persistent
                        floor = persistent.server_wait(e)
                        if floor and floor > persistent.SHORT_WAIT:
                            break
                        delay = persistent.backoff(min(5.0, 0.3 * (attempt + 1)), floor)
                        if cancel is None:
                            time.sleep(delay)
                        elif cancel.wait(delay):
                            raise Cancelled() from None
        raise last or LLMError("所有模型端点都不可用", "unreachable")

    def _max_output(self, ep):
        from . import context
        return context.max_output(self.cfg, context.window_of(self.cfg, ep), None, ep)

    def _call(self, ep, messages, tools, on_delta, cancel, max_tokens, temperature, use_json):
        try:
            result = self._exchange(ep, messages, tools, on_delta, cancel, max_tokens, temperature, use_json)
        except Exception:
            # shutdown 会表现成 EOF、HTTP 错误或半条 JSON。主动停止不触发重试、切换端点或降级。
            if cancel is not None and cancel.is_set():
                raise Cancelled() from None
            raise
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        return result

    def _exchange(self, ep, messages, tools, on_delta, cancel, max_tokens, temperature, use_json):
        mc = self.cfg.get("model") or {}
        body = {"model": ep["model"], "stream": True, "stream_options": {"include_usage": True},
                "temperature": mc.get("temperature", 0.3) if temperature is None else temperature,
                "max_tokens": max_tokens or self._max_output(ep)}
        from . import modelprotocol
        if mc.get("thinking") is not None and modelprotocol.template_switch(ep, self.cfg):
            body["chat_template_kwargs"] = {"enable_thinking": bool(mc.get("thinking"))}
        if tools and use_json:
            body["messages"] = to_json_mode(messages, tools)
            body["response_format"] = {"type": "json_object"}
        else:
            body["messages"] = messages
            if tools:
                body["tools"] = tools
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if ep.get("api_key"):
            headers["Authorization"] = "Bearer " + ep["api_key"]
        from . import egress, modelprotocol
        if not egress.endpoint_allowed(ep, self.cfg):        # 「资料不外传」：外面的模型，任何路走到这里都不发
            raise LLMError(egress.OUTSIDE_MODEL % (egress.host_of(ep.get("base_url")) or "地址没填"), "blocked")
        opener = modelprotocol.opener(ep, cancel)
        def check():
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            if not egress.current_endpoint(ep, self.cfg):
                raise LLMError("模型服务配置或资料发送权限已变化，已停止发送。请核对设置后继续。", "blocked")
        try:
            resp = modelprotocol.open_chat(self.cfg, ep, body, headers, opener, mc.get("timeout", 180), check)
        except urllib.error.HTTPError as e:
            with e:
                detail = e.read(4096).decode("utf-8", "replace")
            if e.code in (400, 422) and _has_images(messages):
                from . import capability
                kind = capability.image_error(detail)         # 版本 34：只认明说"不支持图片"的；"图片太多"另算
                if kind and kind[0] == "unsupported":
                    raise LLMError("模型服务不支持图片（HTTP %d）：%s" % (e.code, detail[:200]), "vision")
                if kind and kind[0] == "too_many":
                    err = LLMError("模型服务说图片太多（HTTP %d）：%s" % (e.code, detail[:200]), "images")
                    err.limit = kind[1]
                    raise err
            if tools and not use_json and modelprotocol.tools_unsupported(e.code, detail):
                raise _ToolsUnsupported()
            if e.code in (408, 425, 429, 500, 502, 503, 504):
                from . import persistent
                err = LLMError("模型服务暂时不可用（HTTP %d）" % e.code, "unreachable")
                err.status_code = e.code
                err.retry_after = persistent.retry_after(e.headers)
                raise err from None
            from . import capability
            over = capability.parse_overflow(e.code, detail)
            if over is not None:
                # 装不下（版本 22）：带上服务端报的上限，上层记下来、压缩后再试一次
                err = LLMError(capability.overflow_text(over["limit"]), "context")
                err.limit, err.detail = over["limit"], detail[:300]
                raise err
            if e.code == 404:
                # 版本 38：模型名填错、地址填错是自己部署时最常见的两种错，单独说清楚（以前是一段原样的英文 JSON）
                if re.search(r"model\b.{0,80}\b(does not exist|not found)|model_not_found", detail, re.I):
                    raise LLMError("模型服务上没有这个名字的模型（HTTP 404）。请在 设置 → 模型 里核对“模型名”，要和服务上的名字一字不差。", "http")
                raise LLMError("模型服务的地址不对（HTTP 404）。请在 设置 → 模型 里核对“服务地址”，一般以 /v1 结尾。", "http")
            raise LLMError("模型服务返回错误（HTTP %d）：%s" % (e.code, (modelprotocol.error_message(detail) or detail)[:600]), "http")
        except (urllib.error.URLError, socket.timeout, ConnectionError, OSError, http.client.HTTPException) as e:
            raise LLMError("连不上模型服务 %s：%s" % (ep.get("name") or ep["base_url"], e), "unreachable")
        content, reasoning, calls, usage, finish = [], [], toolstream.ToolDeltas(), {}, None
        try:
            ctype = resp.headers.get("Content-Type", "")
            if "event-stream" not in ctype:
                # 部分兼容端点忽略 stream=True。完整 JSON 本身不能代替服务的结束标记。
                try:
                    j = toolstream.loads(resp.read().decode("utf-8"))
                    choice = j["choices"][0]
                    usage, finish = j.get("usage") or {}, choice.get("finish_reason")
                    check_finish(finish, usage=usage)
                    msg = choice["message"]
                    value = msg.get("content") or ""
                    thought = msg.get("reasoning_content") or msg.get("reasoning") or ""
                    if j.get("error") or not isinstance(value, str) or not isinstance(thought, str):
                        raise LLMError("模型服务未返回完整文本，未提交回复。", "unreachable")
                    content.append(value)
                    reasoning.append(thought)
                    for i, c in enumerate(msg.get("tool_calls") or []):
                        fn = c["function"]
                        raw = fn.get("arguments")
                        calls.add(i, c.get("id"), fn.get("name"), json.dumps(raw) if isinstance(raw, dict) else raw)
                except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                    raise LLMError("模型回复不完整或格式无效，已丢弃。", "unreachable") from exc
            else:
                for line in resp:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    line = line.decode("utf-8").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        # 传输结束不表示生成正常完成。仅有用量、半截正文也可能跟着 [DONE]。
                        break
                    try:
                        j = toolstream.loads(data)
                    except ValueError as exc:
                        raise LLMError("模型流式回复不完整，已丢弃。", "unreachable") from exc
                    if j.get("error"):
                        raise LLMError("模型服务在生成途中返回错误，未提交回复。", "unreachable")
                    if j.get("usage"):
                        usage = j["usage"]
                    ch = (j.get("choices") or [None])[0]
                    if not ch:
                        continue
                    d = ch.get("delta") or {}
                    reason = ch.get("finish_reason")
                    if finish and (d.get("tool_calls") or d.get("content") or (reason and reason != finish)):
                        raise LLMError("已结束的模型回复又收到动作或内容，已丢弃。", "unreachable")
                    if reason:
                        finish = reason
                    r = d.get("reasoning_content") or d.get("reasoning")
                    if (r and not isinstance(r, str)) or (d.get("content") and not isinstance(d["content"], str)):
                        raise LLMError("模型返回的文本片段格式不正确。", "unreachable")
                    if r:
                        reasoning.append(r)
                    if d.get("content"):
                        content.append(d["content"])
                        if on_delta and not use_json:
                            on_delta(d["content"])
                    for i, c in enumerate(d.get("tool_calls") or []):
                        fn = c.get("function") or {}
                        calls.add(c.get("index", i), c.get("id"), fn.get("name"), fn.get("arguments"))
        except Cancelled:
            raise
        except toolstream.Invalid:
            raise LLMError(ARGUMENT_ERROR, "tool_arguments") from None
        except (TypeError, AttributeError, IndexError, UnicodeError) as e:
            raise LLMError("模型流的格式无效，未提交回复。", "unreachable") from e
        except (socket.timeout, ConnectionError, OSError, http.client.HTTPException) as e:
            raise LLMError("模型回复中途断开：%s" % e, "unreachable")
        finally:
            try:
                resp.close()
            except Exception:
                pass
        check_finish(finish, usage=usage)
        text = "".join(content)
        tool_calls = []
        if tools and use_json:
            # 兼容模式只执行整条结构化回复，不能从一段说明、示例或未授权的工具名中截取动作。
            try:
                obj = toolstream.loads(text)
            except ValueError:
                obj = None
            names = {t["function"]["name"] for t in tools}
            if (isinstance(obj, dict) and set(obj) == {"tool", "args"}
                    and isinstance(obj["tool"], str) and obj["tool"] in names and isinstance(obj["args"], dict)):
                args = obj.get("args")
                tool_calls.append({"id": "j%d" % int(time.time() * 1000), "name": obj["tool"],
                                   "arguments": args, "raw": json.dumps(args, ensure_ascii=False), "error": None})
                text = ""
            elif isinstance(obj, dict) and set(obj) == {"final"} and isinstance(obj["final"], str):
                text = str(obj["final"])
                if on_delta:
                    on_delta(text)
        else:
            try:
                tool_calls = calls.complete()
            except toolstream.Invalid:
                raise LLMError(ARGUMENT_ERROR, "tool_arguments") from None
            for i, call in enumerate(tool_calls):
                if not call["id"]:
                    call["id"] = "c%d_%d" % (int(time.time() * 1000), i)
        res = ChatResult(text, tool_calls, finish, usage, "".join(reasoning), ep.get("name") or ep["base_url"])
        res.model = ep.get("model") or ""
        if getattr(self.rt, "route_info", None):
            res.route = self.rt.route_info(ep)
        return res

    def ping(self):
        """逐个测试端点，返回 [{name, ok, detail}]。"""
        from . import egress, modelprotocol
        out = []
        for ep in self.cfg.get("endpoints") or []:
            try:
                if not egress.current_endpoint(ep, self.cfg):
                    raise LLMError("模型设置或授权不允许向此端点发包。", "blocked")
                req = urllib.request.Request(ep["base_url"].rstrip("/") + "/models",
                                             headers={"Authorization": "Bearer " + ep["api_key"]} if ep.get("api_key") else {})
                with modelprotocol.opener(ep).open(req, timeout=6) as resp:
                    j = json.loads(resp.read().decode("utf-8", "replace"))
                ids = [d.get("id") for d in j.get("data", [])]
                out.append({"name": ep.get("name"), "ok": True, "detail": "可用模型：" + "、".join(ids[:5]),
                            "model_found": ep["model"] in ids})
            except Exception as e:
                out.append({"name": ep.get("name"), "ok": False, "detail": str(e)[:200]})
        return out


class MockLLM:
    """假模型：按脚本回放固定回复，用来测试状态、批准、断线和恢复。"""

    def __init__(self, script=None, delay=0.0):
        self.script = list(script or [])
        self.calls = []            # 每次请求时的消息快照
        self.delay = delay
        self.lock = threading.Lock()
        self.json_mode = False

    def chat(self, messages, tools=None, on_delta=None, cancel=None, max_tokens=None, temperature=None):
        with self.lock:
            self.calls.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            item = self.script.pop(0) if self.script else {"content": "（假模型脚本结束）"}
        if callable(item):
            item = item(messages, tools)
        end = time.time() + (item.get("delay", self.delay) if isinstance(item, dict) else self.delay)
        while time.time() < end:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            time.sleep(0.01)
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if item.get("error"):
            raise LLMError(item["error"], item.get("kind", "unreachable"))
        text = item.get("content", "")
        if text and on_delta:
            on_delta(text)
        calls = []
        for i, tc in enumerate(item.get("tool_calls") or []):
            name, args = tc[0], tc[1]
            raw = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            parsed, err = parse_args(raw)
            calls.append({"id": "m%d_%d" % (len(self.calls), i), "name": name, "arguments": parsed, "raw": raw, "error": err})
        return ChatResult(text, calls, "tool_calls" if calls else "stop", {"prompt_tokens": 0, "completion_tokens": 0}, "", "mock")

    def ping(self):
        return [{"name": "mock", "ok": True, "detail": "假模型"}]


_URL_RE = None


def _demo_url(text):
    """用户的话里有"打开网页"加一个网址时，取出网址。"""
    global _URL_RE
    import re
    if _URL_RE is None:
        _URL_RE = re.compile(r"(https?://[^\s，。、“”\"'<>）)]+|(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:/[^\s，。、“”\"'<>）)]*)?)", re.I)
    if "打开网页" not in (text or ""):
        return None
    m = _URL_RE.search(text)
    return m.group(1) if m else None


def _user_text(m):
    c = m.get("content")
    if isinstance(c, list):
        return "\n".join(p.get("text") or "" for p in c if isinstance(p, dict))
    return c or ""


def demo_script(messages, tools):
    """--mock 启动时用的演示逻辑：不连模型也能看界面。
    用户说"打开网页 + 网址"、而且模型看得到浏览器工具时：打开 → 看一眼 → 回一句话（演示操作网页的步骤和批准卡片）。"""
    last = messages[-1]
    names = {((t.get("function") or {}).get("name")) for t in (tools or [])}
    hspace = bool(messages) and messages[0].get("role") == "system" and "你在 Hspace 里" in str(messages[0].get("content") or "")
    if hspace and "kb_search" in names:
        # Hspace（docs/两种模式.md）：先在资料里查，再回一句带出处编号的话；查不到就说资料里没有找到
        if last["role"] == "user":
            q = _user_text(last).strip().split("\n")[0][:60] or "资料"
            return {"content": "", "tool_calls": [("kb_search", {"query": q})]}
        if last["role"] == "tool" and _prev_tool(messages) == "kb_search":
            return {"content": _demo_kb_answer(last.get("content") or "")}
    if last["role"] == "user":
        url = _demo_url(_user_text(last))
        if url and "browser_open" in names:
            return {"content": "", "tool_calls": [("browser_open", {"url": url})]}
        return {"content": "", "tool_calls": [("list_dir", {"path": "."})]}
    if last["role"] == "tool":
        prev = None
        for m in reversed(messages):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                prev = m["tool_calls"][-1]["function"]["name"]
                break
        if prev == "browser_open":
            if (last.get("content") or "").startswith("已打开") and "browser_look" in names:
                return {"content": "", "tool_calls": [("browser_look", {})]}
            return {"content": "这是演示模式。网页没有打开：%s" % (last.get("content") or "")[:200]}
        if prev in ("browser_open", "browser_look"):
            return {"content": "这是演示模式（没有连接真实模型）。网页已经打开，页面内容在上面的步骤里。接上模型后就可以让我接着填表、点按钮。"}
    return {"content": "这是演示模式（没有连接真实模型）。我看了一下工作区，上面是文件列表。接上模型后就可以真正干活了。"}


def _prev_tool(messages):
    for m in reversed(messages):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            return m["tool_calls"][-1]["function"]["name"]
    return None


def _demo_kb_answer(content):
    """演示模式的 Hspace 回答：引用检索结果里的第一条。"""
    import re
    m = re.search(r"^\[(\d+)\] (.+)$\n(.+)$", content, re.M)
    if not m:
        return "资料里没有找到相关的内容。（这是演示模式，没有连接真实模型。）"
    n, where, body = m.group(1), m.group(2), m.group(3).strip()
    # 问答对、标准答案的片段是"问：…\n答：…"：摘"答"那一行，不要只把问题念一遍
    qa = re.search(r"^\[%s\] .+$\n问：.*$\n答：(.+)$" % n, content, re.M)
    if qa:
        body = qa.group(1).strip()
    if len(body) > 80:
        body = body[:80] + "……"
    return "资料里是这么写的：%s [%s]\n\n出处：%s。（这是演示模式，没有连接真实模型，只是把检索到的第一条摘出来。）" % (body, n, where)
