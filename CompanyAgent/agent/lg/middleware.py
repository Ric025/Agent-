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


EMPTY_SUMMARIES = ("Previous conversation was too long to summarize.", "No previous conversation history.")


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
        self._want = None               # 版本 26：用户在运行中打了 /compact（rt.compact_wanted），这一次不看装没装满

    def _should_summarize(self, messages, total_tokens):
        self._want = None if self._k.sub else self._k.rt.compact_wanted(self._k.sid)
        if self._want is not None:
            return True
        return super()._should_summarize(messages, total_tokens)

    def _determine_cutoff_index(self, messages):
        if self._want is not None:
            # 只留手上这一步：官方的 _find_safe_cutoff 会把最后的工具结果和发起它的那条调用留在一起
            return self._find_safe_cutoff(messages, 1)
        return super()._determine_cutoff_index(messages)

    def _trim_messages_for_summary(self, messages):
        return messages                 # 不用官方的裁法；多长由 _format_summary_prompt 里的字数上限管

    def _prompt_with(self, transcript):
        focus = ((self._want or {}).get("focus") or "").strip()
        if focus:           # 用户写了要保留的重点：不走 format（重点里可能有花括号）
            return (context.compress_prompt(focus) + "\n\n<messages>\n" + transcript + "\n</messages>").rstrip()
        return self.summary_prompt.format(messages=transcript).rstrip()

    def _format_summary_prompt(self, messages):
        # 用户：… / 助手：… / 助手调用工具 …：… / 工具结果（…）：…（每条结果最多 1200 字）；超了留开头三分之一和结尾
        return self._prompt_with(self._k.summary_transcript(messages, self._limit_chars))

    def _overflow_retry_prompt(self, messages):
        return self._prompt_with(self._k.summary_transcript(messages, max(2000, self._limit_chars // 2)))

    def _partition_messages(self, conversation_messages, cutoff_index):
        head, kept = super()._partition_messages(conversation_messages, cutoff_index)
        self._kept = list(kept)
        return head, kept

    def _summary_text(self, messages_to_summarize):
        from ..llm import Cancelled
        text = ""
        try:
            text = (super()._create_summary(messages_to_summarize) or "").strip()
        except Cancelled:
            raise
        except Exception as e:          # 摘要模型出错：不让整个任务停在这儿，用列清单的办法兜底
            print("[lg] 摘要模型没有写出摘要，改用清单：%s: %s" % (type(e).__name__, str(e)[:200]), flush=True)
        if not text or text in EMPTY_SUMMARIES:
            text = self._k.fallback_summary(messages_to_summarize)
        return self._k.pin_request(text, messages_to_summarize, self._kept)

    def _create_summary(self, messages_to_summarize):
        if self._want is not None:
            self._k.rt.compact_begin(self._k.sid)      # 界面这时显示"正在整理上下文"
        return self._summary_text(messages_to_summarize)

    def before_model(self, state, runtime):
        self._want = None
        try:
            out = super().before_model(state, runtime)
        except BaseException:
            if self._want is not None:
                self._k.rt.compact_finish(self._k.sid, False, cancelled=True)
            raise
        want, self._want = self._want, None
        did = bool(out and isinstance(out, dict))
        if did:
            try:
                self._k.on_summary(out.get("messages") or [], manual=want is not None, focus=(want or {}).get("focus"))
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
    mw.append(LedgerSummarization(kernel, limit_chars=max(4000, int(budget * 1.5)), model=summary_model,
                                  trigger=("tokens", int(budget)), keep=("tokens", int(budget * 0.4)),
                                  token_counter=kernel.summary_tokens, summary_prompt=SUMMARY_PROMPT))
    if fallbacks:
        mw.append(ModelFallbackMiddleware(*fallbacks))
    retries = cfg.get("model", "retries", default=2)
    if retries and int(retries) > 0:
        mw.append(_with_failure(ModelRetryMiddleware, max_retries=int(retries), initial_delay=1.0, backoff_factor=2.0))
    if sub:
        steps = int(context.limit_of(kernel.budget("sub_agent_steps")) or 10)       # 子代理一直有上限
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
