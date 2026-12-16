"""中间件：我们自己的一层（KernelMiddleware）加官方中间件，组装成 create_agent 的 middleware 列表。

执行顺序（官方文档 middleware/custom）：before_* 按列表顺序；wrap_model_call 第一个包住后面所有的；
after_model 倒序。所以 KernelMiddleware 放第一个：它最外层包住模型调用（负责打断和记账），
它的 after_model 最后执行（批准中间件先判批准，再轮到它处理提问）。"""
from __future__ import annotations

from langchain.agents.middleware import (AgentMiddleware, HumanInTheLoopMiddleware, SummarizationMiddleware,
                                         TodoListMiddleware, ModelFallbackMiddleware, ModelRetryMiddleware,
                                         ToolRetryMiddleware, ModelCallLimitMiddleware, ToolCallLimitMiddleware)

from .. import context
from .kernel import TODO_TOOL

TODO_PROMPT = ("# 计划清单\n三步以上的任务，先用 write_todos 列出计划；每完成一步就更新一次，每次传完整清单。"
               "同一时间只把一项标成 in_progress。简单的一两步任务不要列计划。")
TODO_DESC = ("写下或更新本任务的计划清单。三步以上的任务先列计划；每完成一步就更新一次（传完整清单）。"
             "每项的状态：pending 未开始，in_progress 正在做，completed 已完成。")
NO_STEP_LIMIT = 10 ** 9        # 步数不限（budgets.max_steps = 0）时给官方的次数中间件的数
SUMMARY_PROMPT = context.COMPRESS_PROMPT + "\n\n<messages>\n{messages}\n</messages>"
APPROVAL_DESC = "这一步需要你批准"


class KernelMiddleware(AgentMiddleware):
    """把 kernel.TaskKernel 挂到 create_agent 上。只有三个钩子，逻辑都在内核里。"""

    def __init__(self, kernel):
        super().__init__()
        self.k = kernel

    def wrap_model_call(self, request, handler):
        return self.k.model_call(request, handler)

    def wrap_tool_call(self, request, handler):
        return self.k.run_tool(request, handler)

    def after_model(self, state, runtime):
        return self.k.after_model(state)


class CancellableModelRetry(ModelRetryMiddleware):
    """保留 LangChain 的异常分类和次数统计。它的同步休眠不能唤醒，退避改在每次重试前等本次调用的事件。"""

    def wrap_model_call(self, request, handler):
        import random
        import time
        from .models import model_cancel
        from ..llm import Cancelled
        from .. import persistent
        ev = model_cancel.get()
        attempt, floor = 0, None

        def invoke(req):
            nonlocal attempt, floor
            if ev is not None and ev.is_set():
                raise Cancelled()
            if attempt:
                delay = persistent.backoff(min(60, 2 ** min(attempt - 1, 6)) * random.uniform(.75, 1.25), floor)
                if ev is None:
                    time.sleep(delay)
                elif ev.wait(delay):
                    raise Cancelled()
            attempt += 1
            try:
                return handler(req)
            except Exception as exc:
                floor = persistent.server_wait(exc)
                raise

        return super().wrap_model_call(request, invoke)


