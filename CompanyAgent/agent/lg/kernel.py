"""一个任务一次运行的"内核"：给 create_agent 的中间件调用。

LangGraph 负责流程（问模型 → 批准 → 执行工具 → 再问模型）和检查点；这里负责框架不管的业务部分：
  - 批准判定（gate）：按"新建、覆盖、删除"动态分级，结果记在账本上，恢复时重算得到同样的答案；
  - 执行工具（run_tool）：参数校验、路径守卫、执行前后在 actions 表记账、"结果未知时不重做"、截断长结果、审计；
  - 问模型（call_model）：可被用户插话或暂停打断，丢弃作废的回复，写 assistant_message；
  - 账本事件：界面靠账本里的事件显示，事件类型和载荷与旧内核相同。

账本（events/actions 表）是界面和审计的事实来源；LangGraph 检查点里的消息是给模型看的上下文。两边由这里保持一致。"""
from __future__ import annotations
import contextvars, json, re, threading, time, traceback

from langchain.agents.middleware import ModelResponse

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from .. import context, delegation, filecontext, hooks, policy, reading
from ..loop import OVERFLOW_NOTE
from ..loop import (UNKNOWN_TEXT, VOID_TEXT, DISABLED_TEXT, DENIED_TEXT, denied_text, MISMATCH_TEXT, TERMINAL, Counters,
                    action_for, result_fields, Shutdown, with_display, write_result)
from .. import capability, pageview, scanread
from ..llm import ARGUMENT_ERROR, LLMError, LONGER_REPLY, RETRY_HINTS, check_finish
from ..store import digest_of, new_id
from ..tools import ToolError, available, to_text
from .. import toolbatch, toolflow
from ..tools import fix_args as toolfix
from .models import text_of

TODO_TOOL = "write_todos"          # TodoListMiddleware 的工具名
TODO_LEDGER = "todo_write"         # 账本和界面里沿用旧名字（界面按这个名字把计划步骤藏起来，改用右栏显示）
TODO_STATUS = {"pending": "pending", "in_progress": "doing", "completed": "done"}

STALE_TEXT = "未执行：执行前情况有变（例如文件已经存在），这一步需要先征求用户同意。如果仍要做，请再调用一次。"
NOT_APPROVED_TEXT = "未执行：这个操作没有得到用户批准。"
NO_TOOL_TEXT = "这个工具现在不可用"
SUMMARY_HEAD = "Here is a summary of the conversation to date:"     # SummarizationMiddleware 生成的摘要消息开头


class Abort(Exception):
    """中止这次图的运行。kind：
    pause / cancel / shutdown —— 用户暂停、取消，或程序关闭；
    stale —— 子代理所属的主任务改了要求；
    restart —— 用户插话（或要求变了）：丢掉这次模型回复，带上新消息重新开始；
    stop —— 预算或连续失败，按 status/reason 停下。"""

    def __init__(self, kind, status=None, reason=None):
        super().__init__(kind if not reason else "%s：%s" % (kind, reason))
        self.kind, self.status, self.reason = kind, status, reason


class ModelUnavailable(Exception):
    """模型调用失败（重试和换台之后仍然失败）。任务按"模型不可用"暂停。"""


LIMIT_ERRORS = ("ModelCallLimitExceededError", "ToolCallLimitExceededError", "GraphRecursionError")
SQUEEZE_STUB = "[这一步的结果太长，模型的上下文装不下，没有带上。需要的话换个更小的范围重新取。]"


def describe_model_error(e):
    if isinstance(e, LLMError):
        return str(e)
    # LangChain 也会封装网关错误。按服务返回的状态分类，不把原始错误正文写进暂停提示。
    status = getattr(e, "status_code", None)
    if status in (401, 403):
        return "当前模型服务拒绝访问（HTTP %d），请核对服务授权。" % status
    if status == 429:
        return "模型服务限制了请求频率（HTTP 429），请稍后再试。"
    if status in (408, 425, 500, 502, 503, 504):
        return "模型服务暂时不可用（HTTP %d）" % status
    # 版本 38：下面三种以前直接把英文的异常名丢给用户（"OpenAIConnectionError: Connection error."）。
    # 自己部署的模型最常见的故障就是连不上（没连公司内网、服务没开）和模型名填错，要说人话、说下一步看哪里。
    names = {c.__name__ for c in type(e).__mro__}
    if status == 404:
        # langchain-openai 把所有 404 都包成 ModelNotFoundError，类名不作数：看服务自己怎么说
        if re.search(r"model\b.{0,80}\b(does not exist|not found)|model_not_found", str(e), re.I):
            return "模型服务上没有这个名字的模型（HTTP 404）。请在 设置 → 模型 里核对“模型名”，要和服务上的名字一字不差。"
        return "模型服务的地址不对（HTTP 404）。请在 设置 → 模型 里核对“服务地址”，一般以 /v1 结尾。"
    if names & {"APITimeoutError", "TimeoutException", "ModelTimeoutError"} or isinstance(e, TimeoutError):
        return "模型服务很久没有回应（超时）。可能是服务正忙，也可能是网络不通；稍后点“继续”再试。"
    if names & {"APIConnectionError", "ConnectError", "NetworkError", "ModelConnectionError"} or isinstance(e, ConnectionError):
        return "连不上模型服务。请确认这台电脑连着公司内网（或 VPN），模型服务在运行；地址在 设置 → 模型 里核对。"
    mod = type(e).__module__ or ""
    if mod.startswith(("openai", "httpx", "httpcore", "langchain_openai")):
        return "模型服务出错：%s: %s" % (type(e).__name__, str(e)[:500])
    return "模型返回了无法处理的内容：%s: %s" % (type(e).__name__, str(e)[:500])


class LGCtx:
    """交给工具处理函数的上下文，属性和旧内核的 Ctx 一样。"""

    def __init__(self, k):
        self.kernel = k
        self.runner = k
        self.rt, self.store, self.cfg = k.rt, k.store, k.cfg
        self.sid, self.ws = k.sid, k.ws
        self.root = k.ws["path"]
        self.is_sub = k.sub
        from .. import modes
        self.mode = modes.of_session(k.store, k.sid)      # 对话的模式（docs/两种模式.md 1.3）
        self.call_id = None
        self.action_id = None
        from ..doctext import PDFLayoutCache
        self.pdf_layout_cache = PDFLayoutCache()

    def emit(self, etype, payload):
        return self.rt.emit(self.sid, etype, payload)

    def ask(self, question, options=None):
        """ask_user 的回答已经在图的 after_model 那一步通过 interrupt() 拿到并记在账本里，这里直接取。"""
        for e in reversed(self.store.events(self.sid, types=("answer",))):
            if e["payload"].get("call_id") == self.call_id:
                return e["payload"].get("text") or ""
        raise ToolError("没有拿到用户的回答，请重新提问。")


