"""宿主：运行时里新内核的入口。管 SQLite 检查点、任务线程的主循环、子代理、连接器缓存。

任务线程的主循环（Runner.step）每一圈先看检查点和账本，再决定做什么：
  - 有用户插话（账本里有还没交给图的 user_message）→ 补齐没结果的调用，带上新消息开始一次新的运行；
  - 停在中断上（等批准 / 等回答）→ 等用户在界面上做决定，然后用 Command(resume=...) 接着跑；
  - 上次运行没跑完（暂停、模型不可用、程序重启）→ invoke(None) 从检查点接着跑；
  - 都没有 → 看最后一条消息决定 done / idle。
暂停、取消、改要求由 Runtime 设标志，图里的中间件看到后抛 Abort 结束这次运行，回到这里处理。"""
from __future__ import annotations
import inspect, operator, os, sqlite3, threading, time, traceback
from typing import Annotated, TypedDict

from langchain.agents import AgentState
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from .. import context, policy
from ..loop import (VOID_TEXT, DENIED_TEXT, DISABLED_TEXT, denied_text, UNKNOWN_TEXT, TERMINAL, Counters, Shutdown, action_for, cancel_pending,
                    pending_calls, write_result)
from . import models, tools as lgtools, middleware
from .kernel import TaskKernel, Abort, ModelUnavailable, LIMIT_ERRORS

RECURSION_LIMIT = 100000      # 步数由 ModelCallLimitMiddleware 管；LangGraph 默认的 25 个超步不够一圈圈跑


class LedgerState(AgentState, total=False):
    # 和本轮输入一起写进图检查点。进程在 invoke 之前退出时，账本中的输入仍然待投递。
    ledger_user_seq: int


WAL_LIMIT = 64 * 1024 * 1024        # 检查点库的预写日志收回到多大
SHRINK_OVER = 32 * 1024 * 1024      # 库里空出来的地方超过这么多，启动时把文件收小


def _uses_delta(graph):
    """这张图的状态里有没有只存增量的通道（langgraph.channels.DeltaChannel 或它的子类）。看不出来就当有：宁可不清旧检查点。"""
    try:
        channels = list((getattr(graph, "channels", None) or {}).values())
        try:
            from langgraph.channels import DeltaChannel
        except Exception:
            DeltaChannel = ()
        return any(isinstance(channel, DeltaChannel) or "Delta" in type(channel).__name__ for channel in channels)
    except Exception:
        return True


def _db_bytes(path):
    return sum(os.path.getsize(path + tail) for tail in ("", "-wal") if os.path.exists(path + tail))


