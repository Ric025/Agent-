"""执行循环：一个任务一个线程。每一圈先看账本再决定做什么，所以进程重启后能自然接上。

一圈：读任务和事件 → 有待处理的工具调用就逐个处理（校验、批准、执行、记结果）→
否则组装上下文问模型 → 把回复写进账本 → 回到开头。"""
from __future__ import annotations
import json, threading, time
from . import context, hooks, policy
from .llm import Cancelled, LLMError, LONGER_REPLY, OpenAIClient, RETRY_HINTS
from .store import digest_of, new_id
from .tools import available, to_text
from . import toolbatch, toolflow
from .tools import fix_args as toolfix

UNKNOWN_TEXT = "此动作在执行中途程序中断，结果未知。不要重做。先核实现场（例如检查文件是否已经生成），或者询问用户。"
VOID_TEXT = "未执行：用户更改了要求"
OVERFLOW_NOTE = "模型服务说这次的内容装不下，已将本次上下文预算调整为 %s 个 token，整理后再试一次。"
CANCEL_TEXT = "未执行：用户取消了任务"
DISABLED_TEXT = "这个工具已被管理员或用户禁用。"
DENIED_TEXT = "用户拒绝了这个操作。不要换一种方式重试，问用户想怎么做。"
ORIGINAL_DENIED_TEXT = "用户不让直接改他原有的文件。原文件不要动：把改好的内容另存成新文件（原名后面加“_修改版”），然后告诉用户新文件在哪。"


def denied_text(risk):
    """用户拒绝之后告诉模型的话。直接改原文件被拒绝：不是不做了，是改成另存一份。"""
    return ORIGINAL_DENIED_TEXT if risk == "original" else DENIED_TEXT
MISMATCH_TEXT = "未执行：批准的内容和要执行的内容不一致。"
DRIFT_TEXT = "未执行：执行前情况有变（例如页面换了、文件已经存在），这一步需要先征求用户同意。如果仍要做，请再调用一次。"

TERMINAL = ("done", "failed", "unknown", "denied", "voided")
# 这些工具"执行中"其实是在等人，没有副作用；中断后可以安全地重新进入
REENTRANT = ("ask_user",)


class Interrupt(Exception):
    """等人期间被暂停或取消。由循环按暂停或取消处理。"""

    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind      # pause | cancel | stale（主任务改了要求，子代理该停了）


class Shutdown(Exception):
    """运行时正在关闭：线程直接退出，不改账本里的状态（下次启动由 recover 处理）。"""