class TaskKernel:
    def __init__(self, host, sid, sub=False, ctl=None, counters=None):
        self.host, self.rt = host, host.rt
        self.store, self.cfg = self.rt.store, self.rt.cfg
        self.sid, self.sub = sid, sub
        self.ctl = ctl or sid            # 暂停、取消标志看哪个任务（子代理跟随主任务）
        s = self.store.session(sid)
        self.legacy_fed = int(((s or {}).get("meta") or {}).get("lg_fed") or 0)
        self.fed = self.legacy_fed  # 当次 invoke 的输入序号；Runner.step 从检查点恢复
        self.ws = self.store.workspace(s["workspace_id"]) if s else None
        if not self.ws:
            raise RuntimeError("任务所在的工作区不存在了")
        self.counters = counters if counters is not None else Counters()
        self.parent_rev = None
        if sub and s.get("parent_id"):
            p = self.store.session(s["parent_id"])
            self.parent_rev = p["revision"] if p else None
        self.ctx = LGCtx(self)
        self.ctx.read_scope = tuple(s["meta"].get("auto_files") or ()) if sub else ()
        self.ctx.text_only = bool(sub and s["meta"].get("auto_items"))
        # 系统提示在一次运行中保持不变。计划改由 TodoListMiddleware 的 write_todos 提供。
        # 工具按需加载（docs/借鉴开源项目.md 3.7）：self.tools 是这次能用的全部工具，全部登记给工具节点；
        # 每次调模型时在 wrap_model_call 里按 self.toolset 过滤给模型看的那些（官方工具挑选中间件的做法）
        self.tools = {}
        for t in available(self.ctx, sub):
            if t.name == TODO_LEDGER:
                continue
            self.tools.setdefault(t.name, t)
        from .. import toolsets
        self.toolset = toolsets.Toolset(self.rt, sid, self.ctx.mode, list(self.tools.values()), sub=sub)
        if self.toolset.lazy:
            self.tools[toolsets.TOOL_LOAD] = self.toolset.load_tool()
        self.guard = toolsets.LoopGuard(toolsets.guard_limit(self.cfg))
        self.guard_stop = False          # 被拦下的调用又发了一次：下一次调模型前停下来
        self.output_boost = 1            # 回复被长度上限截断后，这一次请求把输出上限放大几倍（版本 39）
        self.boost_off = False           # 放大之后服务不收：这次运行里不再放大
        if not sub and hasattr(self.counters, "toolset"):
            self.counters.toolset = self.toolset      # /状态 读运行中的那一份
        system = context.system_prompt(self.rt, self.ws, sub, mode=self.ctx.mode)
        if not sub and self.session()["meta"].get("manual_handoff_note"):
            system += "\n" + self.session()["meta"]["manual_handoff_note"]
        self.system = system.replace(TODO_LEDGER, TODO_TOOL) if not sub else system
        self.exec_lock = threading.Lock()
        self._results = {}               # 调用 id → (账本序号, 图片数, 文件版本)，不把图片常驻内存
        self._result_seq = 0
        self.worker = None               # 当前模型调用所在的线程：流式片段只认它
        self.images = {}                 # 调用 id → 截图（data URL）
        self.extras = {}                 # 调用 id → 工具给界面的结构化数据（kb_search 的 hits、display，docs/两种模式.md 3.1）
        self.endpoint_models = None      # 端点下标 → (配置快照、模型实例)，演示模型不用
        self.model_targets = ()
        self._current_ep = None
        self.overflow_summary = None
        self.need_vision = False
        self.endpoint_callbacks = None
        self.sticky = 0                  # 这次运行换到的端点：只往上换（docs/操控电脑.md 7.3）
        self.switch_noted = False
        if not sub:
            try:
                capability.get(self.rt).note_outside(self.sid)      # 排在前面的模型在公司外面没用上：说一句（版本 34）
            except Exception:
                pass

    # ================= 小工具 =================
    def live(self):
        return self.rt._live(self.ctl)

    def budget(self, key, default=None):
        v = self.cfg.get("budgets", key)
        return default if v is None else v

    def session(self):
        return self.store.session(self.sid)

    def notice(self, text):
        self.rt.emit(self.sid, "notice", {"text": text})

    def notify(self):
        with self.rt.cv:
            self.rt.cv.notify_all()

    def parent_changed(self):
        if self.parent_rev is None:
            return False
        s = self.session()
        p = self.store.session(s["parent_id"]) if s else None
        return bool(p) and p["revision"] != self.parent_rev

    def check_flags(self, model=False):
        """每次要做下一件事之前看一眼：关闭、取消、暂停、预算。需要停就抛 Abort。"""
        rt = self.rt
        if rt.closing:
            raise Abort("shutdown")
        lv = self.live()
        if lv.cancel:
            raise Abort("cancel")
        if lv.pause:
            raise Abort("pause")
        if self.sub and self.parent_changed():
            raise Abort("stale")
        c = self.counters
        if c.failures >= self.failure_limits()[1]:
            raise Abort("stop", "paused", "连续失败")
        if model and not self.sub:
            minutes = context.limit_of(self.budget("max_minutes"))          # 0 = 不限（版本 33 起的默认）
            if minutes and time.time() - c.started - c.waited > minutes * 60:
                self.notice("这次已经运行超过 %g 分钟，先停下来。需要的话点继续。" % minutes)
                raise Abort("stop", "paused", "超时")

    # ---- 账本查询 ----
    def unfed(self):
        """还没交给图的用户消息（用户插话、改要求）。"""
        if self.sub:
            return []
        return self.store.events(self.sid, since=self.fed, types=("user_message",))

    def call_info(self, cid):
        """在账本里找到这个调用：所在的 assistant_message、序号、调用顺序、修订号。"""
        for e in reversed(self.store.events(self.sid, types=("assistant_message",))):
            calls = e["payload"].get("tool_calls") or []
            for i, c in enumerate(calls):
                if c.get("id") == cid:
                    return {"event": e, "index": i, "entry": c, "order": [x.get("id") for x in calls],
                            "revision": e["revision"] or 0}
        return None

    def _index_results(self):
        with self.store.lock:
            for r in self.store.result_index(self.sid, self._result_seq):
                self._results.setdefault(r["cid"], (r["seq"], r["pictures"], r["version"]))
                self._result_seq = r["seq"]

    def result_of(self, cid):
        if cid not in self._results:
            self._index_results()
        if cid in self._results:
            r = self.store.one("SELECT payload FROM events WHERE session_id=? AND seq=?",
                               (self.sid, self._results[cid][0]))
            if r:
                return json.loads(r["payload"])
        return None

    def asked(self, cid):
        """这个调用是否发出过批准请求。批准中间件的 when 靠它保证"恢复时重算得到同样的答案"。"""
        for e in self.store.events(self.sid, types=("approval_requested",)):
            if e["payload"].get("call_id") == cid:
                return True
        return False

    def seen_ids(self):
        out = set()
        for e in self.store.events(self.sid, types=("assistant_message",)):
            out |= {c.get("id") for c in e["payload"].get("tool_calls") or []}
        return out

    # ---- 记结果 ----
    def write_result(self, cid, tool, ok, content, action_id=None, truncated=False, extra=None):
        img = self.images.pop(cid, None)
        ext = result_fields(self.extras.pop(cid, None) or extra, img)
        write_result(self.rt, self.sid, {"id": cid, "name": tool}, ok, content, action_id, truncated=truncated,
                     extra=ext if ok else None)
        self.notify()

    def finish(self, call, ok, text, a=None, truncated=False, count=False, ledger_name=None, extra=None):
        """记一条 tool_result，返回给 LangGraph 的 ToolMessage。count=True 时计入连续失败。"""
        name = ledger_name or call.get("name") or ""
        self.write_result(call.get("id"), name, ok, text, a["id"] if a else None, truncated, extra)
        if count:
            self.after(ok)
        return ToolMessage(content=text, tool_call_id=call.get("id"), name=call.get("name") or name,
                           status="success" if ok else "error")

    def failure_limits(self):
        """(提醒, 停下)。全放行下到了次数先提醒模型换办法，3 倍才停（版本 39，agent/autonomy.py）；子代理和别的方式照旧。"""
        from .. import autonomy
        base = self.budget("max_failures") or 4
        return (base, base) if self.sub else autonomy.failure_limits(self.cfg, base)

    def after(self, ok):
        """记连续失败次数，到上限发提示；真正停下在下一次 check_flags。"""
        if ok:
            self.counters.failures = 0
            return
        self.counters.failures += 1
        soft, hard = self.failure_limits()
        if self.counters.failures == hard:
            self.notice("连续 %d 次操作没有成功，先停下来。看一下错误，需要的话点继续。" % self.counters.failures)
        elif self.counters.failures == soft:
            from .. import autonomy
            self.notice(autonomy.FAILURE_NOTICE % self.counters.failures)

    # ================= 批准判定 =================
    def validate_call(self, tool, call, info):
        """和旧内核一样的校验和错误文字。返回错误说明或 None。"""
        name = call.get("name")
        entry = info["entry"] if info else {"name": name, "arguments": call.get("args")}
        issue = toolflow.input_issue(self, entry)
        if issue:
            return issue
        args = entry["arguments"]
        # 资料库只读（docs/两种模式.md 2.1）：写工具指向资料库里的路径，不问用户，直接拒绝
        from .. import kb as kbm
        ro = kbm.write_violation(self.ctx, tool.name, args, self.risk(tool, args))
        if ro:
            return toolflow.Issue(ro, "scope_denied")
        hk = self.hook_gate(tool, args, call.get("id"))
        if hk and hk["decision"] == "deny":
            return toolflow.Issue(hk["text"], "hook_denied")
        # 子代理不能问人（版本 31）：主对话做要先问的事、钩子要求先问的事，它不做，把原因告诉模型
        if self.sub:
            risk = self.risk(tool, args)
            d = policy.sub_decide(risk, policy.mode_of(self.cfg), self.store.tool_setting(tool.name))
            if d == "refuse" or (d == "allow" and hk and hk["decision"] == "ask"):
                return toolflow.Issue(policy.sub_refuse_text(risk), "scope_denied")
            return None
        # 全放行不弹卡（版本 39，agent/autonomy.py）：删除、改原件、在用户的 Chrome 里提交、存技能，
        # 用户自己的话里要了才做；没要的不做，把原因和替代办法告诉模型，任务接着往下走。
        return self.unrequested(tool, args)

    def wanted(self, tool, args, risk):
        """全放行下"用户要了才做"的那几种：用户这一轮要没要。别的方式、别的级别不用算（返回 None）。"""
        mode = policy.mode_of(self.cfg)
        if self.sub or risk not in policy.FULL_WANTED or mode != "full" or risk in mode.confirm:
            return None
        from .. import autonomy
        return autonomy.wanted(self.ctx, tool.name, args, risk)

    def unrequested(self, tool, args):
        """全放行下这一步系统不做（用户没要）→ 给模型看的说明；否则 None。"""
        if self.sub or policy.mode_of(self.cfg) != "full":
            return None
        risk = self.risk(tool, args)
        if risk not in policy.FULL_WANTED:
            return None
        d = policy.decide(risk, policy.mode_of(self.cfg), self.store.tool_setting(tool.name), wanted=self.wanted(tool, args, risk))
        if d != "refuse":
            return None
        from .. import autonomy
        return toolflow.Issue(autonomy.refuse_text(risk, tool.name), "not_requested")

    def grant(self, a, tool, args):
        """全放行、用户明说了要直接改原件：不弹卡，但和批准卡一样把这一刻原件的指纹记下来，
        动手前照样核对（tools/fs.py 的 _check_change），中途被别人改过就不覆盖。"""
        if a.get("risk") != "original" or self.sub or self.asked(a.get("call_id")):
            return
        from ..tools.fs import original_snapshot
        self.rt.emit(self.sid, "auto_grant", {
            "action_id": a["id"], "call_id": a.get("call_id"), "tool": a["tool"], "risk": a["risk"],
            "original_snapshot": original_snapshot(self.ctx, a["tool"], args)})

    def hook_gate(self, tool, args, cid):
        """钩子（docs/钩子.md）：工具执行之前、批准之前。能拦下，或者要求先问用户；不能放宽。
        结果按调用 id 记着（hooks.Hooks.cache），校验、判定、执行前各问一遍也只跑一次。"""
        if not cid or self.store.tool_setting(tool.name) == "deny":
            return None
        return hooks.pre_tool(self.ctx, tool, args, self.risk(tool, args), cid)

    def risk(self, tool, args):
        try:
            return tool.risk_of(self.ctx, args)
        except Exception:
            return "overwrite"

    def decision(self, tool, args, cid=None):
        setting = self.store.tool_setting(tool.name)
        if self.sub:
            # 子代理不能问人：要问的在 validate_call 里就拒了；这里兜底，万一走到也按"要问"处理（不会执行）
            d = policy.sub_decide(self.risk(tool, args), policy.mode_of(self.cfg), setting)
            return "ask" if d == "refuse" else d
        risk = self.risk(tool, args)
        d = policy.decide(risk, policy.mode_of(self.cfg), setting, wanted=self.wanted(tool, args, risk))
        if d == "allow" and cid:
            hk = self.hook_gate(tool, args, cid)
            if hk and hk["decision"] == "ask":
                return "ask"                                    # 钩子要求这一步先问用户
        return d

    def gate_request(self, request):
        """HumanInTheLoopMiddleware 的 when：收到 ToolCallRequest（tool=None），返回 True 表示要停下来问人。"""
        return self.gate(request.tool_call)

    def gate(self, call):
        cid = call.get("id")
        if self.asked(cid):
            return True
        if action_for(self.store, self.sid, cid) is not None or self.result_of(cid) is not None:
            return False
        info = self.call_info(cid)
        if info is None:
            return False
        tool = self.tools.get(call.get("name"))
        if self.validate_call(tool, call, info):
            return False                      # 不合法的调用不问人，执行那一步把错误告诉模型
        args = info["entry"].get("arguments") or {}
        if self.guard.check(tool.name, args):
            return False                      # 重复的调用会被拦下（run_tool 里），不问人
        risk = self.risk(tool, args)
        d = self.decision(tool, args, cid)
        if d == "refuse":
            return False                      # 全放行下用户没要的：不问人，执行那一步把原因告诉模型
        with self.rt.cv:
            if self.asked(cid):
                return True
            if action_for(self.store, self.sid, cid) is not None:
                return False
            a = self.store.add_action(self.sid, info["revision"], cid, tool.name, args, risk)
            if d == "deny" or self.store.tool_setting(tool.name) == "deny":
                self.store.set_action(a["id"], "denied", {"by": "setting"})
                self.store.audit(self.sid, a, "已禁用", "未执行")
                return False
            if d == "ask":
                self.store.set_action(a["id"], "awaiting")
                req = {"action_id": a["id"], "call_id": cid, "tool": tool.name, "args": args, "risk": risk}
                hk = self.hook_gate(tool, args, cid)
                if hk and hk["decision"] == "ask":
                    req["hook"] = {"name": hk["hook"], "reason": hk["reason"]}      # 批准卡片上写明是哪条钩子要求先问
                self.rt.emit(self.sid, "approval_requested", with_display(req, tool, self.ctx, args))
                return True
            self.store.set_action(a["id"], "approved")
            self.grant(a, tool, args)
            return False

    # ================= 执行工具 =================
    def wait_turn(self, info):
        """同一条回复里的多个调用，LangGraph 会并行执行（每个调用一个 Send 任务）。
        每个 Send 等待自己的前序回执。同批互不依赖的读取由队首调度并依次提交。"""
        earlier = info["order"][:info["index"]]
        if not earlier:
            return
        last_key, last_change = None, time.time()
        with self.rt.cv:
            while True:
                self.check_flags()
                pending = [c for c in earlier if self.result_of(c) is None]
                if not pending:
                    return
                key = tuple(pending)
                if key != last_key:
                    last_key, last_change = key, time.time()
                busy = any(self.host.is_inflight(self.sid, c) for c in pending)
                if not busy and time.time() - last_change > 10:
                    # 前序缺席时不能越过写入或审批。保留检查点，等待显式继续。
                    self.notice("前序工具仍未启动，已暂停后续操作。请检查任务记录后继续。")
                    raise Abort("stop", "paused", "等待前序工具超时")
                self.rt.cv.wait(0.2)

    def run_tool(self, request, handler):
        """wrap_tool_call：一个工具调用从校验到记账的全过程。返回 ToolMessage（或 write_todos 的 Command）。"""
        call = dict(request.tool_call)
        cid, name = call.get("id"), call.get("name")
        info = self.call_info(cid)
        if info is None:
            return ToolMessage(content="内部错误：账本里没有这个调用", tool_call_id=cid, name=name or "", status="error")
        self.wait_turn(info)
        with self.exec_lock:
            if name == TODO_TOOL:
                return self.run_todos(request, handler, call)
            prev = self.result_of(cid)
            if prev is None and info["index"] + 1 < len(info["order"]):
                calls = info["event"]["payload"]["tool_calls"][info["index"]:]
                handled, _ = toolbatch.run(self, calls, info["revision"], graph=True)
                if handled:
                    prev = self.result_of(cid)
                    if prev is None:
                        self.check_flags()
                        raise Abort("restart")
            if prev is not None:
                # 已经有结果（例如节点被 LangGraph 重跑、或者取消时已补上）：照抄，不再执行
                return ToolMessage(content=prev.get("content") or "", tool_call_id=cid, name=name or "",
                                   status="success" if prev.get("ok") else "error")
            store, sid = self.store, self.sid
            s = self.session()
            a = action_for(store, sid, cid)
            # 1. 用户改了要求：没执行的一律作废
            stale = (info["revision"] < s["revision"]) if not self.sub else self.parent_changed()
            if stale:
                if a and a["state"] not in TERMINAL and a["state"] != "running":
                    store.set_action(a["id"], "voided")
                    store.audit(sid, a, "作废", "用户更改了要求")
                if not (a and a["state"] in ("running", "done", "failed", "unknown")):
                    return self.finish(call, False, VOID_TEXT, a)
            # 2. 账本里已有动作：多半是恢复后 LangGraph 把这个节点重跑了一遍
            if a is not None:
                st = a["state"]
                if st == "running" and self.host.is_inflight(sid, cid):
                    self.host.wait_inflight(sid, cid, self)        # 还在另一个线程里执行：等它做完
                    a = store.action(a["id"])
                    st = a["state"]
                if st == "running" and not stale:
                    from ..tools.office_checkpoint import reconcile
                    a = reconcile(self.ctx, a, call)
                    st = a["state"]
                if st == "running" and not stale and (toolflow.can_reenter(self, a, info["entry"])
                                                         or toolbatch.interrupted_read(self, a, info["entry"])):
                    store.set_action(a["id"], "approved")
                    a, st = store.action(a["id"]), "approved"
                if st in ("running", "unknown"):
                    if st == "running":
                        store.set_action(a["id"], "unknown")
                        store.audit(sid, a, "恢复", "结果未知")
                    return self.finish(call, False, UNKNOWN_TEXT, a, count=True)
                if st in ("done", "failed"):
                    r = a["result"] or {}
                    return self.finish(call, r.get("ok", st == "done"), toolflow.restored_text(r), a,
                                       truncated=bool(r.get("truncated")), extra=r.get("extra"))
                if st == "denied":
                    by_setting = isinstance(a.get("result"), dict) and a["result"].get("by") == "setting"
                    return self.finish(call, False, DISABLED_TEXT if by_setting else denied_text((a or {}).get("risk")), a)
                if st == "voided":
                    return self.finish(call, False, VOID_TEXT, a)
                if st == "awaiting":
                    store.set_action(a["id"], "voided")
                    store.audit(sid, a, "作废", "没有得到批准")
                    return self.finish(call, False, NOT_APPROVED_TEXT, a)
                if st == "approved":
                    # 主任务的调用在批准中间件里就判过了，走的是这条路：没带的工具也要在这里把它那一组带上、记下用过
                    # （原来只有下面兜底那条路做了，所以直接调用没带的工具，下一次请求里还是没有它）
                    if not self.sub and name != "tool_load":
                        self.toolset.ensure(name)
                    return self.execute(a, call, request, handler, "用户批准" if self.asked(cid) else "自动放行")
                # proposed：登记后、判定前中断过，按新调用处理
            # 3. 校验
            tool = self.tools.get(name)
            err = self.validate_call(tool, call, info)
            if err:
                from ..readledger import reject_read
                denied = reject_read(store, sid, info["revision"], info["entry"], err)
                return self.finish(call, False, err, denied, count=True)
            args = info["entry"].get("arguments") or {}
            # 没带的工具：存在、模式和开关都允许 → 加载它所在的组，照常执行（docs/借鉴开源项目.md 3.4）
            if not self.sub and tool.name != "tool_load":
                self.toolset.ensure(tool.name)
            # 重复调用检测（3.8）
            n = self.guard.check(tool.name, args)
            if n:
                return self.blocked(call, tool.name, args, n)
            # 4. 判定（主任务正常情况下已在批准中间件的 when 里判过，这里是兜底）
            d = self.decision(tool, args, cid)
            if d == "refuse":
                if a is not None:
                    store.set_action(a["id"], "voided")
                    store.audit(sid, a, "未执行", "全放行：用户没有要求")
                from .. import autonomy
                return self.finish(call, False, toolflow.Issue(
                    autonomy.refuse_text(self.risk(tool, args), tool.name), "not_requested"), a, count=True)
            if a is None:
                a = store.add_action(sid, info["revision"], cid, tool.name, args, self.risk(tool, args))
            if d == "deny":
                store.set_action(a["id"], "denied", {"by": "setting"})
                store.audit(sid, a, "已禁用", "未执行")
                return self.finish(call, False, DISABLED_TEXT, a)
            if d == "ask":
                store.set_action(a["id"], "voided")
                store.audit(sid, a, "作废", "没有经过批准流程")
                return self.finish(call, False, STALE_TEXT, a)
            store.set_action(a["id"], "approved")
            self.grant(a, tool, args)
            return self.execute(store.action(a["id"]), call, request, handler, "自动放行")

    def blocked(self, call, name, args, n):
        """拦下重复的调用：给模型一条结果，记 loop_guard 事件。被拦之后又发同样的调用：下一次调模型前停下来问用户。"""
        from .. import autonomy, toolsets
        text, again = toolsets.GUARD_TEXT, self.guard.block(call.get("id"), name, args)
        keep = again and not self.sub and autonomy.is_full(self.cfg)
        if keep:
            # 全放行不停下来等人点继续（版本 39）：还是不执行，换一句更重的话，算一次失败——一直这样会撞上连续失败的上限
            text = toolflow.Issue(autonomy.GUARD_AGAIN, "loop_guard")
        elif again:
            self.guard_stop = True
        self.rt.emit(self.sid, "loop_guard", {"tool": name, "count": n, "call_id": call.get("id")})
        from ..readledger import reject_read
        info = self.call_info(call["id"])
        denied = reject_read(self.store, self.sid, info["revision"], info["entry"], text)
        return self.finish(call, False, text, denied, count=keep)

    def execute(self, a, call, request, handler, decision):
        store, sid, cid = self.store, self.sid, call.get("id")
        s = self.session()
        if not self.sub and a["revision"] != s["revision"]:
            store.set_action(a["id"], "voided")
            store.audit(sid, a, decision, "作废")
            return self.finish(call, False, VOID_TEXT, a)
        args = (self.call_info(cid) or {}).get("entry", {}).get("arguments")
        if a["digest"] != digest_of(a["tool"], a["args"], a["revision"]) or a["tool"] != call.get("name") or a["args"] != args:
            store.set_action(a["id"], "voided")
            store.audit(sid, a, decision, "作废：批准内容不一致")
            return self.finish(call, False, MISMATCH_TEXT, a)
        tool = self.tools.get(a["tool"])
        if tool is None:
            if self.rt.action_disabled(a):
                return self.finish(call, False, DISABLED_TEXT, a)
            store.set_action(a["id"], "failed", {"ok": False, "content": NO_TOOL_TEXT})
            return self.finish(call, False, NO_TOOL_TEXT, a, count=True)
        # 自动放行的调用：执行前再判一次（例如同一条回复里先新建、再写同一个文件，第二次就成了覆盖）
        if not self.asked(cid):
            d = self.decision(tool, a["args"], cid)
            if d == "deny":
                store.set_action(a["id"], "denied", {"by": "setting"})
                store.audit(sid, a, "已禁用", "未执行")
                return self.finish(call, False, DISABLED_TEXT, a)
            if d == "refuse":
                from .. import autonomy
                store.set_action(a["id"], "voided")
                store.audit(sid, a, decision, "未执行：全放行下用户没有要求")
                return self.finish(call, False, toolflow.Issue(
                    autonomy.refuse_text(self.risk(tool, a["args"]), tool.name), "not_requested"), a, count=True)
            if d == "ask":
                store.set_action(a["id"], "voided")
                store.audit(sid, a, decision, "作废：执行前情况有变")
                return self.finish(call, False, STALE_TEXT, a)
        elif policy.drifted(a["risk"], self.risk(tool, a["args"]), policy.mode_of(self.cfg),
                            store.tool_setting(tool.name)):
            # 用户批准过的调用（版本 31）：批准的是当时那一级；动手前变成了另一级、而且那一级也要先问 → 不做，重新走批准
            store.set_action(a["id"], "voided")
            store.audit(sid, a, decision, "作废：执行前情况有变")
            return self.finish(call, False, STALE_TEXT, a)
        # 风险复核结束时，停止可能已经到达。不要让一个仍处于 approved 的调用越过停止。
        with self.rt.cv:
            self.check_flags()
            if self.session()["revision"] != a["revision"]:
                raise Abort("restart")
            start = self.rt.start_tool_action(a, sub=self.sub, wanted=self.wanted(tool, a["args"], a["risk"]))
            if start != "allow":
                return self.finish(call, False, DISABLED_TEXT if start == "deny" else STALE_TEXT, a)
        self.rt.emit(sid, "tool_started", with_display({"action_id": a["id"], "call_id": cid, "tool": a["tool"],
                                                        "args": a["args"]}, tool, self.ctx, a["args"]))
        self.host.set_inflight(sid, cid, True)
        self.ctx.call_id, self.ctx.action_id = cid, a["id"]
        try:
            out = handler(request)
            ok, full = self._parse_tool_output(out)
        except Shutdown:
            raise Abort("shutdown")  # 接手卡还在等人或还没读回网页：留给重启恢复，保持原动作 running
        except delegation.Deferred as e:
            store.set_action(a["id"], "approved")
            self.notice(str(e))
            raise Abort("stop", "paused", "有分组待继续")
        except Abort as e:
            if e.kind == "stale":
                store.set_action(a["id"], "voided")
                store.audit(sid, a, decision, "作废：主任务的要求已变更")
                return self.finish(call, False, VOID_TEXT, a)
            store.set_action(a["id"], "approved")      # 只有派子代理会走到这里：它只读，恢复后可以重新做
            raise
        except Exception as e:
            if stop := toolflow.interrupted_child_read(self, a, e):
                raise Abort(stop) from None
            ok, full = False, toolflow.failure(e)
        finally:
            self.ctx.call_id = self.ctx.action_id = None
            self.host.set_inflight(sid, cid, False)
        text, _ = toolflow.commit(self, a, call, decision, ok, full, image=self.images.pop(cid, None),
                                  extra=self.extras.pop(cid, None))
        self.notify()
        return ToolMessage(content=text, tool_call_id=cid, name=call.get("name") or "",
                           status="success" if ok else "error")

    @staticmethod
    def _parse_tool_output(out):
        if isinstance(out, ToolMessage):
            return getattr(out, "status", "success") != "error", text_of(out.content)
        if isinstance(out, str):
            return True, out
        return True, to_text(out, 1 << 60)[0]

    def run_todos(self, request, handler, call):
        """TodoListMiddleware 的 write_todos：照常执行（它返回 Command 更新图里的 todos），
        同时转成我们的 todo 事件，界面右栏靠它显示计划。没有副作用，重跑无妨。"""
        cid = call.get("id")
        items = todo_items((call.get("args") or {}).get("todos"))
        self.rt.emit(self.sid, "tool_started", {"action_id": None, "call_id": cid, "tool": TODO_LEDGER, "args": {"items": items}})
        try:
            out = handler(request)
        except Exception as e:
            return self.finish(call, False, "工具内部错误：%s: %s" % (type(e).__name__, e), ledger_name=TODO_LEDGER, count=True)
        upd = getattr(out, "update", None)
        if isinstance(upd, dict) and upd.get("todos") is not None:
            items = todo_items(upd.get("todos"))
            with self.rt.cv:
                s = self.session()
                meta = s["meta"] or {}
                meta["todo"] = items
                self.store.set_session(self.sid, meta=meta)
            self.rt.emit(self.sid, "todo", {"items": items})
            mark = {"pending": "[ ]", "doing": "[>]", "done": "[x]"}
            text = "当前计划：\n" + "\n".join("%s %s" % (mark.get(i["status"], "[ ]"), i["text"]) for i in items)
            # 不能靠反复更新待办清空前面真实操作的失败次数。
            self.write_result(cid, TODO_LEDGER, True, text)
            return out
        ok, text = self._parse_tool_output(out)
        self.write_result(cid, TODO_LEDGER, ok, text)
        if not ok:
            self.after(False)
        return out

    # ================= 问模型 =================
    def model_call(self, request, handler):
        """wrap_model_call（最外层）：检查标志 → 补记账 → 问模型（可打断）→ 校正回复 → 写 assistant_message。"""
        self.check_flags(model=True)
        # 版本 38：每问一次模型，顺手把这个任务更早的检查点清掉，只留最新一条（agent/lg/host.py 的 prune）。
        # 不清的话一步存八九条整份状态，长任务跑着跑着检查点库就是几个 GB。
        host = getattr(self.rt, "lg", None)
        if host is not None:
            host.prune(self.sid)
        self.sync_results(request.messages)
        if self.guard_stop:
            from .. import toolsets
            self.guard_stop = False
            self.notice(toolsets.GUARD_STOP_TEXT)
            raise Abort("stop", "paused", toolsets.GUARD_REASON)
        with self.rt.cv:
            rev = self.session()["revision"]
            if self.unfed():
                raise Abort("restart")
        # 已写 assistant_message 但图节点尚未完成时进程可能退出。用检查点中最后一条输入的
        # 稳定消息 ID 重放同一次回复，保留原工具调用 ID，避免再次问模型或另起一次工具调用。
        input_id = request.messages[-1].id if request.messages else None
        saved = self.saved_reply(input_id, rev)
        if saved is not None:
            return saved
        if not self.sub and self.toolset.refresh():
            self.guard.reset()             # 新的一轮（用户发言）：补算信号，重复调用检测清零
        from .. import completion
        standalone = completion.isolated_reply(self.ctx)
        req = (request.override(messages=[HumanMessage(content=standalone)], tools=[]) if standalone else
               self.filter_tools(self.prune_pages(self.prune_images(self.order_tool_messages(request)))))
        told = self.vision_gate(req, rev, input_id)
        if told is not None:
            return told
        req = self.read_for_blind(req)
        req = self.choose_model(req)
        soft, hard = self.failure_limits()
        if soft < hard and self.counters.failures >= soft:
            # 全放行（版本 39）：连续失败到了次数不停下来，这一次请求里提醒模型换办法或者跳过这一项
            from .. import autonomy
            system = req.system_message or SystemMessage(content=self.system)
            prompt, tip = system.content, autonomy.FAILURE_HINT % self.counters.failures
            req = req.override(system_message=system.model_copy(update={
                "content": prompt + "\n" + tip if isinstance(prompt, str) else [*prompt, {"type": "text", "text": tip}]}))
        retries, auto, replacement, meta = set(), None, None, None
        self.output_boost = 1
        planned = None if standalone else delegation.propose(self.ctx, self.tools, "args")
        scan = None
        if (not standalone and not planned and len(req.messages) >= 3 and isinstance(req.messages[-2], ToolMessage)
                and self._has_image(req.messages[-1])):
            from .models import to_openai, from_openai
            scan = scanread.plan(self.ctx, self.tools, to_openai(req.messages[-3:]))
        guidance, direct = ("", False) if planned or standalone or scan else delegation.guidance(self.ctx)
        plan_hint = (delegation.pending_read_plan(self.ctx) if not (planned or standalone or scan or guidance)
                     and any(_tool_name(t) == TODO_TOOL for t in req.tools or []) else "")
        delivery = "" if planned or standalone or scan else completion.delivery_report_hint(self.ctx)
        closed = direct
        final_scan = False
        history, summary_meta = [], {}

        def compact_for_retry():
            # 压缩原始检查点，不能把临时附图、重试指令、工具结果的裁剪副本写进图。
            nonlocal req, history, summary_meta
            if history or not self.overflow_summary or standalone or scan or final_scan or report_only or retries:
                return None
            self.check_flags(model=True)
            if self.session()["revision"] != rev or self.unfed():
                raise Abort("restart")
            update = self.overflow_summary(self.order_tool_messages(request).messages)
            if not update:
                return None
            self.check_flags(model=True)
            if self.session()["revision"] != rev or self.unfed():
                raise Abort("restart")
            history, summary_meta = update
            # 与正常的 before_model 相同，首条为清除旧消息的标记，只送入图。
            reduced = request.override(messages=history[1:])
            reduced = self.read_for_blind(self.prune_pages(self.prune_images(reduced)))
            req = req.override(messages=reduced.messages)
            return pending.override(messages=req.messages)

        while True:
            if planned:
                call, meta = planned
                ai = AIMessage(content="", tool_calls=[call])
                resp = ModelResponse(result=[ai])
                break
            report_only, no_tools = reading.report_mode(closed, direct, retries, isolated=bool(standalone))
            if scan and scan.final_hint:
                req = req.override(messages=[*req.messages[:-1], HumanMessage(content=scan.final_hint)])
                final_scan, scan = True, None
            if final_scan or delivery:
                report_only = no_tools = True
            pending = req.override(tools=[]) if no_tools else req
            if guidance and (report_only or not retries):
                system = req.system_message or SystemMessage(content=self.system)
                prompt = system.content
                extra = "\n" + guidance if isinstance(prompt, str) else [{"type": "text", "text": guidance}]
                pending = pending.override(system_message=system.model_copy(update={"content": prompt + extra}))
            plan_only = plan_hint and not report_only
            if plan_only:
                pending = pending.override(tools=[t for t in pending.tools or [] if _tool_name(t) == TODO_TOOL],
                                           messages=[*pending.messages, HumanMessage(
                                               content=plan_hint, additional_kwargs={"lc_source": "report_hint"})])
            elif report_only and not final_scan and (hint := delivery or delegation.report_hint(self.ctx, closed, retries)):
                pending = pending.override(messages=[*pending.messages, HumanMessage(
                    content=hint, additional_kwargs={"lc_source": "report_hint"})])
            if scan:
                head, *rest = [from_openai(m) for m in scan.request()]
                pending = req.override(system_message=head, messages=rest, tools=[])
            self.reading_batch = bool(scan)
            self.hold_draft = reading.hold_draft(self.ctx)
            try:
                resp = self.call_model_fit(handler, pending, compact=compact_for_retry)
            except scanread.Rebatch as smaller:
                scan.shrink(smaller.args[0])
                self.rt.emit(self.sid, "model_retry", {"reason": "page_rebatch"}, revision=rev)
                continue
            except ModelUnavailable:
                if self.output_boost > 1:
                    # 放大输出上限之后这次请求没成（有的服务对 max_tokens 有硬上限）：按原来的上限再试，这次运行里不再放大
                    self.output_boost, self.boost_off = 1, True
                    self.rt.emit(self.sid, "model_retry", {"reason": "output_boost_refused"}, revision=rev)
                    continue
                raise
            finally:
                self.reading_batch = False
                self.hold_draft = False
            ai = _find_ai(resp)
            if self.endpoint_models is not None and ai is not None:
                # SDK 会把未收到终止帧的正常 EOF 也组装成 AIMessage。在工具节点和检查点之前拦截。
                try:
                    check_finish(ai.response_metadata.get("finish_reason"))
                    if ai.response_metadata.get("invalid_tool_stream"):
                        raise LLMError(ARGUMENT_ERROR, "tool_arguments")
                except LLMError as exc:
                    self.check_flags(model=True)
                    if self.session()["revision"] != rev or self.unfed():
                        raise Abort("restart")
                    again = exc.kind == "output_limit" and exc.kind in retries and "output_limit_again" not in retries
                    if exc.kind not in RETRY_HINTS or (exc.kind in retries and not again):
                        raise ModelUnavailable(str(exc)) from exc
                    if exc.kind == "output_limit":
                        # 版本 39：写到一半被截断，以前只提示"精简"重试一次，再截断就停下来等人。长文档、大表格精简不了。
                        # 现在重试时把这一次的输出上限放大（2 倍、4 倍，不超过窗口的四分之一），并且多给一次机会、告诉它怎么拆。
                        if not self.boost_off:
                            self.output_boost = min(4, self.output_boost * 2)
                        ep = self.current_ep()
                        if ep and context.output_cut_at_window(
                                self.cfg, ep, self.rt.caps.context_plan(ep), getattr(ai, "usage_metadata", None)):
                            compact_for_retry()
                    retries.add("output_limit_again" if again else exc.kind)
                    self.rt.emit(self.sid, "model_retry", {"reason": exc.kind, **({"again": True} if again else {})}, revision=rev)
                    if scan:
                        scan = None
                        guidance, direct = delegation.guidance(self.ctx)
                        closed = direct
                    system = req.system_message or SystemMessage(content=self.system)
                    prompt = system.content
                    retry = LONGER_REPLY if again else RETRY_HINTS[exc.kind]
                    hint = "\n" + retry if isinstance(prompt, str) else [{"type": "text", "text": retry}]
                    req = req.override(system_message=system.model_copy(update={"content": prompt + hint}))
                    continue
            if scan:
                self.check_flags(model=True)
                if self.session()["revision"] != rev or self.unfed():
                    raise Abort("restart")
                u = getattr(ai, "usage_metadata", None) or {}
                usage = {"prompt_tokens": u.get("input_tokens", 0), "completion_tokens": u.get("output_tokens", 0)}
                accepted = ai and scan.answer(text_of(ai.content), ai.tool_calls or ai.invalid_tool_calls,
                                              "args", self.ctx, self.tools, sent_images=self.sent_images, usage=usage)
                if accepted is scanread.MORE:
                    continue
                if accepted:
                    text, call, meta = accepted
                    replacement = ai.model_copy(update={"content": text, "tool_calls": [call] if call else [],
                                                        "additional_kwargs": {}})
                    break
                # 不能把无页码的文字当定稿，也不能执行抄录过程中意外生成的调用。
                self.rt.emit(self.sid, "model_retry", {"reason": scan.retry_reason(self.ctx, self.sent_images),
                                                      "usage": usage}, revision=rev)
                scan = None
                guidance, direct = delegation.guidance(self.ctx)
                closed = direct
                continue
            if ((not self.sub or self.ctx.read_scope or self.ctx.text_only or report_only) and ai is not None
                    and (report_only or self.ctx.text_only or not ai.invalid_tool_calls)):
                self.check_flags(model=True)
                if self.session()["revision"] != rev or self.unfed():
                    raise Abort("restart")
                original = text_of(ai.content)
                try:
                    body, auto, note, meta = reading.check_reply(
                        self.ctx, original, ai.tool_calls or ai.invalid_tool_calls, self.tools, retries, "args",
                        report_only=report_only, isolated=bool(standalone), plan_tool=TODO_TOOL if plan_only else None)
                except completion.Unfinished as exc:
                    self.check_flags(model=True)
                    if self.session()["revision"] != rev or self.unfed():
                        raise Abort("restart")
                    raise Abort("stop", "paused", completion.blocked(self.ctx, exc))
                if note:
                    if meta.get("review_plan"):
                        plan_hint = completion.delivery_plan_hint(self.ctx)
                    retries.add(meta["reason"])
                    u = getattr(ai, "usage_metadata", None) or {}
                    self.rt.emit(self.sid, "model_retry", {**meta, "usage": {
                        "prompt_tokens": u.get("input_tokens", 0), "completion_tokens": u.get("output_tokens", 0)}}, revision=rev)
                    system = req.system_message or SystemMessage(content=self.system)
                    prompt = system.content
                    hint = ("\n" + note) if isinstance(prompt, str) else [{"type": "text", "text": note}]
                    req = req.override(system_message=system.model_copy(update={"content": prompt + hint}))
                    continue
                if body != original:
                    replacement = ai.model_copy(update={"content": body})
            if ai is not None and (text_of(ai.content).strip() or ai.tool_calls or ai.invalid_tool_calls):
                break
            if direct and not retries:
                direct = False
                self.rt.emit(self.sid, "model_retry", {"reason": "empty_final"}, revision=rev)
                continue
            # 空回复不写账本，算一次失败再问一次
            self.counters.failures += 1
            if self.counters.failures >= self.failure_limits()[1]:
                self.rt.emit(self.sid, "error", {"text": "模型连续返回空回复"})
                raise Abort("stop", "paused", "连续失败")
            self.check_flags(model=True)
        self.output_boost = 1
        proposal = (ai.model_copy(update={"content": "", "tool_calls": [auto], "additional_kwargs": {}})
                    if auto else replacement or ai)
        ai2, entries = self.normalize(proposal)
        with self.rt.cv:
            self.check_flags()
            if self.session()["revision"] != rev or self.unfed():
                raise Abort("restart")          # 用户改了要求：这次回复作废
            if self.sub and self.parent_changed():
                raise Abort("stale")
            u = getattr(ai, "usage_metadata", None) or {}
            usage = {"prompt_tokens": u.get("input_tokens", 0), "completion_tokens": u.get("output_tokens", 0)} if u else {}
            endpoint = (getattr(ai, "response_metadata", None) or {}).get("model_name") or ""
            route = self.rt.route_info(self.current_ep()) if self.endpoint_models is not None else {}
            if history:
                self.on_summary(history, info=summary_meta)
            self.rt.emit(self.sid, "assistant_message",
                         {"content": text_of(ai2.content), "tool_calls": entries, "usage": usage, "endpoint": endpoint,
                          **({"route": route} if route else {}),
                          "lg_input_id": input_id, **(meta if meta and "reason" not in meta else {})}, revision=rev)
            self.counters.steps += 1
        return _replace_ai(resp, ai, ai2, history=history)

    def saved_reply(self, input_id, revision):
        if not input_id:
            return None
        row = self.store.one("SELECT payload FROM events WHERE session_id=? AND revision=? AND type='assistant_message' "
                             "ORDER BY seq DESC LIMIT 1", (self.sid, revision))
        if not row:
            return None
        saved = json.loads(row["payload"])
        if saved.get("lg_input_id") != input_id:
            return None
        calls = []
        for call in saved.get("tool_calls") or []:
            args = json.loads(call["raw"]) if call.get("lg_name") and not call["error"] else call["arguments"]
            calls.append({"id": call["id"], "name": call.get("lg_name", call["name"]),
                          "args": args if isinstance(args, dict) else {}})
        return ModelResponse(result=[AIMessage(content=saved["content"], tool_calls=calls)])

    def call_model(self, handler, request, *, retry_ep=None, budget=None):
        """在一个工作线程里调用模型，本线程每 50 毫秒看一眼取消事件。
        停止同时关停本次请求的传输。非协作的第三方客户端若仍在返回，丢弃旧线程的结果和片段。"""
        from ..cancellation import ModelCancel
        ev = ModelCancel()
        lv = self.live()
        with self.rt.cv:
            self.check_flags(model=True)
            lv.register_model(ev, self.sub)
        box, done = {}, threading.Event()
        cvctx = contextvars.copy_context()       # 带上 LangGraph 放在 contextvar 里的配置和运行信息

        targets = self.model_targets if self.endpoint_models is not None else ()
        page_batch = getattr(self, "reading_batch", False)
        if retry_ep is not None:
            targets = [(i, ep) for i, ep in targets if ep == retry_ep]

        def attempt():
            # 重连会先清除前一份草稿。新片段必须使用重连之后的事件序号。
            self.delta_base = self.rt.store.last_seq()
            from .. import egress
            from ..llm import Cancelled
            from .models import JsonToolBackend, NoModel, ScriptedChatModel, model_cancel
            from ..modelprotocol import deferred, tools_unsupported
            if self.endpoint_models is None:
                return handler(request)              # 演示模型没有网络端点
            model_cancel.set(ev)                     # 只在这次调用的 copy_context 中生效
            caps = capability.get(self.rt)
            last = NoModel("没有获准使用且符合本次要求的模型。")
            for pos, (i, ep) in enumerate(targets):
                if ev.is_set() or self.rt.closing:
                    raise Abort("restart")
                if not egress.current_endpoint(ep, self.cfg):
                    last = NoModel("模型设置或资料外传权限已变化，已停止向原端点发送请求。")
                    continue
                if busy := deferred(self.cfg, ep):
                    last = busy
                    continue
                box["ep"] = ep
                mode = self.cfg.get("model", "tool_mode", default="auto")
                as_json = request.tools and (mode == "json" or not caps.qualifies(ep, i, tools=True))
                if as_json:
                    if mode == "native":
                        last = NoModel("这一步需要工具，当前模型不支持原生工具调用。")
                        continue
                    # 不缓存已绑定的工具。子任务和不同步骤的工具范围可能不同。
                    backend = JsonToolBackend(self.cfg, ep, caps.output_of(ep))
                    model = ScriptedChatModel(backend, callbacks=self.endpoint_callbacks)
                else:
                    model = self.model_for(i, ep)
                req = request.override(model=model)
                if self.count_images(req) and not caps.qualifies(ep, i, vision=True):
                    if self.need_vision:
                        last = NoModel("当前模型无法处理本次图片。")
                        continue
                    req = self.strip_images(req)       # 历史图只从发给纯文本端点的副本中省略
                limit = caps.request_image_limit(ep)
                for turn in range(6):
                    if page_batch and 0 < limit < self.count_images(req):
                        raise scanread.Rebatch(limit)
                    sent = 0
                    try:
                        if ev.is_set() or self.rt.closing:
                            raise Abort("restart")
                        if not egress.current_endpoint(ep, self.cfg):
                            raise NoModel("模型设置或资料外传权限已变化，已停止向原端点发送请求。")
                        if budget is not None:
                            fitted = self.squeeze(req, budget, ep=ep, cancel=ev, limit=limit)
                        else:
                            fitted = self.fit_images(req, limit, ep=ep, cancel=ev)
                        sent = self.count_images(fitted)
                        try:
                            result = handler(fitted)
                        except ValueError as e:
                            # 无正文的空流在不同 LangChain 版本上可能没有 AIMessage。
                            if str(e) in ("No generation chunks were returned", "No generations found in stream."):
                                raise LLMError("模型没有返回生成内容，未提交回复。", "unreachable") from e
                            raise
                        if ev.is_set() or self.rt.closing:
                            raise Abort("restart")
                        # HTTP 200 只有 usage 或提前 EOF 时，SDK 仍可能返回 AIMessage。
                        # 在换台和持续重连范围内识别断流。长度、过滤、参数等仍交给外层纠错或安全停止。
                        reply = _find_ai(result)
                        if reply is not None:
                            try:
                                check_finish(reply.response_metadata.get("finish_reason"))
                            except LLMError as exc:
                                if exc.kind == "unreachable":
                                    raise
                        caps.mark_alive(ep, True)
                        box["sticky"] = i
                        box["sent_images"] = sent
                        return result
                    except Cancelled:
                        raise Abort("restart")
                    except Exception as e:
                        if isinstance(e, (Abort, NoModel)) or type(e).__name__ in (
                                "GraphInterrupt", "GraphBubbleUp", "ParentCommand"):
                            raise
                        if ev.is_set() or self.rt.closing:
                            raise Abort("restart")
                        if not egress.current_endpoint(ep, self.cfg):
                            raise NoModel("模型设置或资料外传权限已变化，已停止向原端点发送请求。") from e
                        last = e
                        # 分批读图也可能在主请求之前失败，按实际失败的那一批学习。
                        kind = None
                        if isinstance(e, LLMError) and e.kind == "images":
                            kind, sent = ("too_many", getattr(e, "limit", None)), getattr(e, "sent", 0)
                        elif isinstance(e, LLMError) and e.kind == "vision":
                            kind = ("unsupported", None)
                        elif sent and getattr(e, "status_code", None) in (400, 422):
                            kind = capability.image_error(str(e))
                        if kind and kind[0] == "too_many":
                            if sent > 1:
                                limit = min(sent - 1, caps.learn_image_limit(ep, kind[1], sent))
                                if turn < 5:
                                    continue
                        elif kind and kind[0] == "unsupported":
                            caps.correct(ep, "vision", False, self.sid)
                        elif (request.tools and not as_json and mode == "auto" and turn < 5
                              and tools_unsupported(getattr(e, "status_code", None), str(e))):
                            # 只有服务明确拒绝原生工具才改用文本协议，同一个目标、同一组工具和图片。
                            as_json = True
                            backend = JsonToolBackend(self.cfg, ep, caps.output_of(ep))
                            req = req.override(model=ScriptedChatModel(backend, callbacks=self.endpoint_callbacks))
                            caps.save(ep, {"tools": False})
                            continue
                        elif (over := self.overflow_of(e)) is not None:
                            # 最后一台交给 call_model_fit 压缩后重试，前面各台独立记录。
                            if pos + 1 < len(targets):
                                caps.learn_overflow(ep, over["limit"])
                        elif not self._is_4xx(e) and not isinstance(e, LLMError):
                            caps.mark_alive(ep, False)
                        break
            raise last

        def work():
            from .. import persistent
            from ..llm import Cancelled
            try:
                if self.endpoint_models is None:
                    box["r"] = cvctx.run(attempt)
                else:
                    box["r"] = cvctx.run(persistent.infer, self.ctx, attempt, ev)
            except Cancelled:
                try:
                    self.check_flags()
                except Abort as e:
                    box["e"] = e
                else:
                    box["e"] = Abort("restart")
            except BaseException as e:          # noqa: B902 —— 要把所有异常带回调用线程
                box["e"] = e
            finally:
                done.set()
        th = threading.Thread(target=work, name="model-" + self.sid, daemon=True)
        self.worker = th
        th.start()
        try:
            while not done.wait(0.05):
                if ev.is_set() or self.rt.closing:
                    self.worker = None
                    self.check_flags(model=False)
                    raise Abort("restart")
        finally:
            self.worker = None
            with self.rt.cv:
                lv.unregister_model(ev)
        # 断开连接可能比 50ms 轮询更快。即使工作线程已先退出，也要按主任务的
        # pause / cancel / shutdown 记账。单纯插话才丢掉当前输出并重新规划。
        if ev.is_set() or self.rt.closing:
            self.check_flags()
            raise Abort("restart")
        self._current_ep = box.get("ep")
        self.sent_images = box.get("sent_images")
        if "sticky" in box:
            self.sticky = box["sticky"]
        if "e" in box:
            e = box["e"]
            from .models import NoModel
            if isinstance(e, (Abort, NoModel, scanread.Rebatch)) or type(e).__name__ in ("GraphInterrupt", "GraphBubbleUp", "ParentCommand"):
                raise e
            if not isinstance(e, Exception):
                raise e
            raise ModelUnavailable(describe_model_error(e)) from e
        return box["r"]

    def normalize(self, ai):
        """校正模型回复：解析失败的调用也当作调用（让执行那一步把错误告诉模型），调用 id 在任务内去重。
        返回 (新的 AIMessage, 账本里 tool_calls 的写法)。"""
        seen = self.seen_ids()
        raw = []
        for tc in reading.expand_reads(ai.tool_calls, "args", self.rt, sid=self.sid):
            args = tc.get("args")
            if isinstance(args, dict):
                args = toolfix(tc.get("name") or "", args)      # 别家习惯的参数名、动作名换成我们的（tools.fix_args）
            raw.append((tc.get("id"), tc.get("name") or "", args if isinstance(args, dict) else None,
                        json.dumps(args, ensure_ascii=False) if isinstance(args, dict) else str(args), None))
        for ic in getattr(ai, "invalid_tool_calls", None) or []:
            raw.append((ic.get("id"), ic.get("name") or "", None, ic.get("args") or "", "参数不是合法的 JSON 对象"))
        lc_calls, entries = [], []
        for cid, name, args, rawtext, err in raw:
            if not cid or cid in seen or str(cid).startswith("ptc_"):
                cid = new_id("call_")
            seen.add(cid)
            lc_calls.append({"name": name, "args": args if isinstance(args, dict) else {}, "id": cid, "type": "tool_call"})
            if name == TODO_TOOL:
                entries.append({"id": cid, "name": TODO_LEDGER, "lg_name": name, "arguments": {"items": todo_items((args or {}).get("todos"))},
                                "raw": rawtext, "error": err})
            else:
                entries.append({"id": cid, "name": name, "arguments": args, "raw": rawtext, "error": err})
        ai2 = ai.model_copy(update={"tool_calls": lc_calls, "invalid_tool_calls": []})
        return ai2, entries

    def filter_tools(self, request):
        """按需加载：这次只给模型看带上的那几组（官方 LLMToolSelectorMiddleware 也是在 wrap_model_call 里
        request.override(tools=…) 过滤）。不是我们的工具（write_todos）原样保留。tool_load 换成说明最新的那个
        （说明里列的是现在没带的组）；全带上了就不给。只改这一次请求。"""
        ts = self.toolset
        from .. import toolsets
        from .tools import as_langchain
        vis = set(ts.visible_names())
        out, changed = [], False
        for t in list(request.tools or []):
            n = _tool_name(t)
            if n == toolsets.TOOL_LOAD:
                changed = True
                if n in vis:
                    out.append(as_langchain(self, ts.load_tool()))
                continue
            if n in ts.all and n not in vis:
                changed = True
                continue
            out.append(t)
        return request.override(tools=out) if changed else request

    def prune_images(self, request):
        """保留最新整组附件及额度内的历史图。只改这次请求，不改检查点。"""
        msgs = list(request.messages)
        left, changed = context.KEEP_IMAGES, False
        for i in range(len(msgs) - 1, -1, -1):
            m = msgs[i]
            if not isinstance(m, HumanMessage) or not isinstance(m.content, list):
                continue
            if left == context.KEEP_IMAGES:
                left = max(left, sum(isinstance(b, dict) and b.get("type") in ("image_url", "image") for b in m.content))
            parts = []
            for b in reversed(m.content):
                if isinstance(b, dict) and b.get("type") in ("image_url", "image"):
                    if left > 0:
                        left -= 1
                        parts.append(b)
                    else:
                        parts.append({"type": "text", "text": "[图片已省略]"})
                        changed = True
                else:
                    parts.append(b)
            parts.reverse()
            msgs[i] = m.model_copy(update={"content": parts})
        return request.override(messages=msgs) if changed else request

    @staticmethod
    def slim(messages, past_views=()):
        """发给模型之前的瘦身：浏览器和桌面的结果只留最近一次的全文，更早的换成一行；资料检索、读网页的结果只有最近两次是全文
        （docs/操控电脑.md 2.3、docs/两种模式.md 3.2）。返回 (新列表, 改过没有, 最近一次页面结果的下标或 None)。不改传进来的消息。
        发请求（prune_pages）和数 token（count_tokens）用同一个口径。"""
        msgs = list(messages)
        changed = False
        reads, last_user = [], -1
        for i, m in enumerate(msgs):
            if isinstance(m, HumanMessage) and m.additional_kwargs.get("lc_source") not in ("summarization", "tool_view"):
                last_user = i
            if isinstance(m, AIMessage) and m.tool_calls:
                ids = [c["id"] for c in m.tool_calls if c.get("name") == "read_file"]
                if ids:
                    reads.append((i, ids))
        old = filecontext.old_reads(reads, last_user)
        for i, m in enumerate(msgs):
            if isinstance(m, ToolMessage) and (m.tool_call_id in old or m.tool_call_id in past_views):
                body = text_of(m.content)
                short = filecontext.shorten(body) if m.tool_call_id in old else body
                if m.tool_call_id in past_views and m.name == "read_file" and m.status != "error":
                    short = filecontext.past_view(short)
                if short != body:
                    msgs[i] = m.model_copy(update={"content": short})
                    changed = True
        kb_idx = [i for i, m in enumerate(msgs) if isinstance(m, ToolMessage) and pageview.is_kb_tool(m.name)
                  and pageview.has_kb_content(text_of(m.content))]
        for i in (kb_idx[:-pageview.KB_KEEP] if len(kb_idx) > pageview.KB_KEEP else []):
            msgs[i] = msgs[i].model_copy(update={"content": pageview.KB_OMIT})
            changed = True
        web_idx = [i for i, m in enumerate(msgs) if isinstance(m, ToolMessage) and pageview.is_web_tool(m.name)
                   and pageview.has_web_content(text_of(m.content))]
        for i in (web_idx[:-pageview.WEB_KEEP] if len(web_idx) > pageview.WEB_KEEP else []):
            msgs[i] = msgs[i].model_copy(update={"content": pageview.web_omitted(text_of(msgs[i].content))})
            changed = True
        idx = [i for i, m in enumerate(msgs) if isinstance(m, ToolMessage) and pageview.is_page_tool(m.name)]
        for i in idx[:-1]:
            body = text_of(msgs[i].content)
            short = pageview.omitted(body)
            if short != body:
                msgs[i] = msgs[i].model_copy(update={"content": short})
                changed = True
        return msgs, changed, (idx[-1] if idx else None)

    def _view_groups(self, msgs):
        """返回 (插在何处, 工具消息下标, 图注)。同一组读图按调用次序一起保留，网页只保留最新状态。"""
        if not any(isinstance(m, ToolMessage) for m in msgs):
            return []
        self._index_results()
        out, rounds, page = [], [], None
        i = 0
        while i < len(msgs):
            if not isinstance(msgs[i], ToolMessage):
                i += 1
                continue
            first = i
            while i < len(msgs) and isinstance(msgs[i], ToolMessage):
                i += 1
            views = []
            for j in range(first, i):
                has_image = self._results.get(msgs[j].tool_call_id, (0, 0))[1]
                if pageview.is_page_tool(msgs[j].name):
                    page = (i, [j], "（上面那一步的截图）") if has_image else None
                elif has_image:
                    views.append(j)
            if views:
                rounds.append((i, views, context.VIEW_CAPTION))
        if page:
            out.append(page)
        if len(rounds) > context.VIEW_KEEP and not page:
            ids = [[msgs[j].tool_call_id for j in batch] for _, batch, _ in rounds]
            comparison = filecontext.comparison_views(self.ctx, ids)
            if comparison:
                return [r for r, group in zip(rounds, ids) if len(group) == 1 and group[0] in comparison]
        return out + rounds[-context.VIEW_KEEP:]

    def _past_views(self, messages, groups):
        retained = {i for _, group, _ in groups for i in group}
        return {m.tool_call_id for i, m in enumerate(messages)
                if isinstance(m, ToolMessage) and i not in retained and self._results.get(m.tool_call_id, (0, 0))[1]}

    def prune_pages(self, request):
        """工具结果先按原顺序连续放齐，再插图。只改发给模型的消息。"""
        groups = self._view_groups(request.messages)
        msgs, changed, _ = self.slim(request.messages, self._past_views(request.messages, groups))
        for j, group, caption in reversed(sorted(groups, key=lambda t: t[0])):
            results = [self.result_of(msgs[i].tool_call_id) for i in group]
            if all(results):
                msgs.insert(j, HumanMessage(content=context.view_parts(results, caption), additional_kwargs={"lc_source": "tool_view"}))
                changed = True
        return request.override(messages=msgs) if changed else request

    def strip_images(self, request):
        msgs = []
        for m in request.messages:
            if isinstance(m, HumanMessage) and self._has_image(m):
                m = m.model_copy(update={"content": [b if not (isinstance(b, dict) and b.get("type") in ("image_url", "image"))
                                                     else {"type": "text", "text": "[图片已省略]"} for b in m.content]})
            msgs.append(m)
        return request.override(messages=msgs)

    @staticmethod
    def _is_4xx(e):
        code = getattr(e, "status_code", None)
        if isinstance(code, int):
            return 400 <= code < 500
        low = str(e).lower()
        return "error code: 4" in low or "http 4" in low or " 400" in low or " 422" in low

    def count_images(self, request):
        n = 0
        for m in request.messages:
            if isinstance(m, HumanMessage) and isinstance(m.content, list):
                n += sum(1 for b in m.content if isinstance(b, dict) and b.get("type") in ("image_url", "image"))
        return n

    def fit_images(self, request, limit, *, ep=None, cancel=None, estimate_only=False):
        """本步待发送的新图先分批观察，历史图片才可以直接缩减。"""
        if limit is None or self.count_images(request) <= limit:
            return request
        if not estimate_only:
            from .. import visionbatch
            target = ep if ep is not None else self.current_ep()
            if target is not None:
                msgs = visionbatch.prepare(request.messages, limit, target, self.cfg, capability.get(self.rt),
                                           self.ctx, cancel)
                request = request.override(messages=msgs)
        left, out = max(0, int(limit)), []
        for i, m in enumerate(reversed(request.messages)):
            if isinstance(m, HumanMessage) and self._has_image(m):
                parts, left = capability.fit_parts(m.content, left, limit, i == 0)
                m = m.model_copy(update={"content": parts})
            out.append(m)
        return request.override(messages=list(reversed(out)))

    def read_for_blind(self, request):
        """版本 33：最新的消息带图、没有端点能看图：用本机的文字识别把图换成认出来的字，接着做。
        没有文字识别组件时不动（vision_gate 已经用原话告诉用户了）。"""
        last_h = next((m for m in reversed(request.messages) if isinstance(m, (HumanMessage, AIMessage))), None)
        if not (isinstance(last_h, HumanMessage) and self._has_image(last_h)):
            return request
        if capability.get(self.rt).candidates(need_vision=True)[0]:
            return request
        return self.read_images(request) or request

    def read_images(self, request):
        """消息里的图换成本机文字识别认出来的字。没有文字识别组件返回 None。"""
        from .. import ocr
        if not ocr.available():
            return None
        msgs = []
        for m in request.messages:
            if isinstance(m, HumanMessage) and self._has_image(m):
                m = m.model_copy(update={"content": capability.text_parts(m.content)})
            msgs.append(m)
        return request.override(messages=msgs)

    @staticmethod
    def _has_image(m):
        return isinstance(getattr(m, "content", None), list) and any(
            isinstance(b, dict) and b.get("type") in ("image_url", "image") for b in m.content)

    def vision_gate(self, request, rev, input_id):
        """需要看图而没有任何端点能看：最新的用户消息带图 → 不发请求，直接用原话回答；更早的图换成文字。"""
        msgs = list(request.messages)
        if not any(self._has_image(m) for m in msgs):
            return None
        caps = capability.get(self.rt)
        order, why = caps.candidates(need_vision=True)
        if order:
            return None
        if self.endpoint_models is not None and not caps.candidates()[0]:
            from ..llm import NO_MODEL
            raise ModelUnavailable(why or NO_MODEL)
        from .. import ocr
        last_h = next((m for m in reversed(msgs) if isinstance(m, (HumanMessage, AIMessage))), None)
        if not (isinstance(last_h, HumanMessage) and self._has_image(last_h)):
            return None
        allowed = self.rt.cfg.get("model", "local_ocr", default=True) and capability.inline_allowed(last_h.content)
        if allowed and ocr.available():
            return None
        text = (why if allowed else capability.NO_OCR_NOTE) + capability.FALLBACK["image_input"]
        with self.rt.cv:
            self.rt.emit(self.sid, "assistant_message", {"content": text, "tool_calls": [], "usage": {},
                                                        "endpoint": "", "lg_input_id": input_id, "local_reply": True},
                         revision=rev)
            self.counters.steps += 1
        return ModelResponse(result=[AIMessage(content=text)], structured_response=None)

    def choose_model(self, request):
        """按本步需求选端点。把下标和目标一起保留，配置变动不能让同一序号指向另一台模型。"""
        if self.endpoint_models is None:
            return request
        from ..llm import NO_MODEL
        caps = capability.get(self.rt)
        eps = caps.endpoints()
        self.model_targets = ()
        self._current_ep = None
        last_h = next((m for m in reversed(request.messages) if isinstance(m, (HumanMessage, AIMessage))), None)
        self.need_vision = isinstance(last_h, HumanMessage) and self._has_image(last_h)
        size = self.count_tokens(list(request.messages)) + self.fixed_tokens()
        order, why = caps.candidates(need_tools=bool(request.tools), need_vision=self.need_vision,
                                     size=size, sticky=self.sticky, images=self.count_images(request))
        if not order:
            raise ModelUnavailable(why or NO_MODEL)
        if eps != caps.endpoints():
            raise ModelUnavailable("模型设置已变化，请继续以重新选择模型。")
        self.model_targets = tuple((i, dict(eps[i])) for i in order)
        i, ep = self.model_targets[0]
        self._current_ep = ep
        base = (caps.candidates()[0] or [0])[0]
        if i != base and not self.switch_noted and not self.sub:
            self.switch_noted = True
            name = capability.ep_name(ep, i)
            self.notice(("这一步需要看图，已改用 %s。" % name) if self.need_vision else "已改用 %s。" % name)
        self.sticky = i
        return request.override(model=self.model_for(i, ep))

    def model_for(self, i, ep):
        from .. import egress
        from .models import NoModel, chat_openai
        if not egress.current_endpoint(ep, self.cfg):
            raise NoModel("模型设置或资料外传权限已变化，已停止向原端点发送请求。")
        plan = capability.get(self.rt).context_plan(ep)
        key = (ep, plan["window"], plan["full"], self.cfg.get("model"), self.output_boost)
        cached = self.endpoint_models.get(i)
        if cached is None or cached[0] != key:
            model = chat_openai(self.cfg, ep, self.endpoint_callbacks, window=plan["window"], full=plan["full"],
                                boost=self.output_boost)
            self.endpoint_models[i] = cached = (key, model)
        return cached[1]

    @staticmethod
    def order_tool_messages(request):
        """每条带调用的 AIMessage 后面的 ToolMessage 按调用顺序排（只改这次请求）。
        批准中间件的拒绝结果在 after_model 就加进来了，比执行结果早，顺序会和调用顺序不一致。"""
        msgs = list(request.messages)
        out, i, changed = [], 0, False
        while i < len(msgs):
            m = msgs[i]
            out.append(m)
            i += 1
            if isinstance(m, AIMessage) and m.tool_calls:
                j = i
                while j < len(msgs) and isinstance(msgs[j], ToolMessage):
                    j += 1
                block = msgs[i:j]
                pos = {c.get("id"): n for n, c in enumerate(m.tool_calls)}
                ordered = sorted(block, key=lambda t: pos.get(t.tool_call_id, len(pos)))
                if [id(x) for x in ordered] != [id(x) for x in block]:
                    changed = True
                out += ordered
                i = j
        return request.override(messages=out) if changed else request

    def sync_results(self, messages):
        """图里有、账本里没有的工具结果补记到账本（批准中间件的拒绝、计划中间件的并行报错等不经过 run_tool）。"""
        idx = None
        for i in range(len(messages) - 1, -1, -1):
            if isinstance(messages[i], AIMessage) and messages[i].tool_calls:
                idx = i
                break
        if idx is None:
            return
        for m in messages[idx + 1:]:
            if not isinstance(m, ToolMessage) or self.result_of(m.tool_call_id) is not None:
                continue
            info = self.call_info(m.tool_call_id)
            name = info["entry"].get("name") if info else (m.name or "")
            a = action_for(self.store, self.sid, m.tool_call_id)
            self.write_result(m.tool_call_id, name, getattr(m, "status", "success") != "error", text_of(m.content),
                              a["id"] if a else None)

    def after_model(self, state):
        """after_model：补记账；对 ask_user 调用用 LangGraph 的 interrupt() 停下来等用户回答。

        一个节点里有多次 interrupt() 时，恢复值按调用次序匹配，所以这里对每个提问按固定顺序调用，
        拿到的值不是给自己的就再调用一次（下一次会真正停下来）。"""
        from langgraph.types import interrupt
        msgs = state.get("messages") or []
        self.sync_results(msgs)
        if self.sub:
            return None
        ai, idx = None, None
        for i in range(len(msgs) - 1, -1, -1):
            if isinstance(msgs[i], AIMessage):
                ai, idx = msgs[i], i
                break
        if ai is None or not ai.tool_calls:
            return None
        have = {m.tool_call_id for m in msgs[idx + 1:] if isinstance(m, ToolMessage)}
        tool = self.tools.get("ask_user")
        for c in ai.tool_calls:
            cid = c.get("id")
            if c.get("name") != "ask_user" or tool is None or cid in have or self.result_of(cid) is not None:
                continue
            info = self.call_info(cid)
            if info is None or self.validate_call(tool, c, info):
                continue
            a = action_for(self.store, self.sid, cid)
            if a is not None and a["state"] in ("denied", "voided"):
                continue
            args = info["entry"].get("arguments") or {}
            q, opts = str(args.get("question") or ""), [str(x) for x in (args.get("options") or [])]
            if not any(e["payload"].get("call_id") == cid for e in self.store.events(self.sid, types=("question",))):
                self.rt.emit(self.sid, "question", {"call_id": cid, "question": q, "options": opts})
            while True:
                v = interrupt({"kind": "question", "call_id": cid, "question": q, "options": opts})
                if isinstance(v, dict) and v.get("kind") == "answer" and v.get("call_id") == cid:
                    break
        return None

    # ================= 恢复和插话时补齐 =================
    def reconcile(self, messages):
        """最后一条带调用的 AIMessage 里，图中还没有 ToolMessage 的调用：按账本补上结果。
        用于带新消息重新开始（用户插话）或取消之后继续。保证给模型的消息序列合法。"""
        idx = None
        for i in range(len(messages) - 1, -1, -1):
            if isinstance(messages[i], AIMessage):
                idx = i
                break
        if idx is None or not messages[idx].tool_calls:
            return []
        have = {m.tool_call_id for m in messages[idx + 1:] if isinstance(m, ToolMessage)}
        out = []
        for c in messages[idx].tool_calls:
            cid = c.get("id")
            if cid in have:
                continue
            r = self.result_of(cid)
            if r is None:
                a = action_for(self.store, self.sid, cid)
                if a and a["state"] == "running" and self.host.is_inflight(self.sid, cid):
                    self.host.wait_inflight(self.sid, cid, None)
                    a = self.store.action(a["id"])
                info = self.call_info(cid)
                name = info["entry"].get("name") if info else c.get("name")
                if a and a["state"] == "running":
                    from ..tools.office_checkpoint import reconcile
                    a = reconcile(self.ctx, a, c, reenter=False)
                if a and a["state"] == "running":
                    self.store.set_action(a["id"], "unknown")
                    self.store.audit(self.sid, a, "恢复", "结果未知")
                    self.write_result(cid, name, False, UNKNOWN_TEXT, a["id"])
                elif a and a["state"] == "unknown":
                    self.write_result(cid, name, False, UNKNOWN_TEXT, a["id"])
                elif a and a["state"] in ("done", "failed"):
                    rr = a["result"] or {}
                    self.write_result(cid, name, rr.get("ok", a["state"] == "done"), toolflow.restored_text(rr), a["id"],
                                      bool(rr.get("truncated")), rr.get("extra"))
                else:
                    if a and a["state"] not in TERMINAL:
                        self.store.set_action(a["id"], "voided")
                        self.store.audit(self.sid, a, "作废", "用户更改了要求")
                    self.write_result(cid, name, False, VOID_TEXT, a["id"] if a else None)
                r = self.result_of(cid)
            out.append(ToolMessage(content=(r or {}).get("content") or "", tool_call_id=cid, name=c.get("name") or "",
                                   status="success" if (r or {}).get("ok") else "error"))
        return out

    # ================= 压缩 =================
    def fixed_tokens(self):
        """系统提示和这一次给模型看的工具定义的估算 token（压缩阈值要扣掉这部分）。write_todos 的定义按 400 估。"""
        specs = self.toolset.specs()
        return (context.estimate([{"role": "system", "content": self.system}]) + context.estimate_tools(specs)
                + (0 if self.sub else 400))

    def summary_tokens(self, messages):
        """给 SummarizationMiddleware 的 token_counter：消息的估算，加上"建图以后又加载的工具定义"。
        压缩的触发线是建图时按当时的工具定义算的（构造参数），中途加载了一组之后靠这里把多出来的部分算进去。"""
        base = getattr(self, "_fixed_at_build", None)
        extra = (self.fixed_tokens() - base) if base is not None else 0
        built = getattr(self, "_budget_at_build", None)
        shrink = (built - context.input_budget(self.cfg, None, self.rt)) if built is not None else 0
        # 图片在模型请求时才从账本补入，图的检查点里没有。按同样的组数计入预算。
        groups = self._view_groups(messages)
        pictures = sum(self._results[messages[i].tool_call_id][1] for _, group, _ in groups for i in group)
        ep = getattr(self, "_current_ep", None)
        if ep is None and (pictures or any(self._has_image(m) for m in messages)):
            ep = capability.get(self.rt).visual_endpoint()
        tokens = self.count_tokens(messages, self._past_views(messages, groups), ep=ep)
        return tokens + pictures * context.image_tokens(ep) + max(0, extra) + max(0, shrink)

    # ---- 模型服务说"装不下"（版本 22）----
    def overflow_of(self, e):
        """这个错误是不是"内容超过了模型的上下文"。是就返回 {"limit": 服务端报的上限或 None}。"""
        seen = 0
        while e is not None and seen < 4:
            if isinstance(e, LLMError) and e.kind == "context":
                return {"limit": getattr(e, "limit", None)}
            code = getattr(e, "status_code", None)
            if isinstance(code, int):
                body = getattr(e, "body", None)
                return capability.parse_overflow(code, "%s %s" % (e, json.dumps(body, ensure_ascii=False, default=str) if body else ""))
            e, seen = e.__cause__, seen + 1
        return None

    def current_ep(self):
        return self._current_ep

    def squeeze(self, request, budget, *, ep=None, cancel=None, limit=None):
        """整理历史后仍装不下时的应急，只改这一次请求，不把裁剪结果写入图：
        从后往前留，切口落在用户消息上（工具调用和它的结果不拆开）；最近一轮自己就装不下，把这一轮里大的工具结果换成一句话。"""
        msgs = list(request.messages)
        # 为满足接口约束，工具图借用了 HumanMessage，不能把它误当成新的任务起点。
        turns = {i for i, m in enumerate(msgs)
                 if isinstance(m, HumanMessage) and m.additional_kwargs.get("lc_source") not in ("tool_view", "report_hint")}
        cut, total = None, 0
        for i in range(len(msgs) - 1, -1, -1):
            total += self.count_tokens([msgs[i]])
            if total > budget:
                break
            if i in turns:
                cut = i
        if cut is None:
            cut = max(turns, default=0)
        tail = msgs[cut:]
        def fitted():
            return self.fit_images(request.override(messages=tail), limit, ep=ep, cancel=cancel)
        # 先保留文件首尾，仍放不下才减到重读路径。含插话的后缀始终保留。
        for reduce_read in (filecontext.shorten, filecontext.minimal_read):
            if self.count_tokens(tail) <= budget:
                return fitted()
            sizes = [(self.count_tokens([m]), i) for i, m in enumerate(tail) if isinstance(m, ToolMessage)]
            for size, i in sorted(sizes, reverse=True):
                msg = tail[i]
                body = text_of(msg.content)
                if msg.name == "read_file":
                    short = reduce_read(body)
                elif "【用户插话 " in body:
                    continue
                else:
                    short = SQUEEZE_STUB
                replacement = msg.model_copy(update={"content": short})
                if self.count_tokens([replacement]) < size:
                    tail[i] = replacement
                    if self.count_tokens(tail) <= budget:
                        return fitted()
        source = smaller = request.override(messages=tail)
        n = self.count_images(smaller)
        while n and self.count_tokens(smaller.messages) > budget:
            n -= 1
            smaller = self.fit_images(smaller, n, ep=ep, cancel=cancel, estimate_only=True)
        return self.fit_images(source, min(limit, n) if limit is not None else n, ep=ep, cancel=cancel)

    def call_model_fit(self, handler, request, *, compact=None):
        """服务拒绝过长输入时优先压缩历史，单次请求仍超预算时再缩小本次副本。最多重试一次。"""
        try:
            return self.call_model(handler, request)
        except ModelUnavailable as e:
            over = self.overflow_of(e)
            ep = self.current_ep()
            if over is None or ep is None:
                raise
            window = capability.get(self.rt).learn_overflow(ep, over["limit"])
            if window is None:
                raise
            self.notice(OVERFLOW_NOTE % format(int(window), ","))
            if compact:
                request = compact() or request
            budget = max(800, context.input_budget(self.cfg, ep, self.rt) - self.fixed_tokens())
            try:
                return self.call_model(handler, request, retry_ep=ep, budget=budget)
            except ModelUnavailable as e2:
                if self.overflow_of(e2) is None:
                    raise
                raise ModelUnavailable(capability.overflow_text(window)) from e2

    def count_tokens(self, messages, past_views=None, *, ep=None):
        """SummarizationMiddleware 的 token_counter：沿用旧内核的估算（中日韩字符 0.75，其余 3.3 字符 1 个）。
        数的是"真正发给模型的那一份"：更早的网页结果、资料检索结果发出去时只有一行（prune_pages），这里也按一行数。
        原来按检查点里的全文数，开过四五次网页就以为满了，早早开始压缩（2026-12-01 用户截图：刚做几步就"整理成摘要"）。"""
        from .models import to_openai
        msgs = [m for m in messages if hasattr(m, "type")]
        if past_views is None:
            # 单条消息和已裁过的实际请求无需再查账本。
            potential = sum(isinstance(m, ToolMessage) and m.name == "read_file" for m in msgs)
            past_views = self._past_views(msgs, self._view_groups(msgs)) if potential > context.VIEW_KEEP else ()
        lc = self.slim(msgs, past_views)[0]
        try:
            oa = to_openai(lc)
        except Exception:
            oa = [{"role": "user", "content": text_of(getattr(m, "content", m))} for m in lc]
        return context.estimate(oa, ep)

    # ---- 压缩时给摘要模型看什么（和旧内核同一套：agent/context.py 的 _transcript） ----
    def as_events(self, messages):
        """消息 → (更早的摘要, 账本事件的样子)。_transcript、mechanical_summary 吃的是事件，这里转一下。"""
        last = self.store.one("SELECT MAX(seq) AS m FROM events WHERE session_id=?", (self.sid,))
        seq = int((last or {}).get("m") or 0)
        prev, evs = "", []
        for m in messages:
            if isinstance(m, HumanMessage):
                text = text_of(m.content)
                if (m.additional_kwargs or {}).get("lc_source") == "summarization":
                    prev = text.removeprefix(SUMMARY_HEAD).removeprefix(context.SUMMARY_PREFIX).strip()
                else:
                    evs.append({"type": "user_message", "seq": seq, "payload": {"text": text}})
            elif isinstance(m, AIMessage):
                calls = [{"name": c.get("name"), "id": c.get("id"),
                          "arguments": c.get("args") if isinstance(c.get("args"), dict) else {}}
                         for c in (m.tool_calls or [])]
                evs.append({"type": "assistant_message", "seq": seq, "payload": {"content": text_of(m.content), "tool_calls": calls}})
            elif isinstance(m, ToolMessage):
                body = text_of(m.content)
                if pageview.is_page_tool(m.name):
                    body = pageview.omitted(body)          # 网页内容是数据，摘要里留一句"看过哪一页"就够
                evs.append({"type": "tool_result", "seq": seq,
                            "payload": {"tool": m.name, "call_id": m.tool_call_id,
                                        "source_version": self._results.get(m.tool_call_id, (0, 0, None))[2],
                                        "ok": getattr(m, "status", "success") != "error", "content": body}})
        return prev, evs

    def summary_transcript(self, messages, limit_chars, *, reduced=False):
        prev, evs = self.as_events(messages)
        return context._transcript(prev, evs, limit_chars, reduced=reduced)

    def fallback_summary(self, messages):
        """摘要模型没写出来时的兜底：列出用户说过的话、用过的工具、产生的成品（和旧内核一样）。"""
        prev, evs = self.as_events(messages)
        return context.mechanical_summary(prev, evs, self.store.events(self.sid))

    def summary_boundary(self, summarized, kept):
        """压缩只覆盖切口左边。优先用稳定的工具 id 和用户消息 id，不把保留下来的尾部也算入摘要。"""
        if summarized:
            last = summarized[-1]
            if isinstance(last, ToolMessage):
                self._index_results()
                group = []
                for m in reversed(summarized):
                    if not isinstance(m, ToolMessage):
                        break
                    group.append(self._results.get(m.tool_call_id, (0, 0))[0])
                if group and all(group):
                    return max(group)
            if isinstance(last, HumanMessage) and str(last.id).startswith("ledger-user-"):
                return int(last.id.split("-")[-1])
        # 老检查点只保留了消息顺序。按保留的对话条数向前数，不包括批准、状态、用量等事件。
        n = sum(isinstance(m, (HumanMessage, AIMessage, ToolMessage)) for m in kept)
        row = self.store.one("SELECT seq FROM events WHERE session_id=? AND type IN "
                             "('user_message','assistant_message','tool_result') ORDER BY seq DESC LIMIT 1 OFFSET ?",
                             (self.sid, n))
        return (row or {}).get("seq", 0)

    def pin_request(self, summary, summarized, kept):
        """用户最近一条发言被压进了摘要（留下的那段里没有用户发言）：把原话附在摘要后面。"""
        self._summary_upto = self.summary_boundary(summarized, kept)
        budget = max(800, context.input_budget(self.cfg, None, self.rt) - self.fixed_tokens())
        summary = context.keep_literals(summary, self.store, self.sid, self._summary_upto)
        summary = filecontext.with_progress(summary, self.store, self.sid, self._summary_upto, min(1600, int(budget * 0.16)))

        def said(ms):
            return [m for m in ms if isinstance(m, HumanMessage) and (m.additional_kwargs or {}).get("lc_source") != "summarization"]
        if said(kept):
            return summary
        mine = said(summarized)
        if mine:
            return context.pin_request(summary, text_of(mine[-1].content))
        # 这一段里没有用户发言：原话在上一份摘要后面附着，接着带下去（新摘要是模型重写的，不一定还留着）
        return context.pin_request(summary, context.pinned(self.as_events(summarized)[0]))

    def on_summary(self, new_messages, manual=False, focus=None, item_history=None, info=None):
        for m in new_messages:
            if isinstance(m, HumanMessage) and (m.additional_kwargs or {}).get("lc_source") == "summarization":
                text = text_of(m.content)
                if text.startswith(SUMMARY_HEAD):
                    text = text[len(SUMMARY_HEAD):].strip()
                payload = {"text": text, "upto_seq": self._summary_upto, **(info or {})}
                if item_history:
                    payload.update(item_history=True, item_batches=item_history["item_batches"])
                    if item_history.get("item_active"):
                        payload["item_active"] = item_history["item_active"]
                if manual:                      # 版本 26：用户打 /compact 要求的，界面上写法不一样
                    payload["manual"] = True
                    if (focus or "").strip():
                        payload["focus"] = focus.strip()[:200]
                self.rt.emit(self.sid, "summary", payload)
                # 压缩前保存：排一次后台回顾（子代理的任务不回顾，request 里会跳过）
                reviewer = getattr(self.rt, "reviewer", None)
                if reviewer is not None:
                    reviewer.request(self.sid, "compress")
                return