class Host:
    def __init__(self, rt):
        self.rt = rt
        self.lock = threading.RLock()
        self._saver = None
        self._conn = None
        self._inflight = set()        # (任务 id, 调用 id)：正在本进程里执行的工具调用
        self.mcp = {}
        self._durability = None
        self._delta = False           # 图里有 DeltaChannel 时不清旧检查点（见 prune）
        self._tidied = False          # 启动后的那一次整库清理做过没有
        self._closed = False

    # ---------------- 检查点 ----------------
    def saver(self):
        """SqliteSaver(sqlite3.Connection)。连接跨线程使用，所以 check_same_thread=False。"""
        with self.lock:
            if self._saver is None:
                from langgraph.checkpoint.sqlite import SqliteSaver
                path = os.path.join(self.rt.cfg.home, "checkpoints.db")
                self._conn = sqlite3.connect(path, check_same_thread=False)
                # 版本 38：WAL 之外再加 synchronous=NORMAL（账本库 store.py 一直是这样配的，检查点库以前漏了）。
                # LangGraph 每一步往这个库提交将近 20 次，默认的 FULL 每次提交都要等磁盘落盘：
                # 在 Windows 构建机上量到每次 5.6 毫秒、一步 134 毫秒里 84% 花在这上面；改成 NORMAL 后一步 39 毫秒。
                # 代价（sqlite.org/wal.html、pragma.html 的原话）：库不会坏；断电或系统崩溃时最后几次提交可能回退；
                # 程序自己崩溃或被强行关掉不受影响。丢掉的那几步重启后会按账本补上（见 Runner.step）。
                for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL"):
                    try:
                        self._conn.execute(pragma)
                    except sqlite3.Error:
                        pass
                try:
                    self._conn.execute("PRAGMA journal_size_limit=%d" % WAL_LIMIT)   # 预写日志用过以后收回到这么大
                except sqlite3.Error:
                    pass
                self._saver = SqliteSaver(self._conn)
                if hasattr(self._saver, "setup"):
                    self._saver.setup()
            return self._saver

    # ---------------- 旧检查点（版本 38） ----------------
    def prune(self, sid=None):
        """只留最新的一条检查点和它名下还没并进去的写入，更早的删掉。sid 不给就是所有任务。返回删了几条检查点。

        LangGraph 每走一个节点就存一条检查点，每条都是整份对话状态；create_agent 的图一步要走八九个节点。
        一个对话读了 38 份两万字的文件，检查点库就有 209 MB（352 条，最大一条 1 MB）——按步数的平方涨，
        用上几天就是几个 GB，越用越慢。程序只从最新的一条接着做，从不回看更早的（没有用 get_state_history）。
        LangGraph 的文档（Persistence → Checkpoints growing unboundedly）给的办法就是定期清、只留最新：
        BaseCheckpointSaver.prune(strategy="keep_latest")；SqliteSaver 还没有实现它，这里按同样的规则做。
        - 每个命名空间各留最新的一条（检查点编号按时间递增，SqliteSaver 自己取"最新"也是按编号倒序）；
        - 写入（writes）只删比最新检查点更早的：最新那条名下的待写入是"接着做"要用的，一条不动；
        - 图里用了 DeltaChannel（只存增量、靠回溯祖先还原）时不清——删掉祖先会让状态还原成空的；
        - 清不成（库被占用等）不影响任务，下一步、下一次启动再清。"""
        if self._delta or self._closed:
            return 0
        newest = ("(SELECT MAX(c.checkpoint_id) FROM checkpoints c WHERE c.thread_id = %s.thread_id "
                  "AND c.checkpoint_ns = %s.checkpoint_ns)")
        where, args = ("thread_id = ? AND ", (str(sid),)) if sid is not None else ("", ())
        try:
            with self.saver().cursor() as cur:
                cur.execute("DELETE FROM writes WHERE " + where + "checkpoint_id < " + newest % ("writes", "writes"), args)
                cur.execute("DELETE FROM checkpoints WHERE " + where + "checkpoint_id < "
                            + newest % ("checkpoints", "checkpoints"), args)
                return max(0, cur.rowcount)
        except Exception:
            return 0

    def tidy(self, shrink_over=SHRINK_OVER):
        """启动以后做一次：清掉所有任务的旧检查点；空出来的地方超过 shrink_over 字节，就把库文件收小（VACUUM）。
        以前的版本留下的库可能已经有几个 GB，只删行不收文件的话磁盘还是占着。返回 (删了几条, 收小前字节, 收小后字节)。"""
        path = os.path.join(self.rt.cfg.home, "checkpoints.db")
        if self._delta or self._closed or not os.path.isfile(path):
            return 0, 0, 0
        removed = 0
        try:
            with self.saver().cursor() as cur:
                threads = [row[0] for row in cur.execute("SELECT DISTINCT thread_id FROM checkpoints").fetchall()]
        except Exception:
            threads = []
        for thread in threads:
            # 一个任务一个任务地清，每清完一个就放开库：这时候有任务在跑，它存检查点不用等整库清完
            removed += self.prune(thread)
        before = _db_bytes(path)
        try:
            with self.lock:
                saver = None if self._closed else self._saver
            if saver is None:
                return removed, before, before
            with saver.lock:
                page = saver.conn.execute("PRAGMA page_size").fetchone()[0]
                free = saver.conn.execute("PRAGMA freelist_count").fetchone()[0]
                if page * free > shrink_over:
                    saver.conn.commit()
                    saver.conn.execute("VACUUM")
                saver.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        return removed, before, _db_bytes(path)

    def tidy_once(self):
        """第一次有任务跑起来之前，在后台线程里做一次 tidy（不拖慢启动；失败了不影响任务）。"""
        with self.lock:
            if self._tidied:
                return
            self._tidied = True
        threading.Thread(target=self.tidy, name="checkpoint-tidy", daemon=True).start()

    def close(self):
        with self.lock:
            self._closed = True           # 后台清理线程看到它就收手，不在退出以后重新把库打开
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
            self._conn = self._saver = None

    # ---------------- 手动整理（docs/指令和主题.md 1.3） ----------------
    def cannot_reset(self):
        """手动整理后要删掉这个任务的检查点。做不到时返回原因（中文），做得到返回 ""。"""
        try:
            saver = self.saver()
        except Exception as e:
            return "新内核的检查点打不开，不能手动整理：%s" % e
        if not callable(getattr(saver, "delete_thread", None)):
            return "新内核的检查点不支持删除（langgraph-checkpoint 版本太旧），不能手动整理"
        return ""

    def reset_thread(self, sid):
        """账本里写下摘要之后调用：删掉检查点，下次运行从账本（摘要 + 之后的发言）重新装载。"""
        self.saver().delete_thread(sid)

    def compact_llm(self):
        """手动整理用的模型客户端（要有 agent.llm 的 chat 接口，context.compress 用它）。
        运行时带了自定义 llm_factory（测试、--mock）时：给的是 chat 接口的对象就直接用，LangChain 模型包一层；
        否则用过渡内核的 OpenAIClient（按端点配置，带换台）。"""
        if getattr(self.rt, "llm_factory_custom", False):
            obj = self.rt.llm_factory()
            if callable(getattr(obj, "chat", None)):
                return obj
            return models.ChatAdapter(obj)
        from ..llm import OpenAIClient
        return OpenAIClient(self.rt.cfg, self.rt)

    # ---------------- 执行中的调用 ----------------
    def set_inflight(self, sid, cid, on):
        with self.rt.cv:
            if on:
                self._inflight.add((sid, cid))
            else:
                self._inflight.discard((sid, cid))
            self.rt.cv.notify_all()

    def is_inflight(self, sid, cid):
        return (sid, cid) in self._inflight

    def wait_inflight(self, sid, cid, kernel):
        with self.rt.cv:
            while (sid, cid) in self._inflight:
                if self.rt.closing:
                    raise Abort("shutdown")
                self.rt.cv.wait(0.2)

    # ---------------- 建图 ----------------
    def build_graph(self, kernel, checkpointer):
        from langchain.agents import create_agent
        main, fallbacks, summary = models.build(self.rt, kernel)
        graph = create_agent(model=main, tools=lgtools.to_langchain(kernel), system_prompt=kernel.system,
                             middleware=middleware.build(kernel, main, fallbacks, summary),
                             state_schema=LedgerState, checkpointer=checkpointer, name="sub_agent" if kernel.sub else "agent")
        if _uses_delta(graph):
            self._delta = True
        if checkpointer is not None:
            self.tidy_once()
        return graph

    def invoke_kwargs(self, graph):
        """durability="sync"：每一步的检查点写完再往下走（LangGraph 1.x 的参数；没有就不传）。"""
        if self._durability is None:
            try:
                self._durability = "durability" in inspect.signature(graph.invoke).parameters
            except (TypeError, ValueError):
                self._durability = False
        return {"durability": "sync"} if self._durability else {}

    def drive(self, graph, kernel, inp, cfg):
        """图的一段执行抵达框架的递归保护线，只有继续取得进展才从同步检查点换段。"""
        from langgraph.errors import GraphRecursionError
        from ..persistent import progressed
        thread = ((cfg or {}).get("configurable") or {}).get("thread_id")
        while True:
            before = kernel.store.last_seq()
            try:
                try:
                    return graph.invoke(inp, cfg, **self.invoke_kwargs(graph))
                finally:
                    # 这一段跑完（做完、停下、等批准、出错都算）：只留最新的一条检查点。跑的过程中每问一次模型也清一次（kernel）
                    if thread:
                        self.prune(thread)
            except GraphRecursionError:
                # 员工指定的模型 / 工具硬上限不能通过重置 run_limit 绕过。
                if (kernel.budget("sub_agent_steps" if kernel.sub else "max_steps")
                        or kernel.budget("max_tool_calls") or not progressed(kernel.store, kernel.sid, before)):
                    raise
                snap = graph.get_state(cfg)
                if not snap.next or pending_interrupts(snap):
                    return
                kernel.check_flags()
                kernel.ctx.emit("run_continued", {"reason": "checkpoint"})
                inp = None

    # ---------------- 入口 ----------------
    def run_task(self, sid, lv):
        try:
            r = Runner(self, sid, lv)
        except models.NoModel as e:
            self.rt.emit(sid, "error", {"text": str(e)})
            self.rt._end(sid, "paused", "模型不可用：%s" % e)
            return
        r.run()

    def mcp_tools(self, ctx):
        return lgtools.mcp_tools(self, ctx)

    def reset_mcp(self):
        with self.lock:
            self.mcp.clear()

    def run_review(self, system, user_text, apply):
        """后台回顾（docs/记忆设计.md 5.3）：create_agent 只带 memory 一个工具，最多问 4 次模型，不带检查点。
        apply(action, target, content, old_text) -> str 由 review.py 提供，两个内核共用；错误文字原样回给模型。
        模型调用失败时异常向外抛，由 review.py 记失败次数。"""
        from ..review import MAX_ROUNDS
        spec = self.rt.reviewer.memory_spec()         # 开着画像时 target 多一个 profile

        def run(**kwargs):
            return apply(kwargs.get("action"), kwargs.get("target"), kwargs.get("content"), kwargs.get("old_text"))
        self.run_review_tools(system, user_text, [(spec, run)], MAX_ROUNDS, "memory_review")

    def run_review_tools(self, system, user_text, tools, rounds, name):
        """后台回顾的通用版（版本 27 起技能回顾也用）：tools 是 [(工具定义, 处理函数(**参数) -> 给模型看的文字)]。
        create_agent 带这几个工具，最多问 rounds 次模型，不带检查点。"""
        from langchain.agents import create_agent
        from langchain.agents.middleware import ModelCallLimitMiddleware
        from langchain_core.tools import StructuredTool
        from ..tools import validate

        def wrap(spec, fn):
            def run(**kwargs):
                extra = [k for k in kwargs if k not in spec.props]
                err = ("不认识的参数 %s" % "、".join(extra)) if extra else validate(spec.schema(), kwargs)
                if err:
                    return "参数有误：%s。请改正后重试。" % err
                return fn(**kwargs)
            run.__name__ = "run_%s_%s" % (name, spec.name)
            return StructuredTool(name=spec.name, description=spec.desc, args_schema=spec.schema(), func=run)
        # exit_behavior="end"：到了次数就正常结束这次运行（不抛错），和过渡内核的小循环一致
        graph = create_agent(model=models.review_model(self.rt), tools=[wrap(sp, fn) for sp, fn in tools], system_prompt=system,
                             middleware=[ModelCallLimitMiddleware(run_limit=rounds, exit_behavior="end")], name=name)
        graph.invoke({"messages": [HumanMessage(content=user_text)]}, {"recursion_limit": 4 * rounds + 4})

    def run_subagent(self, ctx, task):
        """子代理作为工具（LangChain 文档推荐的写法）：另建一个只有只读工具的 create_agent，
        在当前线程里同步跑完，返回它最后的回复。子代理在账本里是一个 kind="sub" 的任务。"""
        if ctx.is_sub:
            from ..tools import ToolError
            raise ToolError("子代理不能再派子代理")
        status, report, stop = self._sub_one(ctx, task)
        if stop is not None:
            raise stop
        return report

    def _sub_one(self, ctx, task, index=0, prog=None):
        """子图按子会话单独同步落盘。图与父级隔离，父工具恢复时按原序号重新汇合。"""
        import contextvars
        from .. import delegation
        rt, store = self.rt, self.rt.store
        sub, reason = rt.claim_child(ctx, index, task)
        if reason:
            return "stopped", "", Abort(reason)
        if prog is not None:
            prog.started(index)
        sid = sub["id"]
        if sub["status"] == "done":
            return "done", delegation.last_report(store, sid), None

        def resume():
            parent = getattr(getattr(ctx, "kernel", None), "ctl", ctx.sid)
            k = TaskKernel(self, sid, sub=True, ctl=parent, counters=Counters())
            graph = self.build_graph(k, self.saver())
            cfg = {"configurable": {"thread_id": sid}, "recursion_limit": RECURSION_LIMIT}
            snap = graph.get_state(cfg)
            messages = (snap.values or {}).get("messages")
            if messages and not snap.next:
                return     # 最终回复和检查点都已落盘，只差提交结果
            start = None if messages else {"messages": [HumanMessage(content=task, id="sub-" + sid)]}
            self.drive(graph, k, start, cfg)

        status, reason = "done", None
        try:
            contextvars.Context().run(resume)
        except Abort as e:
            if e.kind == "stop":
                status, reason = e.status or "paused", e.reason
            elif e.kind in ("restart",):
                status, reason = "cancelled", "主任务的要求已变更"
            else:
                if e.kind != "shutdown":
                    rt.set_status(sid, "paused" if e.kind == "pause" else "cancelled",
                                  {"pause": "用户暂停", "stale": "主任务的要求已变更"}.get(e.kind))
                return "stopped", "", e
        except (ModelUnavailable, models.NoModel) as e:
            rt.emit(sid, "error", {"text": str(e)})
            status, reason = "paused", "模型不可用：%s" % e
        except Exception as e:
            if type(e).__name__ in LIMIT_ERRORS:
                status, reason = "paused", "步数用尽"
            else:
                raise
        rt.set_status(sid, status, reason)
        return delegation.outcome(store, sid, status)

    def run_subagents(self, ctx, tasks, n, prog):
        """同时派几个子代理（版本 26）：用 LangGraph 自己的扇出——一张小图，START 用 Send 给每个子任务派一个 child 节点，
        同一步里的节点由 LangGraph 并行执行，max_concurrency 管同时跑几个；结果用 reducer 收回来。不自己写线程池。
        每个 child 里跑的还是那张只有只读工具的 create_agent 图。"""
        from langgraph.graph import StateGraph, START, END
        from langgraph.types import Send
        stops = []

        def route(state):
            return [Send("child", {"i": i, "task": t}) for i, t in enumerate(state["tasks"])]

        def child(arg):
            i, task = arg["i"], arg["task"]
            try:
                status, report, stop = self._sub_one(ctx, task, i, prog)
            except Exception as e:
                traceback.print_exc()
                status, report, stop = "failed", "子代理出错了：%s" % e, None
            if stop is not None:
                stops.append(stop)          # 不在节点里抛：等别的子代理也停下，再由下面统一往上抛
            prog.finished(i, status)
            return {"results": [{"i": i, "task": task, "status": status, "report": report}]}

        g = StateGraph(SubFan)
        g.add_node("child", child)
        g.add_conditional_edges(START, route, ["child"])
        g.add_edge("child", END)
        # 在一个干净的上下文里跑：这张小图和里面的子代理都不接主任务那张图的检查点和回调
        # 派工的对应关系在动作账本，各个子图自己保存进度，不复用父图的检查点命名空间。
        import contextvars
        fan = g.compile()
        out = contextvars.Context().run(lambda: fan.invoke({"tasks": list(tasks), "results": []},
                                                           {"max_concurrency": int(n), "recursion_limit": 8}))
        if stops:
            raise stops[0]
        rows = sorted(out.get("results") or [], key=lambda r: r["i"])
        return [{"task": r["task"], "status": r["status"], "report": r["report"]} for r in rows]