class LedgerSummarization(SummarizationMiddleware):
    """官方的压缩中间件，压缩后在账本里记一条 summary 事件（界面显示"上下文快满了，较早的过程已整理成摘要"）。

    什么时候压、留多少、切在哪儿，用官方的；"给摘要模型看什么"用我们自己的（和旧内核同一套 _transcript）。原因（2026-12-01）：
    官方只把最后 4000 token 给摘要模型，而且要从一条用户发言开始（trim_messages(start_on="human")）。一轮里工具结果很大时
    （网页、长文件），那 4000 token 里没有用户发言，裁完是空的——摘要模型根本没被调用，摘要成了一句固定的
    "Previous conversation was too long to summarize."，用户的问题也跟着没了，模型接下来不知道自己在干什么。"""

    def __init__(self, kernel, limit_chars=4000, **kwargs):
        super().__init__(**kwargs)
        self._k = kernel
        self._limit_chars = int(limit_chars)
        self._kept = []
        self._overflow = False
        self._item_history = None
        self._read_transcript = None
        self._want = None               # 版本 26：用户在运行中打了 /compact（rt.compact_wanted），这一次不看装没装满

    def after_overflow(self, messages):
        """本地估算没触发压缩，但服务已报超限。只准备替换内容，等重试有有效回复再提交。"""
        self._want, self._item_history, self._summary_info = None, None, {}
        self._overflow = True
        try:
            out = super().before_model({"messages": list(messages)}, None)
        finally:
            self._overflow = False
        if out and self._summary_info.get("method") != "retained":
            return out["messages"], self._summary_info
        return None

    def _should_summarize(self, messages, total_tokens):
        self._measured_batch = False
        if self._overflow:
            return True
        self._want = None if self._k.sub else self._k.rt.compact_wanted(self._k.sid)
        if self._want is not None:
            return True
        # 上游也会按实际用量触发，但默认切点仍可能按较小的本地估值给出 0。
        triggered = super()._should_summarize(messages, total_tokens)
        batch = len(messages) >= 3 and messages[-1].type == messages[-2].type == "tool"
        if triggered and not batch:
            return True
        # 在整次请求上核对上轮实测输入和本轮增量。寻找切点时的局部 token 计数不受影响。
        if batch:
            i = len(messages) - 2
            while i and messages[i-1].type == "tool":
                i -= 1
            if not i or len(messages)-i > 64 or any(isinstance(m.content, list) for m in messages):
                return triggered
            tail = messages[i-1:]
        elif len(messages) >= 4 and messages[-1].type == "tool" and messages[-1].name == "read_file":
            tail = messages[-4:]
        elif (len(messages) >= 2 and messages[-1].type == "human" and messages[-2].type == "ai"
              and all(m.type in ("human", "ai") and not getattr(m, "tool_calls", None)
                      and isinstance(m.content, str) for m in messages)):
            tail = messages[-2:]
        else:
            return False
        from .models import to_openai
        k = self._k
        ep = k.rt.caps.front()
        measured = context.reported_floor(k.store, k.sid, ep, to_openai(tail))
        exceeds = measured > 0 and measured > context.input_budget(k.cfg, ep, k.rt)
        self._measured_batch = batch and exceeds
        return triggered or exceeds

    def _determine_cutoff_index(self, messages):
        self._read_transcript = None
        if self._overflow or getattr(self, "_measured_batch", False):
            # 不能沿用建图时的 token 估值。保留最近一段，工具调用与结果必须同进同出。
            return self._find_safe_cutoff(messages, max(1, len(messages) // 3))
        if self._want is not None:
            # 只留手上这一步：官方的 _find_safe_cutoff 会把最后的工具结果和发起它的那条调用留在一起
            return self._find_safe_cutoff(messages, 1)
        if not self._k.sub:
            from .. import itemcheck
            local = itemcheck.history_summary(self._k.rt, self._k.sid)
            if local and (cut := self._item_cutoff(messages, *local)):
                self._item_history = local[1]
                return cut
        cut = super()._determine_cutoff_index(messages)
        if cut and not self._k.sub and 13 <= len(messages) <= 257 and messages[-1].type == "tool":
            k = self._k
            budget = max(800, context.input_budget(k.cfg, None, k.rt) - k.fixed_tokens())
            k._index_results()
            prev, evs = k.as_events(messages)
            if len(evs) + bool(prev) == len(messages):
                chunk = context.contiguous_read_summary(prev, evs, budget, min(self._limit_chars, int(budget * 1.5)))
                if chunk and chunk[0] + bool(prev) > cut:
                    self._read_transcript = chunk[1]
                    return chunk[0] + bool(prev)
        # 只切到上一条摘要时没有新的交接内容。保留它，避免重复请求和多次改写原值。
        if cut == 1 and messages and (getattr(messages[0], "additional_kwargs", None) or {}).get("lc_source") == "summarization":
            return 0
        return cut

    def _item_cutoff(self, messages, seq, payload):
        """旧清单保留当前发言。省去本批副本前，检查图中要保留的调用本身也含有完整原文。"""
        from .. import delegation
        active = payload.get("item_active")
        user_id = "ledger-user-%d" % (payload["upto_seq"] if active else seq)
        for i, original in enumerate(messages):
            if getattr(original, "id", None) != user_id:
                continue
            if not active:
                return i
            if i + 2 >= len(messages) or not isinstance(original.content, str):
                return None
            calls = getattr(messages[i + 1], "tool_calls", None) or []
            if (len(calls) != 1 or calls[0].get("id") != active or calls[0].get("name") != "spawn_agent"
                    or getattr(messages[i + 2], "tool_call_id", None) != active):
                return None
            _, tasks = delegation.item_plan(original.content, self._k.rt.sub_limits())
            if tasks and calls[0].get("args") == {"tasks": tasks}:
                return i + 1
        return None

    def _prompt_with(self, transcript):
        focus = ((self._want or {}).get("focus") or "").strip()
        if focus:           # 用户写了要保留的重点：不走 format（重点里可能有花括号）
            return (context.compress_prompt(focus) + "\n\n<messages>\n" + transcript + "\n</messages>").rstrip()
        return self.summary_prompt.format(messages=transcript).rstrip()

    def _partition_messages(self, conversation_messages, cutoff_index):
        head, kept = super()._partition_messages(conversation_messages, cutoff_index)
        self._kept = list(kept)
        return head, kept

    def _summary_text(self, messages_to_summarize):
        from langgraph.constants import TAG_NOSTREAM
        from .. import handoff
        from ..llm import LLMError
        from ..netcancel import summary_text
        from .models import model_cancel, summary_reply, summary_target
        from ..persistent import _transient
        ev = model_cancel.get()
        k = self._k
        budget = max(800, context.input_budget(k.cfg, None, k.rt) - k.fixed_tokens())
        chars = min(self._limit_chars, max(4000, int(budget * 1.5)))

        def finish(value):
            from .kernel import SUMMARY_HEAD
            return context.fit_summary(
                value, self._summary_info, before=k.count_tokens(messages_to_summarize),
                count=len(messages_to_summarize), prefix=SUMMARY_HEAD + "\n\n",
                finalize=lambda s: k.pin_request(s, messages_to_summarize, self._kept),
                fallback=lambda: k.fallback_summary(messages_to_summarize), automatic=self._want is None)

        if k.sub and k.ctx.read_scope and self._want is None:
            from .. import scanread
            local = scanread.checkpoint(*k.as_events(messages_to_summarize), budget)
            if local:
                self._summary_info = {"method": "page_ledger", "attempts": 0}
                return finish(local)

        attempted, unavailable, limits = set(), set(), []

        def ask(reduced, limit):
            transcript = (self._read_transcript if self._read_transcript and not reduced
                          else k.summary_transcript(messages_to_summarize, chars, reduced=reduced))
            prompt = self._prompt_with(transcript) + ("\n" + handoff.BRIEF if reduced else "")
            model, limit, target = summary_target(k, self.model, context.estimate_text(prompt), limit, unavailable)
            limits.append(limit)
            if target is not None:
                attempted.add(target)

            def invoke(value):
                config = {"tags": [TAG_NOSTREAM], "metadata": {"lc_source": "summarization"}}
                return summary_reply(model.invoke(value, config=config, max_tokens=limit))

            try:
                return summary_text(invoke, prompt, ev)
            except Exception as exc:
                if target is not None and _transient(exc):
                    unavailable.add(target)
                if k.overflow_of(exc):
                    raise LLMError("摘要输入超过窗口", "context") from exc
                raise

        def can_switch():
            from .. import capability, egress, modelprotocol
            return bool(attempted) and any(
                capability.ep_key(ep) not in unavailable and egress.current_endpoint(ep, k.cfg)
                and not modelprotocol.deferred(k.cfg, ep) for ep in k.cfg.get("endpoints") or [] if isinstance(ep, dict))

        text, self._summary_info = handoff.generate(
            ask, budget=budget, output=context.summary_capacity(k.rt),
            cancel=ev, retries=k.cfg.get("model", "retries", default=2),
            can_switch=can_switch)
        if limits:
            self._summary_info["output_limit"] = limits[-1]
        if len(attempted) > 1:
            self._summary_info["endpoints_used"] = len(attempted)
        return finish(text)

    def _create_summary(self, messages_to_summarize):
        if self._item_history:
            self._k._summary_upto = self._item_history["upto_seq"]
            return self._item_history["text"]
        # 摘要发生在主推理之前，也必须能由同一方块停止。只把信号绑定到这一次调用。
        from ..cancellation import ModelCancel
        from .kernel import Abort
        from .models import model_cancel
        k, ev = self._k, ModelCancel()
        with k.rt.cv:
            k.check_flags()
            lv = k.live()
            lv.register_model(ev, k.sub)
        token = model_cancel.set(ev)
        try:
            if self._want is not None:
                k.rt.compact_begin(k.sid)
            with context.automatic_progress(k.rt, k.sid, self._want is None and not k.sub):
                return self._summary_text(messages_to_summarize) or ""
        finally:
            model_cancel.reset(token)
            with k.rt.cv:
                lv.unregister_model(ev)
                if ev.is_set():
                    # 中间件可能把断流转成了本地兜底摘要。中断时丢弃整次结果。
                    k.check_flags()
                    raise Abort("restart")

    def before_model(self, state, runtime):
        self._want = None
        self._item_history = None
        self._summary_info = {}
        try:
            out = super().before_model(state, runtime)
        except BaseException:
            if self._want is not None:
                self._k.rt.compact_finish(self._k.sid, False, cancelled=True)
            raise
        want, self._want = self._want, None
        if self._summary_info.get("method") == "retained":
            # 丢弃上游构造的替换消息，保留当前检查点和可见原话。
            self._k.rt.emit(self._k.sid, "summary_skipped", self._summary_info)
            return None
        did = bool(out and isinstance(out, dict))
        if did:
            try:
                self._k.on_summary(out.get("messages") or [], manual=want is not None, focus=(want or {}).get("focus"),
                                   item_history=self._item_history, info=self._summary_info)
            except Exception as e:      # 记账失败不影响压缩本身
                print("[lg] 记录摘要事件失败：%s" % e, flush=True)
        if want is not None and did:
            self._k.rt.compact_finish(self._k.sid, True)
        # 没压成（这时还没有可压的，比如这一轮刚开始）：请求留着，下一次问模型之前或这一轮结束后再做
        return out


def _with_failure(cls, **kw):
    """on_failure 的取值：新版本叫 "error"，老版本叫 "raise"（官方文档注明前者是后者的新名字）。"""
    try:
        return cls(on_failure="error", **kw)
    except (ValueError, TypeError):
        return cls(on_failure="raise", **kw)


def build(kernel, main_model, fallbacks, summary_model):
    cfg = kernel.cfg
    sub = kernel.sub
    mw = [KernelMiddleware(kernel)]
    if not sub:
        # 批准：官方 HumanInTheLoopMiddleware + when 条件（langchain>=1.3.3）。
        # 同一个工具要不要问取决于参数和现场（新建/覆盖）、批准模式、每个工具的设置，见 kernel.gate。
        interrupt_on = {name: {"allowed_decisions": ["approve", "reject"], "when": kernel.gate_request,
                               "description": APPROVAL_DESC} for name in kernel.tools}
        if interrupt_on:
            mw.append(HumanInTheLoopMiddleware(interrupt_on=interrupt_on, description_prefix=APPROVAL_DESC))
        mw.append(TodoListMiddleware(system_prompt=TODO_PROMPT, tool_description=TODO_DESC))
    # 压缩：按 32K 窗口算。输入预算 = 窗口 - 最大输出 - 1024，再扣掉系统提示和工具定义（中间件只数消息）
    # 工具按需加载时只扣这时带上的工具；中途又加载的那部分由 kernel.summary_tokens 加进计数（docs/借鉴开源项目.md 3.7）
    fixed = kernel.fixed_tokens()
    kernel._fixed_at_build = fixed
    # 版本 22：窗口按实际识别到的算（探测到的、报错里学到的），不再只看设置里的数。
    # 触发线是构造参数，建图以后窗口又变小了（服务端报"装不下"）的差额由 kernel.summary_tokens 加进计数
    kernel._budget_at_build = context.input_budget(cfg, None, kernel.rt)
    budget = kernel._budget_at_build - fixed
    budget = max(budget, 800)
    # 给摘要模型看的过程最多这么多字：和旧内核一样（agent/context.py 的 compress）
    summary = LedgerSummarization(kernel, limit_chars=max(4000, int(budget * 1.5)), model=summary_model,
                                  trigger=("tokens", int(budget)), keep=("tokens", int(budget * 0.4)),
                                  token_counter=kernel.summary_tokens, summary_prompt=SUMMARY_PROMPT)
    kernel.overflow_summary = summary.after_overflow
    mw.append(summary)
    if fallbacks:
        mw.append(ModelFallbackMiddleware(*fallbacks))
    retries = cfg.get("model", "retries", default=2)
    if retries and int(retries) > 0:
        from .. import persistent
        retry = _with_failure(CancellableModelRetry, max_retries=int(retries), initial_delay=0, backoff_factor=0)
        original = retry.retry_on

        def short_retry(exc):
            if (persistent.server_wait(exc) or 0) > persistent.SHORT_WAIT:
                return False
            return original(exc) if callable(original) else isinstance(exc, original)

        retry.retry_on = short_retry
        mw.append(retry)
    if sub:
        steps = int(context.limit_of(kernel.budget("sub_agent_steps")))
    else:
        # 版本 33：默认不限（0）。设了上限时，深入研究的那一轮翻倍（docs/两种模式.md 9.4）。图在每次任务线程起来时建，
        # 所以按建图时账本里最后一条用户发言算（线程还在跑时插进来的 deep 发言要等下一次起线程才生效）
        steps = context.step_limit(kernel.budget("max_steps"), context.turn_is_deep(kernel.store.events(kernel.sid)))
    steps = steps or NO_STEP_LIMIT          # 官方的次数中间件要一个数：不限时给一个到不了的数
    mw.append(ModelCallLimitMiddleware(run_limit=int(steps), exit_behavior="error"))
    tool_cap = kernel.budget("max_tool_calls") or int(steps) * 8
    mw.append(ToolCallLimitMiddleware(run_limit=int(tool_cap), exit_behavior="error"))
    # 工具重试只给只读工具，而且只重试超时、连接这类临时错误：有副作用的工具重做就是"结果未知时重做"
    ro = [n for n, t in kernel.tools.items() if t.risk == "read" and n != "spawn_agent"]
    tool_retries = kernel.budget("tool_retries", 1)
    if ro and tool_retries and int(tool_retries) > 0:
        mw.append(_with_failure(ToolRetryMiddleware, max_retries=int(tool_retries), tools=ro,
                                retry_on=(TimeoutError, ConnectionError), initial_delay=0.5))
    return mw


__all__ = ["build", "KernelMiddleware", "LedgerSummarization", "TODO_TOOL"]