def todo_items(todos):
    """TodoListMiddleware 的条目 {content, status: pending|in_progress|completed} → 我们的 {text, status: pending|doing|done}。"""
    out = []
    for t in todos or []:
        if isinstance(t, dict):
            out.append({"text": str(t.get("content") or t.get("text") or ""),
                        "status": TODO_STATUS.get(t.get("status"), t.get("status") if t.get("status") in ("pending", "doing", "done") else "pending")})
    return out


def _tool_name(t):
    if isinstance(t, dict):
        return t.get("name") or (t.get("function") or {}).get("name")
    return getattr(t, "name", None)


def _find_ai(resp):
    msgs = getattr(resp, "result", None)
    if msgs is None and hasattr(resp, "model_response"):
        msgs = getattr(resp.model_response, "result", None)
    if msgs is None and isinstance(resp, AIMessage):
        return resp
    for m in reversed(msgs or []):
        if isinstance(m, AIMessage):
            return m
    return None


def _replace_ai(resp, ai, ai2, *, history=()):
    from langchain.agents.middleware import ModelResponse
    if isinstance(resp, AIMessage):
        return ModelResponse(result=[*history, ai2]) if history else ai2
    if hasattr(resp, "model_response"):          # ExtendedModelResponse
        inner = _replace_ai(resp.model_response, ai, ai2, history=history)
        try:
            return type(resp)(model_response=inner, command=getattr(resp, "command", None))
        except TypeError:
            resp.model_response = inner
            return resp
    msgs = [ai2 if m is ai else m for m in (resp.result or [])]
    return ModelResponse(result=[*history, *msgs], structured_response=getattr(resp, "structured_response", None))