class SubFan(TypedDict):
    """子代理扇出那张小图的状态：要派的子任务；各个 child 节点交回来的结果（用加法合并）。
    放在模块这一层：文件开头有 from __future__ import annotations，LangGraph 要按名字解析这里的类型。"""
    tasks: list
    results: Annotated[list, operator.add]


def pending_interrupts(snap):
    """StateSnapshot 上的中断。新版本有 snap.interrupts；老版本在 snap.tasks[i].interrupts 里。"""
    out, seen = [], set()
    items = list(getattr(snap, "interrupts", None) or ())
    for t in getattr(snap, "tasks", None) or ():
        items += list(getattr(t, "interrupts", None) or ())
    for it in items:
        key = getattr(it, "id", None) or id(it)
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out


def resume_command(intr, value):
    iid = getattr(intr, "id", None)
    return Command(resume={iid: value}) if iid else Command(resume=value)


class Runner:
    """一个任务线程。和旧内核的 loop.Runner 一样由 Runtime._run 启动，结束时通过 rt._end 落状态。"""

    def __init__(self, host, sid, lv):
        self.host, self.rt, self.store = host, host.rt, host.rt.store
        self.sid, self.lv = sid, lv
        self.kernel = TaskKernel(host, sid, counters=lv)
        self.graph = host.build_graph(self.kernel, host.saver())
        self.config = {"configurable": {"thread_id": sid}, "recursion_limit": RECURSION_LIMIT}
        self._last = None
        self._same = 0
        self._nudged = None

    def run(self):
        while True:
            r = self.step()
            if r is None:
                continue
            status, reason = r
            if self.rt._end(self.sid, status, reason):
                return status

    # ---------------- 一圈 ----------------
    def step(self):
        rt, lv, sid = self.rt, self.lv, self.sid
        if rt.closing:
            raise Shutdown()
        if lv.cancel:
            cancel_pending(rt, sid)
            return ("cancelled", None)
        if lv.pause:
            return ("paused", "用户暂停")
        snap = self.graph.get_state(self.config)
        values = getattr(snap, "values", None) or {}
        msgs = values.get("messages") or []
        nxt = tuple(getattr(snap, "next", ()) or ())
        intrs = pending_interrupts(snap)
        if "ledger_user_seq" in values:
            self.kernel.fed = values["ledger_user_seq"]
        else:
            # 早期版本只在账本存 lg_fed。已结束的旧图可能先标过下一句，却没来得及把它写进图。
            self.kernel.fed = self.kernel.legacy_fed
            if self.kernel.fed and msgs and not nxt and not intrs and isinstance(msgs[-1], AIMessage):
                answers = self.store.events(sid, types=("assistant_message",))
                last_answer = answers[-1]["seq"] if answers else 0
                self.kernel.fed = min(self.kernel.fed, last_answer)
        # 防空转：同一个检查点、同样的待办连续出现，说明没有进展
        key = (str(((getattr(snap, "config", None) or {}).get("configurable") or {}).get("checkpoint_id")), nxt,
               tuple(getattr(i, "id", "") for i in intrs), len(self.kernel.unfed()))
        self._same = self._same + 1 if key == self._last else 0
        self._last = key
        if self._same >= 3:
            rt.emit(sid, "error", {"text": "新内核没有进展（检查点停在 %s），先停下来。" % (nxt,)})
            return ("paused", "内核状态异常")
        if not msgs and not nxt and not intrs:
            return self.first_run()
        if self.kernel.unfed():
            return self.invoke(self.feed(msgs))
        if intrs:
            return self.on_interrupt(intrs[0], msgs)
        if nxt:
            return self.invoke(None)
        last = msgs[-1]
        if isinstance(last, AIMessage) and not last.tool_calls:
            return ("done", None)
        fill = self.kernel.reconcile(msgs)
        if fill:
            return self.invoke({"messages": fill})
        # 程序是在"工具结果已经落下、这一步的检查点还没写完"的时候被强行关掉的：图里看不到下一步，
        # 最后一条是工具结果。让图自己接着走，它会把已经落下的结果接上，再去问模型（版本 37：Windows 上落盘慢，
        # 这个空当大，重启后点继续时常遇到，以前要报错让人再点一次）。同一个检查点只这样推一次，
        # 推了还在原地，下面照旧停下来让人看到。
        if isinstance(last, ToolMessage) and self._nudged != key:
            self._nudged = key
            return self.invoke(None)
        # 图已经结束，但最后一条不是模型的最终回复（理论上不会发生）：停下来让人看到，而不是悄悄结束
        rt.emit(sid, "error", {"text": "新内核停在了一条%s消息之后，没有继续问模型。点继续会重新问一次。" % getattr(last, "type", "")})
        return ("paused", "内核状态异常")

    def first_run(self):
        """图为空也可能是仅恢复了账本。当前轮的计划先按原调用 ID 进入审批，不能当成旧内核的过期请求。"""
        events = self.store.events(self.sid)
        chat = [e for e in events if e["type"] in context.CHAT_TYPES]
        if not chat:
            return ("idle", None)
        last = chat[-1]
        revision = self.kernel.session()["revision"]
        if (last["type"] == "assistant_message" and not last["payload"].get("tool_calls")
                and (not self.kernel.unfed() or
                     (last["revision"] == revision and last["payload"].get("lg_input_id")))):
            return ("done", None)
        users = [e["seq"] for e in chat if e["type"] == "user_message"]
        if users:
            self.kernel.fed = max(users)
        plan, pending = pending_calls(chat)
        if (pending and users and plan["seq"] > self.kernel.fed and plan["revision"] == revision
                and plan["payload"].get("lg_input_id")):
            # 重建到该次推理之前。saved_reply 会交回已落盘的提案，依旧走 gate、审批、动作
            # 查重与结果未知判定。用户改变要求时不进入此分支。严禁直接调用工具或复制授权。
            prefix = [e for e in events if e["seq"] < plan["seq"]]
            msgs = [models.from_openai(m) for m in context.project(prefix, for_graph=True)]
            input_id = plan["payload"]["lg_input_id"]
            if msgs and (msgs[-1].id == input_id or msgs[-1].type == "tool"):
                msgs[-1].id = input_id
                return self.invoke({"messages": msgs, "ledger_user_seq": self.kernel.fed})
        self.settle_legacy(events)
        events = self.store.events(self.sid)
        msgs = [models.from_openai(m) for m in context.project(events, for_graph=True)]
        if not msgs:
            return ("idle", None)
        return self.invoke({"messages": msgs, "ledger_user_seq": self.kernel.fed})

    def settle_legacy(self, events):
        """旧内核留下的、没有结果的调用：按旧规则补上结果（执行中 → 结果未知；做完了 → 照抄；其他 → 作废）。"""
        store, sid = self.store, self.sid
        _, pend = pending_calls(events)
        for c in pend:
            a = action_for(store, sid, c["id"])
            if a and a["state"] == "running":
                from ..tools.office_checkpoint import reconcile
                a = reconcile(self.kernel.ctx, a, c, reenter=False)
            if a and a["state"] == "running":
                store.set_action(a["id"], "unknown")
                store.audit(sid, a, "恢复", "结果未知")
                write_result(self.rt, sid, c, False, UNKNOWN_TEXT, a["id"])
            elif a and a["state"] in ("done", "failed"):
                r = a["result"] or {}
                write_result(self.rt, sid, c, r.get("ok", a["state"] == "done"), r.get("content", ""), a["id"],
                             truncated=r.get("truncated"))
            else:
                if a and a["state"] not in TERMINAL:
                    store.set_action(a["id"], "voided")
                write_result(self.rt, sid, c, False, VOID_TEXT, a["id"] if a else None)

    def feed(self, msgs):
        """带上新消息开始一次新的运行。之前停在半路的节点（等批准、等回答、模型调用被打断）由 LangGraph 丢弃，
        没结果的调用先按账本补齐，保证消息序列合法。"""
        unfed = self.kernel.unfed()
        out = self.kernel.reconcile(msgs)
        for e in unfed:
            message = models.human_from_event(e["payload"])
            message.id = f"ledger-user-{e['seq']}"
            out.append(message)
        if unfed:
            self.kernel.fed = unfed[-1]["seq"]
        return {"messages": out, "ledger_user_seq": self.kernel.fed}

    def invoke(self, inp):
        rt = self.rt
        if rt.store.session(self.sid)["status"] != "running":
            rt.set_status(self.sid, "running")
        try:
            self.host.drive(self.graph, self.kernel, inp, self.config)
        except Abort as e:
            if e.kind == "shutdown":
                raise Shutdown()
            if e.kind == "stop":
                return (e.status or "paused", e.reason)
            return None              # pause / cancel / restart：回到 step 开头按标志和账本处理
        except (ModelUnavailable, models.NoModel) as e:
            rt.emit(self.sid, "error", {"text": str(e)})
            return ("paused", "模型不可用：%s" % e)
        except Exception as e:
            if type(e).__name__ in LIMIT_ERRORS:
                steps = context.step_limit(self.kernel.budget("max_steps"),
                                           context.turn_is_deep(self.store.events(self.sid)))
                rt.emit(self.sid, "notice", {"text": "已经连续执行了 %d 步，先停下来。看一下进展，需要的话点继续。" % steps})
                return ("paused", "步数用尽")
            raise
        return None

    # ---------------- 中断 ----------------
    def on_interrupt(self, intr, msgs):
        v = getattr(intr, "value", None)
        if isinstance(v, dict) and v.get("kind") == "question":
            return self.on_question(intr, v, msgs)
        if isinstance(v, dict) and "action_requests" in v:
            return self.on_approval(intr, v, msgs)
        self.rt.emit(self.sid, "error", {"text": "新内核停在一个不认识的中断上：%r" % (v,)})
        return ("paused", "内核状态异常")

    def _wait(self, status, ready):
        """等人：批准或回答。ready() 为真就返回 True；暂停、取消、插话返回 False（回到 step 开头处理）。"""
        rt, lv = self.rt, self.lv
        t0 = time.time()
        try:
            with rt.cv:
                while True:
                    if rt.closing:
                        raise Shutdown()
                    if lv.cancel or lv.pause or self.kernel.unfed():
                        return False
                    if ready():
                        return True
                    if rt.store.session(self.sid)["status"] != status:
                        rt.set_status(self.sid, status)
                    rt.cv.wait(30)
        finally:
            lv.waited += time.time() - t0

    def on_approval(self, intr, v, msgs):
        k, store, sid = self.kernel, self.store, self.sid
        ai = None
        for m in reversed(msgs):
            if isinstance(m, AIMessage):
                ai = m
                break
        gated = [c for c in (ai.tool_calls if ai else []) if k.asked(c.get("id"))]
        reqs = v.get("action_requests") or []
        if len(gated) != len(reqs):
            self.rt.emit(sid, "error", {"text": "批准状态和检查点对不上（%d 对 %d），先停下来。" % (len(gated), len(reqs))})
            return ("paused", "内核状态异常")
        if all(k.result_of(c["id"]) is not None for c in gated):
            # 这些调用已经有结果（例如任务被取消过）：不再恢复这次中断，补齐后带着结果接着问模型
            return self.invoke({"messages": k.reconcile(msgs)})

        def decided():
            acts = [action_for(store, sid, c["id"]) for c in gated]
            for a in acts:
                # 同一批里用户对某个工具点了"以后都允许"：同工具的其他待批准一并放行（删除除外）。
                # 旧内核逐个处理，后面的那个根本不会问；这里批准请求是一起发出的，所以补上这一步
                if a is not None and a["state"] == "awaiting" and not policy.always_asks(a["risk"]) \
                        and policy.setting_allows(store.tool_setting(a["tool"]), a["risk"]):
                    store.set_action(a["id"], "approved")
                    self.rt.emit(sid, "approval_decided", {"action_id": a["id"], "allow": True, "always": False})
                    a["state"] = "approved"
            return all(a is not None and a["state"] != "awaiting" for a in acts)
        if not self._wait("waiting_approval", decided):
            return None
        s = store.session(sid)
        decisions = []
        for c in gated:
            a = action_for(store, sid, c["id"])
            if a["state"] == "approved" and a["revision"] == s["revision"]:
                decisions.append({"type": "approve"})
                continue
            text = denied_text(a.get("risk")) if a["state"] == "denied" else VOID_TEXT
            if a["state"] == "denied" and (a.get("result") or {}).get("by") == "setting":
                text = DISABLED_TEXT
            elif a["state"] == "denied":
                store.audit(sid, a, "用户拒绝", "未执行")
            elif a["state"] not in TERMINAL:
                store.set_action(a["id"], "voided")
                store.audit(sid, a, "作废", "批准已失效")
            if k.result_of(c["id"]) is None:
                info = k.call_info(c["id"])
                k.write_result(c["id"], info["entry"].get("name") if info else c.get("name"), False, text, a["id"])
            decisions.append({"type": "reject", "message": text})
        return self.invoke(resume_command(intr, {"decisions": decisions}))

    def on_question(self, intr, v, msgs):
        k, store, sid = self.kernel, self.store, self.sid
        cid = v.get("call_id")
        if k.result_of(cid) is not None:
            return self.invoke({"messages": k.reconcile(msgs)})
        box = {}

        def answered():
            for e in reversed(store.events(sid, types=("answer",))):
                if e["payload"].get("call_id") == cid:
                    box["text"] = e["payload"].get("text") or ""
                    return True
            return False
        if not self._wait("waiting_input", answered):
            return None
        return self.invoke(resume_command(intr, {"kind": "answer", "call_id": cid, "text": box["text"]}))