class Counters:
    """预算计数。主任务用 Runtime 里的 Live（用户继续时清零）；子代理用自己的。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self.steps = 0
        self.failures = 0
        self.started = time.time()
        self.waited = 0.0      # 等人批准、等人回答的时间不算进总时长
        self.browser_actions = 0   # 这次运行里做了几次浏览器动作（browser.max_actions）


class Ctx:
    """交给工具处理函数的上下文。"""

    def __init__(self, runner):
        self.runner = runner
        self.rt = runner.rt
        self.store = runner.store
        self.cfg = runner.cfg
        self.sid = runner.sid
        self.ws = runner.ws
        self.root = runner.ws["path"]
        self.is_sub = runner.sub
        from . import modes
        self.mode = modes.of_session(runner.store, runner.sid)      # 对话的模式（docs/两种模式.md 1.3）
        self.call_id = None
        self.action_id = None
        from .doctext import PDFLayoutCache
        self.pdf_layout_cache = PDFLayoutCache()

    def emit(self, etype, payload):
        return self.rt.emit(self.sid, etype, payload)

    def ask(self, question, options=None):
        return self.runner.ask(question, options or [])


# ---------------- 从账本读状态的小函数 ----------------

def pending_calls(events):
    """最后一条 assistant_message 里还没有 tool_result 的调用。返回 (那条事件, [调用])。"""
    amsg = None
    for e in reversed(events):
        if e["type"] == "assistant_message":
            amsg = e
            break
    if not amsg or not amsg["payload"].get("tool_calls"):
        return None, []
    ids = {c["id"] for c in amsg["payload"]["tool_calls"]}
    done = {e["payload"].get("call_id") for e in events
            if e["type"] == "tool_result" and e["seq"] > amsg["seq"] and e["payload"].get("call_id") in ids}
    return amsg, [c for c in amsg["payload"]["tool_calls"] if c["id"] not in done]


def last_chat_event(events):
    for e in reversed(events):
        if e["type"] in context.CHAT_TYPES:
            return e
    return None


def open_question(events):
    """还没回答、调用也还没出结果的提问。"""
    answered_calls, answered_questions = set(), set()
    for e in reversed(events):
        if e["type"] not in ("question", "answer", "tool_result"):
            continue
        p = e["payload"]
        cid = p.get("call_id")
        if e["type"] in ("answer", "tool_result") and p.get("question_seq") is not None:
            answered_questions.add((cid, p["question_seq"]))
        elif e["type"] in ("answer", "tool_result"):
            answered_calls.add(cid)
        elif e["type"] == "question":
            if cid not in answered_calls and (cid, e["seq"]) not in answered_questions:
                return e
            answered_calls.add(cid)   # 同一编号下更早的提问已经被取代
    return None


def action_for(store, sid, call_id):
    r = store.one("SELECT id FROM actions WHERE session_id=? AND call_id=? ORDER BY created DESC LIMIT 1", (sid, call_id))
    return store.action(r["id"]) if r else None


def result_fields(extra, image):
    """动作提交到结果事件落盘之间，重启也能拿回同一批原图，不用再次截图或读文件。"""
    if not image:
        return extra
    imgs = [i for i in (image if isinstance(image, (list, tuple)) else [image]) if i]
    fields = dict(extra or {})
    if imgs:
        fields["image"] = imgs[0]
    if len(imgs) > 1:
        fields["images"] = imgs
    return fields


def write_result(rt, sid, call, ok, content, action_id=None, tool=None, truncated=False, image=None, extra=None):
    p = {"call_id": call["id"], "action_id": action_id, "tool": tool or call.get("name"), "ok": bool(ok), "content": content}
    if p["tool"] == "run_code" and action_id and not ok:
        from .tools.ptc import close_pending
        close_pending(rt, sid, action_id)
    if call.get("parent_action_id"):
        p["parent_action_id"] = call["parent_action_id"]
    code = toolflow.result_code(ok, content)
    p.update(code=code, retryable=toolflow.retryable(p["tool"], code))
    if truncated:
        p["truncated"] = True
    extra = result_fields(extra, image)
    if extra:
        for k, v in extra.items():        # 工具给界面的结构化数据（kb_search 的 hits、display 等，docs/两种模式.md 3.1）
            p.setdefault(k, v)
    return rt.emit(sid, "tool_result", p)


def with_display(payload, tool, ctx, args):
    """tool_started 和 approval_requested 里加一个给界面用的 display（docs/操控电脑.md 2.4）。"""
    if payload.get("risk") == "original":
        from .tools.fs import original_snapshot
        payload["original_snapshot"] = original_snapshot(ctx, payload["tool"], args)
    d = tool.display_of(ctx, args) if tool is not None and hasattr(tool, "display_of") else None
    if d:
        payload["display"] = d
    return payload


def cancel_pending(rt, sid):
    """任务取消：给还没结果的调用补上"已取消"，没做完的动作作废。"""
    store = rt.store
    _, pend = pending_calls(store.events(sid))
    for c in pend:
        a = action_for(store, sid, c["id"])
        if a and a["state"] not in TERMINAL:
            store.set_action(a["id"], "voided")
            store.audit(sid, a, "取消", "未执行")
        write_result(rt, sid, c, False, CANCEL_TEXT, a["id"] if a else None)
    for a in store.actions(sid, states=("proposed", "awaiting", "approved")):
        store.set_action(a["id"], "voided")


def _args_digest(args):
    s = json.dumps(args, ensure_ascii=False, sort_keys=True)
    return s if len(s) <= 300 else s[:300] + "…"


# ---------------- 执行循环 ----------------

class Runner:
    def __init__(self, rt, sid, llm, sub=False, ctl=None, counters=None, *, program=None):
        self.rt, self.store, self.cfg = rt, rt.store, rt.cfg
        self.sid, self.llm, self.sub = sid, llm, sub
        self.ctl = ctl or sid           # 暂停、取消标志看哪个任务（子代理跟随主任务）
        s = self.store.session(sid)
        self.ws = self.store.workspace(s["workspace_id"]) if s else None
        if not self.ws:
            raise RuntimeError("任务所在的工作区不存在了")
        self.counters = counters or Counters()
        self.parent_rev = None
        if sub and s.get("parent_id"):
            p = self.store.session(s["parent_id"])
            self.parent_rev = p["revision"] if p else None
        self.ctx = Ctx(self)
        self.ctx.read_scope = tuple(s["meta"].get("auto_files") or ()) if sub else ()
        self.ctx.text_only = bool(sub and s["meta"].get("auto_items"))
        if program is not None:
            # 仅复用单步工具的检查、批准、停止和记账。程序不创建子会话、不调模型、不扩大工具范围。
            outer, bindings = program
            self.ctx.program_parent = outer.action_id
            self.tools = {name: outer.runner.tools[name] for name in bindings}
            self.toolset, self.guard = outer.runner.toolset, outer.runner.guard
            return
        # 系统提示在一次运行中保持不变。工具清单（Manus 的经验：中途变化会让模型困惑、缓存失效）只在加载新的一组时变
        # （docs/借鉴开源项目.md 3.4）：self.tools 是这次能用的全部工具（校验、执行都按它），
        # 给模型看的是 self.toolset.visible()（按需加载时是带上的那几组 + tool_load）
        self.tools = {}
        for t in available(self.ctx, sub):
            self.tools.setdefault(t.name, t)
        from . import toolsets
        self.toolset = toolsets.Toolset(rt, sid, self.ctx.mode, list(self.tools.values()), sub=sub)
        if self.toolset.lazy:
            self.tools[toolsets.TOOL_LOAD] = self.toolset.load_tool()
        self.guard = toolsets.LoopGuard(toolsets.guard_limit(self.cfg))
        if not sub and counters is not None and hasattr(counters, "toolset"):
            counters.toolset = self.toolset          # /状态 读运行中的那一份
        self.system = context.system_prompt(rt, self.ws, sub, mode=self.ctx.mode)
        if not sub and s["meta"].get("manual_handoff_note"):
            self.system += "\n" + s["meta"]["manual_handoff_note"]
        if not sub and hasattr(llm, "begin_run"):
            llm.begin_run()        # 每次运行从头选端点（docs/操控电脑.md 7.3）
        if not sub:
            try:
                from . import capability
                capability.get(rt).note_outside(self.sid)      # 排在前面的模型在公司外面没用上：说一句（版本 34）
            except Exception:
                pass

    @property
    def specs(self):
        """这一次模型调用给模型看的工具定义。"""
        return self.toolset.specs()

    def _new_turn(self):
        """运行中来了新的用户发言（插话）：补算信号；新的一轮，重复调用检测清零。"""
        if self.toolset.refresh():
            self.guard.reset()

    # ---- 小工具 ----
    def budget(self, key):
        return self.cfg.get("budgets", key)

    def live(self):
        return self.rt._live(self.ctl)

    def set_status(self, status, reason=None):
        self.rt.set_status(self.sid, status, reason)

    def notice(self, text):
        self.rt.emit(self.sid, "notice", {"text": text})

    def _check_flags(self):
        """每次要做下一件事之前看一眼：关闭、取消、暂停。"""
        if self.rt.closing:
            raise Shutdown()
        lv = self.live()
        if self.sub:
            if lv.cancel:
                raise Interrupt("cancel")
            if lv.pause:
                raise Interrupt("pause")
            if self._parent_changed():
                raise Interrupt("stale")
            return None
        if lv.cancel:
            return "cancel"
        if lv.pause:
            return "pause"
        return None

    def _parent_changed(self):
        if self.parent_rev is None:
            return False
        s = self.store.session(self.store.session(self.sid)["parent_id"])
        return bool(s) and s["revision"] != self.parent_rev

    # ---- 主循环 ----
    def run(self):
        """跑到需要停下为止，返回最终状态。主任务通过 rt._end 落状态（期间有人"踢"一下就再转一圈）。"""
        while True:
            r = self.step()
            if r is None:
                continue
            status, reason = r
            if self.sub:
                self.set_status(status, reason)
                return status
            if self.rt._end(self.sid, status, reason):
                return status

    def step(self):
        flag = self._check_flags()
        if flag == "cancel":
            cancel_pending(self.rt, self.sid)
            return ("cancelled", None)
        if flag == "pause":
            return ("paused", "用户暂停")
        s = self.store.session(self.sid)
        events = self.store.events(self.sid)
        amsg, pend = pending_calls(events)
        if pend:
            return self.handle_call(s, amsg, pend)
        last = last_chat_event(events)
        if last is None:
            return ("idle", None)
        if last["type"] == "assistant_message" and not last["payload"].get("tool_calls"):
            return ("done", None)
        c = self.counters
        if self.sub:
            max_steps = int(context.limit_of(self.budget("sub_agent_steps")))
        else:
            # 版本 33：默认不限（0）。设了上限时，深入研究的那一轮翻倍（docs/两种模式.md 9.4）
            max_steps = context.step_limit(self.budget("max_steps"), context.turn_is_deep(events))
        if max_steps and c.steps >= max_steps:
            self.notice("已经连续执行了 %d 步，先停下来。看一下进展，需要的话点继续。" % c.steps)
            return ("paused", "步数用尽")
        minutes = context.limit_of(self.budget("max_minutes"))
        if minutes and time.time() - c.started - c.waited > minutes * 60:
            self.notice("这次已经运行超过 %g 分钟，先停下来。需要的话点继续。" % minutes)
            return ("paused", "超时")
        return self.think(s["revision"])

    # ---- 问模型 ----
    def think(self, rev):
        from .cancellation import ModelCancel
        if not self.sub:
            self._new_turn()
        ev = ModelCancel()
        lv = self.live()
        with self.rt.cv:
            if self.rt.closing or lv.cancel or lv.pause:
                return None
            lv.register_model(ev, self.sub)
        try:
            from . import completion, delegation, reading
            standalone = completion.isolated_reply(self.ctx)
            try:
                messages = ([{"role": "system", "content": self.system}, {"role": "user", "content": standalone}]
                            if standalone else self.build(self.store.events(self.sid), ev))
            except LLMError as e:
                if e.kind != "no_vision":
                    raise
                return self._tell(rev, str(e))
            # 片段不落账、没有序号。带上"这次调用开始时账本写到了第几条"，界面装载对话时
            # 如果已经装进了这次调用的最终回答，就能认出这些片段是过时的，不会把同一段话再显示一遍
            from .llm import ChatResult
            retries, resized, auto, meta = {}, False, None, None
            planned = None if standalone else delegation.propose(self.ctx, self.tools, "arguments")
            from . import scanread
            scan = None if planned or standalone else scanread.plan(self.ctx, self.tools, messages[-3:])
            guidance, direct = ("", False) if planned or standalone or scan else delegation.guidance(self.ctx)
            plan_hint = (delegation.pending_read_plan(self.ctx)
                         if not (planned or standalone or scan or guidance) and "todo_write" in self.tools else "")
            delivery = "" if planned or standalone or scan else completion.delivery_report_hint(self.ctx)
            closed = direct
            final_scan = False
            # 全放行（版本 39）：连续失败到了次数不停下来，这一次请求里提醒模型换办法或者跳过这一项
            soft, hard = self.failure_limits()
            tip = ""
            if soft < hard and self.counters.failures >= soft and not standalone:
                from . import autonomy
                tip = autonomy.FAILURE_HINT % self.counters.failures
            try:
                while True:
                    if planned:
                        call, meta = planned
                        res = ChatResult(tool_calls=[call], finish="tool_calls")
                        break
                    if scan and scan.final_hint:
                        messages = [*messages[:-1], {"role": "user", "content": scan.final_hint}]
                        final_scan, scan = True, None
                    request = messages
                    if retries or guidance or tip:
                        extra = "\n".join(retries.values()) if retries else guidance
                        prompt = messages[0]["content"] + "\n" + "\n".join(x for x in (extra, tip) if x)
                        request = [dict(messages[0], content=prompt), *messages[1:]]
                    report_only, no_tools = reading.report_mode(closed, direct, retries, isolated=bool(standalone))
                    if final_scan or delivery:
                        report_only = no_tools = True
                    plan_only = plan_hint and not report_only
                    if plan_only:
                        request = [*request, {"role": "user", "content": plan_hint}]
                    elif report_only and not final_scan and (hint := delivery or delegation.report_hint(self.ctx, closed, retries)):
                        request = [*request, {"role": "user", "content": hint}]
                    if scan:
                        request, no_tools = scan.request(), True
                    try:
                        from . import persistent

                        # 重连复用未提交的请求，新草稿使用重连事件之后的序号。
                        def infer(request=request, no_tools=no_tools, internal=bool(scan),
                                  hold=reading.hold_draft(self.ctx)):
                            base = self.store.last_seq()
                            active = True
                            gate = threading.Lock()

                            def send_delta(text):
                                # 丢弃已停止、已返回或被重试替换的那次调用的迟到片段。
                                with gate:
                                    if active and not internal and not hold and not ev.is_set():
                                        self.rt.emit(self.sid, "assistant_delta", {"text": text, "base": base}, store=False)

                            try:
                                specs = [] if no_tools else self.specs
                                if plan_only:
                                    specs = [s for s in specs if s["function"]["name"] == "todo_write"]
                                return self.llm.chat(
                                    request, tools=specs or None,
                                    on_delta=send_delta, cancel=ev, max_tokens=None,
                                    **({"vision_ctx": self.ctx, "page_batch": internal}
                                       if isinstance(self.llm, OpenAIClient) else {}))
                            finally:
                                with gate:
                                    active = False
                        res = persistent.infer(self.ctx, infer, ev) if isinstance(self.llm, OpenAIClient) else infer()
                    except scanread.Rebatch as smaller:
                        scan.shrink(smaller.args[0])
                        self.rt.emit(self.sid, "model_retry", {"reason": "page_rebatch"}, revision=rev)
                        continue
                    except LLMError as e:
                        if (getattr(e, "window_exhausted", False) and not (standalone or resized or retries
                                or scan or report_only or ev.is_set())):
                            # HTTP 200 也可能只留下几百个输出 token。按安全切点压缩，避免重发同一段历史。
                            resized = True
                            messages = self.build(self.store.events(self.sid), ev, overflow=True)
                        if scan:
                            scan = None
                            guidance, direct = delegation.guidance(self.ctx)
                            closed = direct
                        if e.kind in RETRY_HINTS and e.kind not in retries and not ev.is_set():
                            retries[e.kind] = RETRY_HINTS[e.kind]
                            self.rt.emit(self.sid, "model_retry", {"reason": e.kind}, revision=rev)
                            continue
                        if e.kind == "output_limit" and "output_limit_again" not in retries and not ev.is_set():
                            # 版本 39：按"精简"重试之后还是写不下，再给一次机会，告诉它怎么拆
                            retries["output_limit_again"] = LONGER_REPLY
                            self.rt.emit(self.sid, "model_retry", {"reason": e.kind, "again": True}, revision=rev)
                            continue
                        if standalone or resized or e.kind != "context" or getattr(e, "window", None) is None:
                            raise
                        resized = True
                        self.rt.emit(self.sid, "notice", {"text": OVERFLOW_NOTE % format(int(e.window), ",")})
                        messages = self.build(self.store.events(self.sid), ev, overflow=True)
                        continue
                    if (self.sub and not self.ctx.read_scope and not self.ctx.text_only and not report_only) or ev.is_set():
                        break
                    if scan:
                        if self.store.session(self.sid)["revision"] != rev:
                            return None
                        sent_images = getattr(res, "sent_images", None)
                        accepted = scan.answer(res.content, res.tool_calls, "arguments", self.ctx, self.tools,
                                               sent_images=sent_images, usage=res.usage)
                        if accepted is scanread.MORE:
                            continue
                        if accepted:
                            res.content, call, meta = accepted
                            res.tool_calls = [call] if call else []
                            break
                        self.rt.emit(self.sid, "model_retry", {"reason": scan.retry_reason(self.ctx, sent_images),
                                                              "usage": res.usage}, revision=rev)
                        scan = None
                        guidance, direct = delegation.guidance(self.ctx)
                        closed = direct
                        continue
                    if direct and not retries and not res.tool_calls and not (res.content or "").strip():
                        # 有的兼容端在历史含工具、收尾请求却不带工具定义时返回空串。保留上下文恢复定义。
                        direct = False
                        self.rt.emit(self.sid, "model_retry", {"reason": "empty_final", "usage": res.usage}, revision=rev)
                        continue
                    if self.store.session(self.sid)["revision"] != rev:
                        return None
                    res.content, auto, note, meta = reading.check_reply(
                        self.ctx, res.content, res.tool_calls, self.tools, retries, "arguments",
                        report_only=report_only, isolated=bool(standalone), plan_tool="todo_write" if plan_only else None)
                    if not note:
                        if auto:
                            res.content, res.tool_calls = "", [auto]
                        break
                    if meta.get("review_plan"):
                        plan_hint = completion.delivery_plan_hint(self.ctx)
                    retries[meta["reason"]] = note
                    self.rt.emit(self.sid, "model_retry", {**meta, "usage": res.usage}, revision=rev)
            except completion.Unfinished as exc:
                if self.store.session(self.sid)["revision"] != rev or ev.is_set():
                    return None
                return ("paused", completion.blocked(self.ctx, exc))
            except (Cancelled, LLMError):
                raise
            except Exception as e:
                # 模型服务回了格式不对的内容等意外情况：同样按"模型不可用"暂停，而不是让任务出错
                raise LLMError("模型返回了无法处理的内容：%s: %s" % (type(e).__name__, e), "bad_response")
        except Cancelled:
            self._notes()
            return None
        except LLMError as e:
            self._notes()
            if e.kind == "no_vision":
                return self._tell(rev, str(e))
            self.rt.emit(self.sid, "error", {"text": str(e)})
            return ("paused", "模型不可用：%s" % e)
        finally:
            with self.rt.cv:
                lv.unregister_model(ev)
        self._notes()
        # 判断"要求变了没有"和写入回复放在同一把锁里，避免和用户插话交错
        with self.rt.cv:
            s = self.store.session(self.sid)
            if lv.pause or lv.cancel or s["revision"] != rev:
                return None              # 用户改了要求：这次回复作废
            if self.sub and self._parent_changed():
                return None
            if not (res.content or "").strip() and not res.tool_calls:
                self.counters.failures += 1
                if self.counters.failures >= self.failure_limits()[1]:
                    self.rt.emit(self.sid, "error", {"text": "模型连续返回空回复"})
                    return ("paused", "连续失败")
                return None
            proposed = reading.expand_reads(res.tool_calls, "arguments", self.rt, sid=self.sid)
            for c in proposed:
                if isinstance(c, dict) and isinstance(c.get("arguments"), dict):
                    c["arguments"] = toolfix(c.get("name"), c["arguments"])
            calls = self._unique_ids(proposed, self.store.events(self.sid, types=("assistant_message",)))
            self.rt.emit(self.sid, "assistant_message",
                         {"content": res.content or "", "tool_calls": calls, "usage": res.usage, "endpoint": res.endpoint,
                          **({"route": res.route} if getattr(res, "route", None) else {}),
                          **(meta if meta and "reason" not in meta else {})},
                         revision=rev)
            self.counters.steps += 1
        return None

    def _notes(self):
        """模型客户端留下的话（换了模型、发现某个模型看不了图）：发成 notice。"""
        take = getattr(self.llm, "take_note", None)
        note = take() if callable(take) else None
        if note:
            self.notice(note)

    def _tell(self, rev, text):
        """程序自己能判断的事（需要看图而没有模型能看）：不发请求，直接用原话告诉用户（docs/操控电脑.md 1.3、7.3）。"""
        from . import capability, filecontext
        request = filecontext.employee_request(self.store, self.sid, self.store.last_seq() + 1)
        if request and request.get("files") not in (None, "", "[]"):
            fb = "附件中的原图尚未全部核实。请切换到能读图的服务后重新核对。"
        else:
            fb = capability.FALLBACK.get("image_input", "")
        with self.rt.cv:
            if self.store.session(self.sid)["revision"] != rev:
                return None
            self.rt.emit(self.sid, "assistant_message", {"content": text + fb, "tool_calls": [], "usage": {},
                                                        "endpoint": "", "local_reply": True},
                         revision=rev)
        return None

    def _unique_ids(self, calls, events):
        """调用 id 在一个任务里必须唯一（动作按 call_id 查找）。模型或假模型重启后可能给出重复 id，这里改掉。"""
        seen = set()
        for e in events:
            if e["type"] == "assistant_message":
                seen |= {c["id"] for c in e["payload"].get("tool_calls") or []}
        out = []
        for c in calls:
            c = dict(c)
            if not c.get("id") or c["id"] in seen or str(c["id"]).startswith("ptc_"):
                c["id"] = new_id("call_")
            seen.add(c["id"])
            out.append(c)
        return out

    def build(self, events, cancel, *, overflow=False):
        """组装消息；超出预算时先压缩再组装。预算按这一次实际会用的端点算（docs/操控电脑.md 7.3）。
        需要看图而没有任何端点能看：最新一条用户发言带图时抛 LLMError(no_vision)，更早的图换成文字。"""
        fixed = context.estimate([{"role": "system", "content": self.system}]) + context.estimate_tools(self.specs)
        msgs = self._vision_filter(context.project(events, view_ctx=self.ctx))
        system = [{"role": "system", "content": self.system}]
        plan = getattr(self.llm, "plan", None)
        ep = plan(system + msgs, self.specs or None) if callable(plan) else None
        budget = context.input_budget(self.cfg, ep, self.rt)
        # 版本 26：用户在运行中打了 /compact——不等装满，这一次问模型之前就整理（只留手上这一步）
        # 这时还没有可压的（比如这一轮刚开始、只有用户的一句话）：请求留着，下一次问模型之前或这一轮结束后再做
        want = None if self.sub else self.rt.compact_wanted(self.sid)
        if want is not None and not context.compressible(events):
            want = None
        if want is not None:
            self.rt.compact_begin(self.sid)
            done = False
            try:
                done = context.compress(self.rt, self.sid, self.llm, budget - fixed, cancel,
                                        focus=want.get("focus"), force="tail") is not None
            except BaseException:
                self.rt.compact_finish(self.sid, False, cancelled=True)
                raise
            self.rt.compact_finish(self.sid, done)
            if done:
                msgs = self._vision_filter(context.project(self.store.events(self.sid), view_ctx=self.ctx))
        elif (overflow or fixed + context.estimate(msgs, ep) > budget
              or context.reported_floor(self.store, self.sid, ep, msgs) > budget):
            # 服务端已拒绝这份历史。密集编号的实际 token 数可能仍远高于本地估值，
            # 即使新预算大于估值，也要按安全切点整理后再试。
            room = budget - fixed
            if overflow or (len(msgs) >= 3 and msgs[-1].get("role") == msgs[-2].get("role") == "tool"):
                # 上次批读的实测输入已经触发整理，不能再按偏小的本地估值只压缩用户原话。
                room = max(800, min(room, context.estimate(msgs, ep)))
            if context.compress(self.rt, self.sid, self.llm, room, cancel, ep=ep) is not None:
                msgs = self._vision_filter(context.project(self.store.events(self.sid), view_ctx=self.ctx))
        return system + msgs

    def _vision_filter(self, msgs):
        """图片只在需要时让模型看（docs/操控电脑.md 7.3）：
        - 最新一条用户消息（含截图）带图：要能看图；没有任何端点能看 → 抛 LLMError(no_vision)；
        - 只有更早的消息带图：这次要用的端点看得了就留着，看不了就换成文字（平时还是排在前面的模型在做）。"""
        from . import capability
        if not capability.has_images(msgs):
            return msgs
        caps = capability.get(self.rt)
        if capability.last_user_has_images(msgs):
            order, why = caps.candidates(need_vision=True)
            if not order:
                last = next(m for m in reversed(msgs) if m.get("role") == "user")
                if not self.rt.cfg.get("model", "local_ocr", default=True) or not capability.inline_allowed(last["content"]):
                    raise LLMError(capability.NO_OCR_NOTE, "no_vision")
                got = capability.read_images(msgs)      # 版本 33：模型看不了图 → 本机文字识别把图里的字读出来，接着做
                if got is None:
                    raise LLMError(why, "no_vision")
                return got
            return msgs
        order, _ = caps.candidates(need_tools=bool(self.specs), sticky=getattr(self.llm, "sticky", 0) or 0)
        eps = caps.endpoints()
        if order and order[0] < len(eps) and caps.qualifies(eps[order[0]], order[0], vision=True):
            return msgs
        return capability.strip_images(msgs, "[图片已省略]")

    # ---- 处理一个工具调用 ----
    def handle_call(self, s, amsg, pend):
        rt, store, sid = self.rt, self.store, self.sid
        call = pend[0]
        # 1. 用户改了要求：这条回复里还没执行的调用全部作废
        if (amsg["revision"] or 0) < s["revision"]:
            for c in pend:
                a = action_for(store, sid, c["id"])
                if a and a["state"] not in TERMINAL:
                    store.set_action(a["id"], "voided")
                    store.audit(sid, a, "作废", "用户更改了要求")
                write_result(rt, sid, c, False, VOID_TEXT, a["id"] if a else None)
            return None
        handled, status = toolbatch.run(self, pend, amsg["revision"] or 0)
        if handled:
            return status
        # 2. 账本里已有这个调用的动作：多半是重启后接着做
        a = action_for(store, sid, call["id"])
        if a:
            from . import delegation
            if a["state"] == "running":
                from .tools.office_checkpoint import reconcile
                a = reconcile(self.ctx, a, call)
            st = a["state"]
            if st == "running" and (a["tool"] in REENTRANT or toolflow.can_reenter(self, a, call)
                                    or toolbatch.interrupted_read(self, a, call)):
                store.set_action(a["id"], "approved")
                return self.execute(store.action(a["id"]), call, "恢复后继续")
            if st in ("running", "unknown"):
                if st == "running":
                    store.set_action(a["id"], "unknown")
                    store.audit(sid, a, "恢复", "结果未知")
                write_result(rt, sid, call, False, UNKNOWN_TEXT, a["id"])
                return self.after(False)
            if st in ("done", "failed"):
                r = a["result"] or {}
                write_result(rt, sid, call, r.get("ok", st == "done"), toolflow.restored_text(r), a["id"], truncated=r.get("truncated"),
                             extra=r.get("extra"))
                return None
            if st == "denied":
                write_result(rt, sid, call, False, denied_text(a.get("risk")) if self._was_user_denied(a) else DISABLED_TEXT, a["id"])
                return None
            if st == "voided":
                write_result(rt, sid, call, False, VOID_TEXT, a["id"])
                return None
            if st == "awaiting":
                return self.wait_approval(a, call)
            if st == "approved":
                return self.execute(a, call, "用户批准")
            # proposed：上次在登记后、判定前中断，按新调用继续
        # 3. 校验
        tool = self.tools.get(call.get("name"))
        args = call.get("arguments")
        err = toolflow.input_issue(self, call)
        if err:
            self.reject(call, err, amsg["revision"])
            return self.after(False)
        # 没带的工具：存在、模式和开关都允许 → 加载它所在的组，照常执行（docs/借鉴开源项目.md 3.4）
        self._touch(tool.name)
        # 重复调用检测（3.8）：同一个调用、同样的结果连续出现，这一次不执行
        n = self.guard.check(tool.name, args)
        if n:
            return self._blocked(call, tool.name, args, n)
        # 4. 定风险、判定
        try:
            risk = tool.risk_of(self.ctx, args)
        except Exception:
            risk = "overwrite"
        # 资料库只读（docs/两种模式.md 2.1）：写工具指向资料库里的路径，不问用户，直接拒绝
        from . import kb as kbm
        ro = kbm.write_violation(self.ctx, tool.name, args, risk)
        if ro:
            write_result(rt, sid, call, False, toolflow.Issue(ro, "scope_denied"))
            return self.after(False)
        setting = store.tool_setting(tool.name)
        mode = policy.mode_of(self.cfg)
        if self.sub:
            decision = policy.sub_decide(risk, mode, setting)        # 子代理不能问人：主对话要先问的，它不做（版本 31）
        else:
            decision = policy.decide(risk, mode, setting, wanted=self.wanted(tool, args, risk))
        if decision == "refuse" and not self.sub:
            # 全放行不弹卡（版本 39，agent/autonomy.py）：用户没要的删除、改原件、提交、存技能，不做，把原因告诉模型
            from . import autonomy
            self.reject(call, toolflow.Issue(autonomy.refuse_text(risk, tool.name), "not_requested"), amsg["revision"])
            return self.after(False)
        # 钩子（docs/钩子.md）：工具执行之前、批准之前。能拦下，或者要求先问用户；不能放宽
        hk = hooks.pre_tool(self.ctx, tool, args, risk, call.get("id")) if decision not in ("deny", "refuse") else None
        if hk and hk["decision"] == "deny":
            self.reject(call, toolflow.Issue(hk["text"], "hook_denied"), amsg["revision"])
            return self.after(False)
        hook_ask = bool(hk and hk["decision"] == "ask")
        if self.sub and (decision == "refuse" or hook_ask):
            self.reject(call, toolflow.Issue(policy.sub_refuse_text(risk), "scope_denied"), amsg["revision"])
            return self.after(False)
        if hook_ask and decision == "allow":
            decision = "ask"
        if a is None:
            a = store.add_action(sid, s["revision"], call["id"], tool.name, args, risk)
        if decision == "deny":
            store.set_action(a["id"], "denied", {"by": "setting"})
            store.audit(sid, a, "已禁用", "未执行")
            write_result(rt, sid, call, False, DISABLED_TEXT, a["id"])
            return None
        if decision == "ask":
            req = {"action_id": a["id"], "call_id": call["id"], "tool": tool.name, "args": args, "risk": risk}
            if call.get("parent_action_id"):
                req["parent_action_id"] = call["parent_action_id"]
            if hook_ask:
                req["hook"] = {"name": hk["hook"], "reason": hk["reason"]}      # 批准卡片上写明是哪条钩子要求先问
            display = with_display(req, tool, self.ctx, args)
            with rt.cv:
                if rt.action_disabled(a):
                    write_result(rt, sid, call, False, DISABLED_TEXT, a["id"])
                    return None
                store.set_action(a["id"], "awaiting")
                rt.emit(sid, "approval_requested", display)
            return self.wait_approval(store.action(a["id"]), call)
        store.set_action(a["id"], "approved")
        if risk == "original" and not self.sub:
            # 全放行、用户明说要直接改原件：不弹卡，但和批准卡一样记下这一刻原件的指纹，动手前照样核对
            from .tools.fs import original_snapshot
            rt.emit(sid, "auto_grant", {"action_id": a["id"], "call_id": call["id"], "tool": tool.name, "risk": risk,
                                        "original_snapshot": original_snapshot(self.ctx, tool.name, args)})
        return self.execute(store.action(a["id"]), call, "自动放行")

    def wanted(self, tool, args, risk):
        """全放行下"用户要了才做"的那几种：用户这一轮要没要。别的方式、别的级别不用算（返回 None）。"""
        mode = policy.mode_of(self.cfg)
        if self.sub or risk not in policy.FULL_WANTED or mode != "full" or risk in mode.confirm:
            return None
        from . import autonomy
        return autonomy.wanted(self.ctx, tool.name, args, risk)

    def _touch(self, name):
        """不按需加载时只记"用过的组"（之后打开按需加载也照样带着）；子代理不记。"""
        if name != "tool_load" and not self.sub:
            self.toolset.ensure(name)

    def reject(self, call, message, revision):
        from .readledger import reject_read
        a = reject_read(self.store, self.sid, revision or 0, call, message)
        write_result(self.rt, self.sid, call, False, message, a["id"] if a else None)

    def _blocked(self, call, name, args, n):
        """拦下重复的调用：给模型一条结果，记 loop_guard 事件。被拦之后又发同样的调用：停下来问用户。"""
        from . import autonomy, toolsets
        again = self.guard.block(call["id"], name, args)
        self.rt.emit(self.sid, "loop_guard", {"tool": name, "count": n, "call_id": call["id"]})
        if again and not self.sub and autonomy.is_full(self.cfg):
            # 全放行不停下来等人点继续（版本 39）：还是不执行，换一句更重的话，算一次失败
            self.reject(call, toolflow.Issue(autonomy.GUARD_AGAIN, "loop_guard"), self.store.session(self.sid)["revision"])
            return self.after(False)
        self.reject(call, toolsets.GUARD_TEXT, self.store.session(self.sid)["revision"])
        if again:
            self.notice(toolsets.GUARD_STOP_TEXT)
            return ("paused", toolsets.GUARD_REASON)
        return None

    def _was_user_denied(self, a):
        return not (isinstance(a.get("result"), dict) and a["result"].get("by") == "setting")

    def wait_approval(self, a, call):
        """等用户批准。批准 → 执行；拒绝 → 告诉模型；改要求、取消 → 回循环开头；暂停 → 线程结束，动作保持等待。"""
        rt, store = self.rt, self.store
        self.set_status("waiting_approval")
        t0 = time.time()
        try:
            with rt.cv:
                while True:
                    if rt.closing:
                        raise Shutdown()
                    lv = self.live()
                    cur = store.action(a["id"])
                    s = store.session(self.sid)
                    if lv.cancel:
                        return None
                    if cur["state"] == "approved" and cur["revision"] == s["revision"]:
                        break
                    if cur["state"] == "denied":
                        break
                    if cur["state"] != "awaiting" or s["revision"] != cur["revision"]:
                        return None
                    if lv.pause:
                        return ("paused", "用户暂停")
                    rt.cv.wait(30)
        finally:
            self.counters.waited += time.time() - t0
        if cur["state"] == "denied":
            by_user = self._was_user_denied(cur)
            if by_user:
                store.audit(self.sid, cur, "用户拒绝", "未执行")
            self.set_status("running")
            write_result(rt, self.sid, call, False, denied_text(cur.get("risk")) if by_user else DISABLED_TEXT, cur["id"])
            return None
        self.set_status("running")
        return self.execute(cur, call, "用户批准")

    def execute(self, a, call, decision):
        rt, store, sid = self.rt, self.store, self.sid
        s = store.session(sid)
        # 批准绑定具体内容：状态、修订号、参数摘要都要对得上
        if a["state"] != "approved" or a["revision"] != s["revision"]:
            store.set_action(a["id"], "voided")
            store.audit(sid, a, decision, "作废")
            return None
        if a["digest"] != digest_of(a["tool"], a["args"], a["revision"]) or a["tool"] != call.get("name") or a["args"] != call.get("arguments"):
            store.set_action(a["id"], "voided")
            store.audit(sid, a, decision, "作废：批准内容不一致")
            write_result(rt, sid, call, False, MISMATCH_TEXT, a["id"])
            return None
        tool = self.tools.get(a["tool"])
        if tool is None:
            if rt.action_disabled(a):
                write_result(rt, sid, call, False, DISABLED_TEXT, a["id"])
                return None
            store.set_action(a["id"], "failed", {"ok": False, "content": "这个工具现在不可用"})
            write_result(rt, sid, call, False, "这个工具现在不可用", a["id"])
            return self.after(False)
        args = a["args"]
        # 批准之后、动手之前情况变了（版本 31）：这一步现在的级别和批准时不一样，而且现在这一级是要先问的 → 不做
        if not self.sub:
            try:
                now = tool.risk_of(self.ctx, args)
            except Exception:
                now = "overwrite"
            if policy.drifted(a["risk"], now, policy.mode_of(self.cfg), store.tool_setting(tool.name)):
                store.set_action(a["id"], "voided")
                store.audit(sid, a, decision, "作废：执行前情况有变")
                write_result(rt, sid, call, False, DRIFT_TEXT, a["id"])
                return self.after(False)
        # 审批、钩子、风险复核都可能耗时。开始执行的分界点必须和员工停止共用一把锁。
        with rt.cv:
            if self._check_flags() or store.session(sid)["revision"] != a["revision"]:
                return None
            start = rt.start_tool_action(a, sub=self.sub, wanted=self.wanted(tool, args, a["risk"]))
            if start != "allow":
                write_result(rt, sid, call, False, DISABLED_TEXT if start == "deny" else DRIFT_TEXT, a["id"])
                return None
        started = {"action_id": a["id"], "call_id": call["id"], "tool": a["tool"], "args": args}
        if call.get("parent_action_id"):
            started["parent_action_id"] = call["parent_action_id"]
        rt.emit(sid, "tool_started", with_display(started, tool, self.ctx, args))
        self.ctx.call_id, self.ctx.action_id = call["id"], a["id"]
        from . import delegation
        image = None
        extra = None
        try:
            from . import cancellation
            result = cancellation.invoke(tool.handler, self.ctx, args, tool=tool)
            image = getattr(result, "images", None) or getattr(result, "image", None)
            extra = getattr(result, "extra", None)
            text = to_text(result, 1 << 60)[0]
            ok = True
        except delegation.Deferred as e:
            store.set_action(a["id"], "approved")
            self.notice(str(e))
            return ("paused", "有分组待继续")
        except Interrupt as e:
            if e.kind == "pause" or (e.kind == "stale" and not self.sub):
                store.set_action(a["id"], "approved")   # 等人的工具没有副作用，恢复后重新进入
            return None
        except Shutdown:
            raise
        except Exception as e:
            if stop := toolflow.interrupted_child_read(self, a, e):
                if stop == "shutdown":
                    raise Shutdown() from None
                raise Interrupt(stop) from None
            ok, text = False, toolflow.failure(e)
        finally:
            self.ctx.call_id = self.ctx.action_id = None
        return toolflow.commit(self, a, call, decision, ok, text, image=image, extra=extra)[1]

    def after(self, ok):
        """记连续失败次数，到上限就停下来问人。"""
        if ok:
            self.counters.failures = 0
            return None
        self.counters.failures += 1
        soft, hard = self.failure_limits()
        if self.counters.failures >= hard:
            self.notice("连续 %d 次操作没有成功，先停下来。看一下错误，需要的话点继续。" % self.counters.failures)
            return ("paused", "连续失败")
        if self.counters.failures == soft:
            from . import autonomy
            self.notice(autonomy.FAILURE_NOTICE % self.counters.failures)
        return None

    def failure_limits(self):
        """(提醒, 停下)。全放行下到了次数先提醒模型换办法，3 倍才停（版本 39，agent/autonomy.py）；子代理和别的方式照旧。"""
        from . import autonomy
        base = self.budget("max_failures") or 4
        return (base, base) if self.sub else autonomy.failure_limits(self.cfg, base)

    # ---- 向用户提问 ----
    def ask(self, question, options):
        rt, store, sid = self.rt, self.store, self.sid
        call_id = self.ctx.call_id
        evs = store.events(sid, types=("question", "answer"))
        for e in reversed(evs):
            if e["type"] == "answer" and e["payload"].get("call_id") == call_id:
                return e["payload"].get("text") or ""
        if not any(e["type"] == "question" and e["payload"].get("call_id") == call_id for e in evs):
            rt.emit(sid, "question", {"call_id": call_id, "question": question, "options": list(options or [])})
        self.set_status("waiting_input")
        t0 = time.time()
        try:
            with rt.cv:
                while True:
                    if rt.closing:
                        raise Shutdown()
                    lv = self.live()
                    if lv.cancel:
                        raise Interrupt("cancel")
                    if lv.pause:
                        raise Interrupt("pause")
                    for e in reversed(store.events(sid, types=("answer",))):
                        if e["payload"].get("call_id") == call_id:
                            self.set_status("running")
                            return e["payload"].get("text") or ""
                    rt.cv.wait(30)
        finally:
            self.counters.waited += time.time() - t0
