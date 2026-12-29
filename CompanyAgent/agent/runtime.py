"""运行时：管任务线程、事件推送、批准、恢复、定时器和连接器。"""
from __future__ import annotations
import json, os, queue, threading, time, traceback
from .store import Store, new_id
from .skills import Skills
from .scheduler import Scheduler
from . import tools as toolreg
from .loop import Runner, Counters, Shutdown, Interrupt, action_for, cancel_pending, open_question, pending_calls, write_result


class Live(Counters):
    """一个任务在内存里的运行状态。标志位和计数只在本进程有效，重启后从账本重新开始。"""

    def __init__(self):
        super().__init__()
        self.alive = False        # 是否有线程在跑
        self.thread = None
        self.kick = False         # 线程在跑时又有新情况（新消息、继续）：结束前要再看一眼账本
        self.pause = False
        self.cancel = False
        self.llm_cancel = None    # 主模型或整理调用的取消事件
        self.sub_cancels = set()  # 同一主会话可能有多个子模型请求
        self.tool_cancels = set()  # 连接器的请求独立取消，不能断掉其他会话的共享客户端
        self.llm = None           # 一个任务用一个模型客户端，粘在同一个端点上
        self.compacting = False   # 正在后台手动整理（docs/指令和主题.md 1.3）
        self.compact_since = None
        self.auto_compact_since = None
        self.start_after = False  # 整理期间来了新消息或"继续"：整理完再启动
        self.compact_req = None   # 运行中用户要求整理（版本 26）：{"focus", "before", "t0"}；内核在下一次问模型之前动手
        self.toolset = None       # 正在跑的那次运行带了哪些工具组（agent/toolsets.py），/状态 用
        self.handoff_click = threading.Lock()   # 同一对话的卡片按钮串行过钩子，别的对话照常工作
        self.restart_after_handback = False


    def register_model(self, event, sub):
        if sub:
            self.sub_cancels.add(event)
        else:
            self.llm_cancel = event

    def unregister_model(self, event):
        self.sub_cancels.discard(event)
        if self.llm_cancel is event:
            self.llm_cancel = None

    def interrupt_models(self):
        """持有 Runtime.cv 时调用。不能让最后注册的请求覆盖其余子代理。"""
        if self.llm_cancel is not None:
            self.llm_cancel.set()
        for event in self.sub_cancels:
            event.set()
        for event in self.tool_cancels:
            event.set()


class SubProgress:
    """推送子任务进度。自动拆分的任务在每组结束后存一次，重连可见。"""

    def __init__(self, rt, sid, call_id, total, automatic=False):
        self.rt, self.sid, self.call_id, self.total = rt, sid, call_id, total
        self.automatic = automatic
        self.lock = threading.Lock()
        self.running, self.done, self.bad = set(), 0, 0

    def text(self):
        if self.automatic:
            bits = ["已完成 %d/%d 组" % (self.done, self.total)]
            if self.running:
                bits.append("%d 组在读" % len(self.running))
            if self.bad:
                bits.append("%d 组中断" % self.bad)
            return "，".join(bits)
        bits = []
        if self.done:
            bits.append("%d 个做完" % self.done)
        if self.bad:
            bits.append("%d 个没成" % self.bad)
        if self.running:
            bits.append("%d 个在查" % len(self.running))
        waiting = self.total - self.done - self.bad - len(self.running)
        if waiting > 0:
            bits.append("%d 个排着" % waiting)
        return "%d 个助手：%s" % (self.total, "，".join(bits))

    def _push(self, save=False):
        try:
            self.rt.emit(self.sid, "tool_progress", {"call_id": self.call_id, "text": self.text()}, store=save)
        except Exception:
            pass

    def started(self, i):
        with self.lock:
            self.running.add(i)
            self._push()

    def finished(self, i, status):
        with self.lock:
            if i not in self.running:
                return  # 还没领到的组没有执行，不计为中断
            self.running.discard(i)
            if status == "done":
                self.done += 1
            else:
                self.bad += 1
            self._push(save=self.automatic)


class Busy(Exception):
    """对话正在运行或正在整理，不能做这个操作（接口回 409）。"""



def setup_smoke_failed(app_dir):
    """setup/check_env.py --smoke 记下的新内核自检结果（.tools/setup-state.json）。
    没通过、而且是用现在这个 Python 版本测的：返回一句话的原因；通过了、没测过、或者测的是别的 Python：返回 ''。"""
    import platform
    try:
        with open(os.path.join(app_dir, ".tools", "setup-state.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return ""
    if not isinstance(st, dict) or st.get("lg_smoke") not in ("fail", "timeout", "error"):
        return ""
    if st.get("lg_smoke_python") and st.get("lg_smoke_python") != platform.python_version():
        return ""
    return str(st.get("lg_smoke_detail") or st.get("lg_smoke"))[:200]

def _midnight():
    """本机今天零点的时间戳。"""
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


class Runtime:
    def __init__(self, cfg, llm_factory=None, app_dir=None, review_llm_factory=None):
        self.cfg = cfg
        self.app_dir = app_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # 文字识别认过的结果、旧格式转好的文件放这里（版本 33，agent/ocr.py）：同一个文件不用重认
        from . import ocr
        ocr.CACHE_DIR = os.path.join(cfg.home, "cache", "ocr")
        self.store = Store(cfg.home)
        toolreg.load_all()
        # 公司共享目录（docs/借鉴开源项目.md 第 5 节）：先用本机上次同步的缓存把下发的设置叠加上（不碰共享盘，很快），
        # 再起技能库；真正去共享目录里看在下面 shared.start() 的后台线程里做
        from .shared import SharedService
        self.shared = SharedService(self)
        # 技能三个来源：内置 · 公司（共享目录在本机的缓存）· 本机。同名时内置的优先（原来的规矩），其余后面的盖前面的（本机 > 公司）
        self.skills = Skills([(os.path.join(self.app_dir, "skills"), "builtin"),
                              (self.shared.skills_dir(), "shared"),
                              (os.path.join(cfg.home, "skills"), "user")])
        self.llm_factory_custom = llm_factory is not None     # 测试和演示模式自带假模型
        if llm_factory is None:
            from .llm import OpenAIClient
            llm_factory = lambda: OpenAIClient(cfg, self)   # noqa: E731
        self.llm_factory = llm_factory
        # 后台回顾用的模型：传了就用；调用方自带了模型却没给回顾的，回顾不运行（免得吃掉测试的假模型脚本）；
        # 两个都没传，用默认的 OpenAIClient（新内核用端点配置建 ChatOpenAI）
        self.review_custom = review_llm_factory is not None
        if review_llm_factory is None and not self.llm_factory_custom:
            from .llm import OpenAIClient
            review_llm_factory = lambda: OpenAIClient(cfg)   # noqa: E731
        self.review_llm_factory = review_llm_factory
        self._choose_kernel()
        self.mock = False
        # 一把锁管所有任务的状态切换；等待批准、等待回答都在它的 Condition 上睡
        self.cv = threading.Condition(threading.RLock())
        self.lives = {}
        self.closing = False
        self.handoff_epoch = new_id("boot_")
        self._subs = []
        self._sub_lock = threading.Lock()
        # 事件只做失效通知，前端重新读取生效值，不广播配置内容或密钥。
        cfg.on_change = lambda: self.emit(None, "settings_changed", {}, store=False)
        self._mcp = {}
        self._mcp_lock = threading.Lock()
        # 模型能力和功能开关（docs/操控电脑.md 第 1、7 节）；浏览器（第 2 节）用到时才启动
        from .capability import Capabilities
        self.caps = Capabilities(self)
        self.browser = None
        from .hooks import Hooks
        self.hooks = Hooks(self)    # 钩子（docs/钩子.md）
        from .msgqueue import MessageQueue
        self.mq = MessageQueue(self)   # 这一轮没做完时又发来的话先排着（docs/进度和排队.md）
        self.http_port = None       # 服务起来后由 server 填上：浏览器永远不许打开这个端口
        self.caps.start()
        # 资料库（docs/两种模式.md 第 2 节）：有资料库时起后台收录线程（接着做没做完的，并同步一遍）
        from .kb import KBService
        self.kb = KBService(self)
        self.kb.start()
        self.shared.start()           # 配了共享目录才起后台线程：启动时看一遍，之后每 shared.sync_minutes 分钟看一遍
        from .review import Reviewer
        self.reviewer = Reviewer(self)
        self.scheduler = Scheduler(self)
        self.scheduler.start()
        # 多端接入（版本 28）：这里只建出来；真正去连各个聊天平台在 agent/__main__.py 启动服务以后（测试里不连）
        from .gateway import Gateway
        self.gateway = Gateway(self)

    # ---------------- 默认空间 ----------------
    DEFAULT_WS_NAME = "默认"

    def ensure_default_workspace(self):
        """没有默认空间就建一个（docs/聊天为主的界面.md 1.1），返回它。
        只由 agent/__main__.py 在启动服务前调用；测试直接构造 Runtime 时不会多出一个工作区。"""
        from . import config as config_mod
        store = self.store
        fallback = os.path.join(self.cfg.home, "files")
        ws = store.default_workspace()
        if ws is not None:
            conf = self.cfg.get("default_folder")
            want = config_mod.default_folder(self.cfg) if isinstance(conf, str) and conf.strip() else None
            # 设置里另指了默认文件夹：换过去（建不了就保持原样）
            if want and not _same_path(want, ws["path"]) and _make_dir(want):
                store.x("UPDATE workspaces SET path=? WHERE id=?", (os.path.realpath(want), ws["id"]))
                return store.workspace(ws["id"])
            _make_dir(ws["path"])          # 文件夹被删了就补建；建不了也不影响启动
            return ws
        path = config_mod.default_folder(self.cfg)
        if not _make_dir(path):
            path = fallback
            if not _make_dir(path):
                raise RuntimeError("建不了默认文件夹：%s" % path)
        return store.add_workspace(self.DEFAULT_WS_NAME, os.path.realpath(path), is_default=True)

    # ---------------- 内核 ----------------
    def _choose_kernel(self):
        """按配置 kernel 选执行内核：auto（默认）装了 LangChain / LangGraph 就用新内核，否则用过渡内核；
        langgraph 用不了就报错；builtin 一直用过渡内核。界面读 /api/state 的 kernel 和 kernel_notice
        （提示只在设置页和 /状态 里显示，不再往对话里发）。"""
        want = str(self.cfg.get("kernel") or "auto").strip().lower()
        if want not in ("auto", "langgraph", "builtin"):
            want = "auto"
        self.kernel_name = "builtin"
        self.kernel_notice = None
        self.kernel_why = ""
        self.lg = None
        if want == "builtin":
            return
        from . import lg
        ok, why = lg.available()
        if ok and want == "auto":
            # setup/install.sh 装完会在这台电脑上跑一遍新内核自检（setup/check_env.py --smoke）。没通过就先用过渡内核：
            # 新内核还没在真机上验证过，不能让它一出问题就整个用不了。设置里明确写 kernel=langgraph 时不管这个
            bad = setup_smoke_failed(self.app_dir)
            if bad:
                self.kernel_notice = ("新内核在这台电脑上的自检没通过（%s），先用过渡内核。详情见 setup/新内核自检.txt；"
                                      "修好以后运行 bash setup/install.sh --force 重新检查。" % bad)
                self.kernel_why = bad
                return
        if ok:
            from .lg.host import Host
            self.lg = Host(self)
            self.kernel_name = "langgraph"
            return
        if want == "langgraph":
            raise RuntimeError("设置里指定使用 LangChain / LangGraph 内核，但它现在用不了：%s。重新自动安装：bash start.sh --setup（Windows：start.bat --setup）" % why)
        self.kernel_notice = lg.NOTICE
        self.kernel_why = why

    # ---------------- 事件 ----------------
    def emit(self, sid, etype, payload, store=True, revision=None):
        """写账本并推给订阅者；store=False 只推不写（流式片段）。"""
        if store:
            ev = self.store.add_event(sid, etype, payload, revision)
            if etype in ("user_message", "assistant_message", "status"):
                self.store.x("UPDATE sessions SET updated=? WHERE id=?", (time.time(), sid))
            return self._publish_stored(ev)
        ev = {"seq": None, "session_id": sid, "revision": None, "type": etype, "payload": payload, "ts": time.time()}
        return self._push(ev)

    def _publish_stored(self, ev):
        """账本已提交，才通知订阅者和后台钩子。"""
        if ev["type"] in ("status", "artifact"):
            try:
                self.hooks.on_event(ev)
            except Exception:
                traceback.print_exc()
        self._push(ev)
        if ev["type"] == "assistant_message" and (ev["payload"] or {}).get("page_note"):
            from . import scanread
            try:
                scanread.publish(self, ev)
            except Exception:
                traceback.print_exc()      # 进度推送失败不能重跑已经提交的翻页
        if ev["type"] == "assistant_message" and not (ev["payload"] or {}).get("tool_calls"):
            from . import filecontext, grounding
            grounding.after_answer(self, ev)
            if ev["payload"].get("goal_warning"):
                self.emit(ev["session_id"], "notice", {"text": ev["payload"]["goal_warning"],
                          "goal_incomplete": True, "msg_seq": ev["seq"]})
            try:
                note = ev["payload"].get("file_warning") or filecontext.coverage_notice(
                    self.store, ev["session_id"], ev["seq"], ev["payload"].get("content") or "")
                if note:
                    self.emit(ev["session_id"], "notice", {"text": note, "file_coverage": True, "msg_seq": ev["seq"]})
            except Exception:
                traceback.print_exc()      # 和数字核对一样，不影响回答与排队
        return ev

    def _push(self, ev):
        with self._sub_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass
        return ev

    # 界面开着几个（装成 app 用时，窗口关了又没事做就自己退出：agent/appwin.py）
    def ui_enter(self):
        with self._sub_lock:
            self.ui_count = getattr(self, "ui_count", 0) + 1
            self.ui_last = time.time()

    def ui_leave(self):
        with self._sub_lock:
            self.ui_count = max(0, getattr(self, "ui_count", 0) - 1)
            self.ui_last = time.time()

    def subscribe(self):
        q = queue.Queue(maxsize=20000)
        with self._sub_lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q):
        with self._sub_lock:
            if q in self._subs:
                self._subs.remove(q)

    def _verification_gap(self, sid):
        """只带出本轮的核对状态，后台通知和任务列表均不需要读取文件名、正文或旧轮次。"""
        row = self.store.one(
            "SELECT MAX(json_extract(payload,'$.file_coverage')) AS file_gap, "
            "MAX(json_extract(payload,'$.goal_incomplete')) AS goal_gap FROM events "
            "WHERE session_id=? AND type='notice' AND seq>COALESCE(("
            "SELECT seq FROM events WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1),0)",
            (sid, sid))
        if row and row["file_gap"]:
            return "file"
        if row and row["goal_gap"]:
            return "goal"
        return None

    def set_status(self, sid, status, reason=None):
        with self.cv:
            s = self.store.session(sid)
            if not s:
                return
            meta = s["meta"]
            if meta.get("handoff_seq") and status != "waiting_input":
                return
            # done 只表示运行已结束，保持原有出队逻辑；核对有缺口时不能通知“做完了”。
            gap = self._verification_gap(sid) if status == "done" and s["kind"] == "task" else None
            old_gap = meta.pop("verification_gap", None)
            if gap:
                meta["verification_gap"] = gap
            changed = s["status"] != status or meta.get("reason") != reason or old_gap != gap
            if reason:
                meta["reason"] = reason
            else:
                meta.pop("reason", None)
            self.store.set_session(sid, status=status, meta=meta)
            if changed:
                p = {"status": status}
                if gap:
                    p["verification_gap"] = gap
                if reason:
                    p["reason"] = reason
                self.emit(sid, "status", p)

    # ---------------- 线程管理 ----------------
    def _live(self, sid):
        with self.cv:
            lv = self.lives.get(sid)
            if lv is None:
                lv = self.lives[sid] = Live()
            return lv

    def _start(self, sid):
        """启动或"踢醒"任务线程。清掉暂停、取消标志，预算重新计算。"""
        with self.cv:
            if self.closing or self.handoff_seq(sid):
                return
            lv = self._live(sid)
            lv.pause = lv.cancel = False
            lv.reset()
            if lv.compacting:
                # 正在整理：整理完再启动（_compact_run 结束时调 _start）
                lv.start_after = True
                self.set_status(sid, "running")
                return
            if lv.alive:
                lv.kick = True
                self.cv.notify_all()
                return
            lv.alive, lv.kick = True, False
            self.set_status(sid, "running")
            t = threading.Thread(target=self._run, args=(sid,), name="task-" + sid, daemon=True)
            lv.thread = t
            t.start()

    def _run(self, sid):
        lv = self._live(sid)
        try:
            if self.lg is not None:
                self.lg.run_task(sid, lv)
                return
            if lv.llm is None:
                lv.llm = self.llm_factory()
            Runner(self, sid, lv.llm, counters=lv).run()
        except Shutdown:
            with self.cv:
                lv.alive = False
                self.cv.notify_all()
        except Exception as e:
            traceback.print_exc()
            with self.cv:
                lv.alive = False
                self.cv.notify_all()
            if not self.closing:
                try:
                    self.emit(sid, "error", {"text": "运行时内部错误：%s: %s" % (type(e).__name__, e)})
                    self.set_status(sid, "failed")
                except Exception:
                    pass

    def _end(self, sid, status, reason=None):
        """线程准备结束。如果这期间被踢过，就不结束，再转一圈。"""
        with self.cv:
            lv = self._live(sid)
            if lv.restart_after_handback and not self.closing:
                # 接手时已要求老线程暂停。即使员工马上交还，也等这次执行退场后再启动。
                lv.restart_after_handback = lv.alive = False
                self._start(sid)
                return True
            if self.handoff_seq(sid):
                lv.alive = lv.kick = False
                lv.llm_cancel = None
                self.cv.notify_all()
                return True
            if lv.kick and not self.closing:
                lv.kick = False
                return False
            # 已经算出了结束状态、尚未落账时也可能收到停止。此时不允许触发自动出队。
            if lv.cancel and status != "cancelled":
                cancel_pending(self, sid)
                status, reason = "cancelled", None
            elif lv.pause and status != "cancelled":
                status, reason = "paused", "用户暂停"
            self.set_status(sid, status, reason)
            lv.alive = False
            lv.llm_cancel = None
            self.cv.notify_all()
        if not self.closing:
            self._compact_pending(sid)        # 运行中要求过整理、这一轮结束前没轮到：现在做（版本 26）
        if status == "done" and not self.closing:
            try:
                from .review import skill_settings
                if skill_settings(self.cfg)["auto_learn"] == "ask":      # auto：后台回顾自己学，不再弹"可以存成技能"（版本 27）
                    self._suggest_skill(sid)
            except Exception:
                traceback.print_exc()
            self.reviewer.request(sid, "end")     # 攒够了几句发言就排一次后台回顾
            self.mq.after_done(sid, threading.current_thread())   # 有排着的消息：等这个线程退出后把下一句交过去
        return True

    SKILL_SUGGESTION = "这次的做法可以存成技能，下次同类的事直接照做。"

    def _suggest_skill(self, sid):
        """一次运行以 done 结束时，做的步骤够多就提示"可以存成技能"（docs/记忆设计.md 9.2）。
        两个内核都经 _end 结束，所以都走这里。这条事件不进模型上下文。"""
        try:
            n = int(self.cfg.get("skills", "suggest_after", default=8) or 0)
        except (TypeError, ValueError):
            n = 8
        if n <= 0:
            return False
        s = self.store.session(sid)
        if not s or s["kind"] != "task":
            return False
        events = self.store.events(sid, types=("user_message", "tool_result", "suggestion"))
        ok = 0
        for e in events:
            p = e["payload"] or {}
            if e["type"] == "suggestion" and p.get("kind") == "save_skill":
                return False                      # 这个任务里已经提示过
            if e["type"] == "tool_result" and p.get("ok") and p.get("tool") == "skill_save":
                return False                      # 已经存过技能
            if e["type"] == "user_message":
                ok = 0
            elif e["type"] == "tool_result" and p.get("ok"):
                ok += 1
        if ok < n:
            return False
        self.emit(sid, "suggestion", {"kind": "save_skill", "text": self.SKILL_SUGGESTION})
        return True

    # ---------------- 对外接口 ----------------
    def handoff_seq(self, sid):
        session = self.store.session(sid)
        return (session or {}).get("meta", {}).get("handoff_seq")

    def archive_session(self, sid, archived):
        """只改本地会话的显示分类。待办、独占或有排队消息的任务必须保持可见。"""
        with self.cv, self.store.tx():
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            if s["kind"] != "task" or type(archived) is not bool:
                raise ValueError("只能设置主对话的归档状态。")
            meta = s["meta"]
            live = self.lives.get(sid)
            if archived and (s["status"] not in ("done", "cancelled") or meta.get("handoff_seq")
                             or live and (live.alive or live.compacting) or self.mq.count(sid)
                             or self.store.actions(sid, states=("awaiting",))):
                raise Busy("这段对话还有任务或排队消息。处理完后再归档。")
            if bool(meta.get("archived")) != archived:
                if archived:
                    meta["archived"] = True
                else:
                    meta.pop("archived", None)
                self.store.set_session(sid, meta=meta)
            return self.store.session(sid)

    def update_session_meta(self, sid, **changes):
        """在当前任务状态上修改指定字段，保留期间发生的接手或交还。"""
        with self.cv:
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            self.store.set_session(sid, meta=dict(s["meta"], **changes))

    def create_handoff(self, sid, payload):
        """登记独占权、提问与等待状态，一次提交后才能显示卡片。调用方已锁定原网页。"""
        with self.cv:
            with self.store.tx():
                session = self.store.session(sid)
                if self.closing or not session or session["meta"].get("handoff_seq"):
                    raise Busy("网页接手状态已改变")
                q = self.store.add_event(sid, "question", dict(payload, kind="human_check", exclusive=True))
                meta = dict(session["meta"], handoff_seq=q["seq"])
                meta.pop("reason", None)
                self.store.set_session(sid, status="waiting_input", meta=meta)
                status = self.store.add_event(sid, "status", {"status": "waiting_input"})
            self._publish_stored(q)
            self._publish_stored(status)
            self.cv.notify_all()
            return q

    def finish_handoff(self, sid, question_seq, note=None, outcome=None):
        with self.cv:
            session = self.store.session(sid)
            if not session or session["meta"].get("handoff_seq") != question_seq:
                return False
            with self.store.tx():
                meta = session["meta"]
                meta.pop("handoff_seq")
                meta.pop("handoff_detached", None)
                meta.pop("handoff_epoch", None)
                meta.pop("reason", None)
                notice = None
                if note:
                    meta["manual_handoff_note"] = note
                    notice = self.store.add_event(sid, "notice", {"text": note, "question_seq": question_seq, "handoff_result": outcome})
                self.store.set_session(sid, status="running", meta=meta)
                status = self.store.add_event(sid, "status", {"status": "running"})
            if notice:
                self._publish_stored(notice)
            self._publish_stored(status)
            self.cv.notify_all()
            return True

    def takeover(self, sid):
        from . import browser
        from .tools.browser import HANDOFF_DONE, HANDOFF_GIVEUP
        with self.cv:
            session, lv = self.store.session(sid), self._live(sid)
            current = session["meta"].get("handoff_seq")
            if current:
                return current
            m = browser.get(self)
            tab = m.tab(sid)
            if self.closing or not lv.alive or lv.cancel or lv.pause or session["status"] != "running" or tab is None:
                raise Busy("任务或原网页已改变，请刷新后重试。")
            token = m.take_handoff(sid, tab)
            try:
                q = self.create_handoff(sid, {"what": "manual", "call_id": new_id("handoff_"),
                        "host": browser.host_of(tab.url), "url": tab.url, "title": tab.title,
                        "question": "网页由你操作。完成后请在这张任务卡上交还。", "options": [HANDOFF_DONE, HANDOFF_GIVEUP]})
            except BaseException:
                m.release_handoff(sid, token)
                raise
            lv.pause = True
            lv.interrupt_models()
            self.cv.notify_all()
            return q["seq"]

    def recoverable_sessions(self, workspace_id=None, mode=None):
        with self.cv:
            live_sids = {sid for sid, lv in self.lives.items() if lv.alive and not lv.pause and not lv.cancel}
            return self.store.sessions(workspace_id, mode=mode, recoverable=True, live_sids=() if self.closing else live_sids)

    def send_message(self, sid, text, images=None, files=None, skill=None, depth=None):
        """files：用户附上的文件（工作区里的相对路径，调用方已核实存在）。
        skill：用户点名要用的技能名（调用方已核实存在），存进 user_message 的 payload。"""
        files = [f for f in (files or []) if isinstance(f, str) and f]
        skill = skill if isinstance(skill, str) and skill else None
        if not self.store.session(sid):
            raise KeyError("没有这个任务")
        # 钩子（docs/钩子.md）：发消息之前。拦下时抛 HookDenied，什么都不写；在拿锁之前跑，别的对话不用等它
        hook_ctx = self.hooks.user_message(sid, text, files, images)
        self._deliver(sid, text, images, files, skill, depth, hook_ctx)

    def submit(self, sid, text, images=None, files=None, skill=None, depth=None, *, with_turn=False):
        """界面发来的一句话（docs/进度和排队.md）。和 send_message 的区别：这一轮还没做完（在跑，或者停在等批准）、
        或者前面还有排着的，就先排队，不打断正在做的这一轮，之后按发的顺序一句一句处理。
        正在等用户回答的提问：这句话就是回答，直接交过去。
        返回 {"queued": False}，或 {"queued": True, "id": 排队的编号, "position": 排第几}。
        HTTP 入口可在同一次加锁内取到实际交付的轮次，避免稍后查询时已经换成另一条消息。"""
        from .loop import open_question as _open
        files = [f for f in (files or []) if isinstance(f, str) and f]
        skill = skill if isinstance(skill, str) and skill else None
        if not self.store.session(sid):
            raise KeyError("没有这个任务")
        # 用户还在跟前：现在就过"发消息之前"的钩子，被拦下当场就知道；排到的时候不再跑一遍
        hook_ctx = self.hooks.user_message(sid, text, files, images)
        with self.cv:
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            lv = self._live(sid)
            if s["meta"].get("handoff_seq"):
                from .tools.browser import HANDOFF_DONE, HANDOFF_GIVEUP
                if not (images or files or skill) and text.strip() in ("继续", HANDOFF_DONE, HANDOFF_GIVEUP):
                    return {"queued": False}
                qid = self.mq.add(sid, text, images, files, skill, depth, hook_ctx)
                return {"queued": True, "id": qid, "position": self.mq.count(sid)}
            if self.is_stopping(sid):
                # 其他窗口的发言可能比暂停稍晚到达。即使设置成“打断”也不能覆盖正在退出的工作。
                qid = self.mq.add(sid, text, images, files, skill, depth, hook_ctx)
                return {"queued": True, "id": qid, "position": self.mq.count(sid)}
            # 版本 26：正在整理上下文时来的话和"这一轮还在做"一样先排着，整理完再发（Codex 也是压完再发）
            busy = self.mq.busy(sid, s, lv) or lv.compacting
            if self.mq.mode() == "interrupt":
                busy = False            # 设置成"打断"：和以前一样，马上按新说的来（_deliver 里按"中途改要求"处理）
            elif (busy or self.mq.count(sid)) and _open(self.store.events(sid)) is None:
                # 设置成"插话"：这一轮还在做时来的话，等它做完手上这一步就递进去（没等到下一步，就照常排到这一轮之后）
                qid = self.mq.add(sid, text, images, files, skill, depth, hook_ctx, steer=busy and self.mq.mode() == "steer")
                n = self.mq.count(sid)
                if not busy:
                    self.mq.flush(sid)          # 上一轮没在做：从排在最前面的那条开始
                return {"queued": True, "id": qid, "position": n}
            self._deliver(sid, text, images, files, skill, depth, hook_ctx)
            if with_turn:
                return {"queued": False, "turn_seq": self._control_turn(sid)}
            return {"queued": False}

    def answer_handoff(self, sid, question_seq, call_id, text, epoch=None):
        """只回答指定的接手卡。不经过消息队列，过期或重复点击不唤醒任何任务。"""
        from .hooks import HookDenied
        from .tools.browser import HANDOFF_DONE
        if type(question_seq) is not int or not 0 < question_seq < 2**63:
            raise ValueError("接手卡片的提问编号无效")
        if not isinstance(call_id, str) or not call_id.strip() or not isinstance(text, str) or not text.strip():
            raise ValueError("请提供接手卡片的调用编号和所选选项")
        lv = self._live(sid)

        def pending():
            s = self.store.session(sid)
            if not s or s["status"] != "waiting_input" or self.closing or lv.cancel:
                return None
            if s["meta"].get("handoff_epoch") != epoch:
                return None
            q = self.store.pending_handoff(sid)
            if q and q["seq"] == question_seq and q["payload"]["call_id"] == call_id:
                return q["payload"]

        with lv.handoff_click:
            with self.cv:
                q = pending()
                if q is None:
                    return False
                if text not in (q.get("options") or []):
                    raise ValueError("请选择这张接手卡片上的选项")
            try:
                hook_ctx = self.hooks.user_message(sid, text)
            except HookDenied:
                with self.cv:
                    if pending() is None:
                        return False
                raise
            with self.cv:
                if pending() is None:
                    return False
                if text == HANDOFF_DONE and self.browser is not None and self.browser.has_employee_dialog(sid):
                    raise Busy("请先处理原网页的弹框，再点“我做完了，继续”。")
                answer = {"call_id": call_id, "question_seq": question_seq, "text": text, "source": "card"}
                if hook_ctx:
                    answer["hook_context"] = hook_ctx
                self.emit(sid, "answer", answer)
                self.cv.notify_all()
                detached = self.store.session(sid)["meta"].get("handoff_detached") == question_seq
            if detached or q.get("what") == "manual":
                self._return_standalone(sid, question_seq, text, detached, q.get("what") == "manual")
            return True

    def _return_standalone(self, sid, seq, choice, detached, manual):
        from . import browser
        from .tools.browser import HANDOFF_DONE, human_check
        m = browser.get(self)
        token = m.current_handoff(sid)
        if choice != HANDOFF_DONE:
            outcome = "giveup"
            note = "员工结束了本次网页接手；人工步骤未确认，请根据当前任务选择其他办法。"
        elif detached:
            outcome = "closed"
            note = "程序在人工处理网页期间重启，无法核实原任务网页。请重新打开任务网页核实当前状态，避免重复提交。"
        else:
            try:
                page = m.verify_handoff(sid, token)
                if human_check(page):
                    outcome = "still_blocked"
                    note = "员工已交还网页，原网页仍在要求人机验证，无法核实这一步已完成。"
                else:
                    outcome = "read"
                    note = "员工已交还网页，程序已重新读取原标签页。先用 browser_look 获取当前页面，不要沿用交接前的元素编号和结论，避免重复提交。"
            except browser.BrowserError as exc:
                outcome = "closed" if isinstance(exc, browser.TabClosed) else "unreadable"
                note = "员工已交还网页，无法核实原任务网页。请重新打开任务网页核实当前状态，避免重复提交。"
        with self.cv:
            if self.closing or self.handoff_seq(sid) != seq:
                return
            if detached and not manual:
                self._recover_handoff(sid, gave_up=choice != HANDOFF_DONE)
            if token is not None:
                m.release_handoff(sid, token)
            self.finish_handoff(sid, seq, note if manual else None, outcome)
            lv = self._live(sid)
            if lv.alive and lv.pause:
                lv.restart_after_handback = True
                self.cv.notify_all()
            else:
                self._start(sid)

    def _deliver(self, sid, text, images=None, files=None, skill=None, depth=None, hook_ctx=None, queue_id=None):
        """持久交接：出队、写入聊天和标记本轮待执行共用一次账本事务，提交成功才唤醒内核。"""
        files = [f for f in (files or []) if isinstance(f, str) and f]
        skill = skill if isinstance(skill, str) and skill else None
        with self.cv:
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            lv = self._live(sid)
            if s["meta"].get("handoff_seq"):
                # 员工独占时，其他内部收件入口也不能把消息投到正在等待的卡。
                from .tools.browser import HANDOFF_DONE, HANDOFF_GIVEUP
                if not queue_id and (images or files or skill or text.strip() not in ("继续", HANDOFF_DONE, HANDOFF_GIVEUP)):
                    self.mq.add(sid, text, images, files, skill, depth, hook_ctx)
                return
            if self.is_stopping(sid):
                if not queue_id:
                    self.mq.add(sid, text, images, files, skill, depth, hook_ctx)
                return
            q = open_question(self.store.events(sid))
            interrupt = not q and lv.alive and s["status"] in ("running", "waiting_approval")
            if q:
                from .context import files_note, skill_note
                parts = [text]
                if files:
                    parts.append(files_note(files))
                if skill:
                    parts.append(skill_note(skill))
                handoff = q["payload"].get("kind") == "human_check"
                if hook_ctx and not handoff:
                    parts.append(hook_ctx)
                answer = "\n".join(v.rstrip() for v in parts if v and v.strip()) if len(parts) > 1 else text
                kind, payload = "answer", {"call_id": q["payload"]["call_id"], "text": answer}
                if handoff:
                    payload["question_seq"] = q["seq"]
                    if hook_ctx:
                        payload["hook_context"] = hook_ctx
            else:
                kind, payload = "user_message", {"text": text}
                if images:
                    payload["images"] = list(images)
                if files:
                    payload["files"] = list(files)
                if skill:
                    payload["skill"] = skill
                if depth in ("normal", "deep"):
                    payload["depth"] = depth
                if hook_ctx:
                    payload["hook_context"] = hook_ctx

            with self.store.tx():
                if queue_id:
                    self.store.x("DELETE FROM message_queue WHERE id=? AND session_id=?", (queue_id, sid))
                if interrupt:
                    self.store.bump_revision(sid)
                    for a in self.store.actions(sid, states=("awaiting", "approved", "proposed")):
                        self.store.set_action(a["id"], "voided")
                        self.store.audit(sid, a, "作废", "用户更改了要求")
                fields = {}
                # 员工在归档对话中发了新消息。与新消息一起提交，不留不可见的活动任务。
                if s["meta"].pop("archived", False):
                    fields["meta"] = s["meta"]
                if not q and "manual_handoff_note" in s["meta"]:
                    s["meta"].pop("manual_handoff_note")
                    fields["meta"] = s["meta"]
                if not q and not s["title"]:
                    fields["title"] = (text.strip().replace("\n", " ")[:20] or
                                       (os.path.basename(files[0])[:20] if files else "") or (skill or "")[:20])
                events = [self.store.add_event(sid, kind, payload)]
                if not lv.alive and s["status"] != "running":
                    fields["status"] = "running"
                    meta = s["meta"]
                    meta.pop("reason", None)
                    fields["meta"] = meta
                    events.append(self.store.add_event(sid, "status", {"status": "running"}))
                self.store.set_session(sid, **fields)

            for ev in events:
                self._publish_stored(ev)
            if queue_id:
                self.mq.push(sid)
            if lv.alive and (q or interrupt):
                if interrupt:
                    lv.reset()
                    lv.interrupt_models()
                lv.kick = True
                self.cv.notify_all()
            else:
                self._start(sid)

    def _control_turn(self, sid):
        # 新发言和暂停结算各形成一个边界。队列、进度、审批事件不能让停止键失效。
        row = self.store.one(
            "SELECT seq FROM events WHERE session_id=? AND (type='user_message' OR "
            "(type='status' AND json_extract(payload,'$.status') IN ('paused','cancelled','failed'))) "
            "ORDER BY seq DESC LIMIT 1", (sid,))
        return row["seq"] if row else None

    def control(self, sid, op, *, expected_turn=None):
        with self.cv:
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            lv = self._live(sid)
            if op in ("pause", "cancel") and expected_turn is not None:
                if self._control_turn(sid) != expected_turn:
                    raise Busy("这次操作属于之前的任务进度。请查看最新状态后再操作。")
            held = s["meta"].get("handoff_seq")
            if held:
                if op in ("pause", "resume"):
                    return
                if op == "cancel":
                    from . import browser
                    q = self.store.pending_handoff(sid)
                    if q:
                        self.emit(sid, "answer", {"call_id": q["payload"]["call_id"], "question_seq": held,
                                                  "source": "cancel", "cancelled": True, "text": ""})
                    m = browser.get(self)
                    token = m.current_handoff(sid)
                    if token is not None:
                        m.release_handoff(sid, token)
                    self.finish_handoff(sid, held)
                    lv.restart_after_handback = False
            if op in ("pause", "cancel"):
                # 交还网页和旧线程退出之间收到新的停止，不能再按交还时的意图启动。
                lv.restart_after_handback = False
            if op in ("pause", "cancel") and lv.compact_req is not None and not lv.compact_req.get("begun"):
                lv.compact_req = None       # 排着还没动手的整理请求：跟着这次停止一起作废
                self.emit(sid, "compact", {"state": "cancelled"}, store=False)
            if op in ("pause", "cancel") and lv.compacting and not lv.alive:
                # 版本 26：整理中点了停止——停掉这次整理（账本没动）；对话本身没在跑，状态不改
                queued_start = lv.start_after
                lv.start_after = False
                lv.interrupt_models()
                if not queued_start:
                    return
            if op in ("pause", "cancel") and lv.start_after and not lv.alive:
                lv.start_after = False      # 整理期间排着的启动不做了
            if op == "pause":
                if lv.alive:
                    lv.pause = True
                    lv.interrupt_models()
                    self.cv.notify_all()
                elif (s["status"] in ("running", "waiting_approval", "waiting_input")
                      or (s["status"] == "done" and self.mq.count(sid))):
                    # 一轮已结束，队列线程尚未交出下一条。flush(auto=True) 会复核这个状态。
                    self.set_status(sid, "paused", "用户暂停")
            elif op == "cancel":
                if lv.alive:
                    lv.cancel = True
                    lv.interrupt_models()
                    self.cv.notify_all()
                else:
                    cancel_pending(self, sid)
                    self.set_status(sid, "cancelled")
            elif op == "resume":
                if lv.alive and (lv.pause or lv.cancel):
                    raise Busy("还在停止，请等当前操作退出后再继续。")
                if s["status"] in ("done", "idle") and self.mq.count(sid):
                    self.mq.flush(sid)
                elif s["status"] in ("paused", "failed") or lv.pause:
                    self._start(sid)
            else:
                raise ValueError("不认识的操作：%s" % op)

    def is_stopping(self, sid):
        """当前进程仍有未退场的操作。刷新任务页不能把旧的停止指令当作实时状态。"""
        with self.cv:
            lv = self.lives.get(sid)
            return bool(lv and ((lv.alive and (lv.pause or lv.cancel))
                        or (lv.compacting and lv.llm_cancel and lv.llm_cancel.is_set())))

    def control_progress(self, sid):
        """方块只表示停止请求。同步返回进程是否真正退场，不依赖浏览器的事件流。"""
        with self.cv:
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            return {"status": s["status"], "stopping": self.is_stopping(sid), "turn_seq": self._control_turn(sid)}

    # ---------------- 手动整理（/整理、/compact） ----------------
    def automatic_compact_progress(self, sid, running):
        with self.cv:
            lv = self._live(sid)
            lv.auto_compact_since = time.time() if running else None
            self.emit(sid, "compact", {"automatic": True, "state": "started" if running else "done"}, store=False)

    def compact_progress(self, sid):
        """刷新或切回任务卡时补发计时起点。只看本进程的实际工作，不从旧事件猜。"""
        with self.cv:
            lv = self.lives.get(sid)
            if lv is None:
                return {}
            request = lv.compact_req or {}
            return {"auto_since": lv.auto_compact_since,
                    "manual_since": request.get("t0") if request.get("begun") else lv.compact_since,
                    "queued": bool(request and not request.get("begun"))}

    def compact(self, sid, focus=None):
        """用户手动整理上下文（docs/指令和主题.md 1.3；版本 26 照 Codex 的 /compact 改过）。
        对话空闲：整段压成"摘要 + 最近的用户原话"，在后台线程里做，立即返回 {"ok": True, "started": True}。
        对话正在运行：不再报错——记下请求，内核在下一次问模型之前整理（只留手上这一步），返回 {"ok": True, "queued": True}；
            这一轮结束前没轮到，就在结束后按空闲的办法整理。
        没有可压的内容：{"ok": True, "compacted": False}。正在整理、或者网页交给了用户：抛 Busy。
        新内核做不到让检查点失效：{"ok": False, "error": …}。
        进展用 compact 事件告诉界面：queued / started 只推送不落账；done 带 compacted、secs、before、after、limit；
        failed 带 error；cancelled 是用户点了停止。"""
        from . import context
        focus = (focus or "").strip() or None
        with self.cv:
            s = self.store.session(sid)
            if not s:
                raise KeyError("没有这个任务")
            lv = self._live(sid)
            if self.is_stopping(sid):
                raise Busy("正在停止，请等待当前操作退出后再整理。")
            if lv.compacting or lv.compact_req is not None:
                raise Busy("正在整理，请稍等")
            if s["meta"].get("handoff_seq"):
                raise Busy("网页现在在你手里，交还以后再整理")
            if lv.alive:
                lv.compact_req = {"focus": focus, "before": self._usage_now(sid), "t0": time.time()}
                p = {"state": "queued"}
                if focus:
                    p["focus"] = focus
                self.emit(sid, "compact", p, store=False)
                return {"ok": True, "queued": True}
            if not context.compressible(self.store.events(sid), full=True):
                return {"ok": True, "compacted": False}
            why = self._compact_start(sid, lv, focus)
            if why:
                return {"ok": False, "error": why}
        return {"ok": True, "started": True}

    def _usage_now(self, sid):
        try:
            return int(self.context_usage(sid)["used"])
        except Exception:
            return None

    def _compact_start(self, sid, lv, focus, before=None):
        """起后台线程整理（调用方拿着 cv，并已确认对话空闲、有东西可压）。起不来时返回原因。"""
        from .cancellation import ModelCancel
        if self.lg is not None:
            why = self.lg.cannot_reset()
            if why:
                return why
        if self.closing:
            return "程序正在关闭"
        lv.compacting, lv.start_after = True, False
        lv.compact_since = time.time()
        p = {"state": "started"}
        if focus:
            p["focus"] = focus
        self.emit(sid, "compact", p, store=False)
        req = {"focus": focus, "before": before if before is not None else self._usage_now(sid), "t0": lv.compact_since}
        # cv 内先登记再启动，避免刚点停止，线程还没来得及登记，停止信号被漏掉。
        ev = ModelCancel()
        lv.register_model(ev, False)
        t = threading.Thread(target=self._compact_run, args=(sid, lv, req, ev), name="compact-" + sid, daemon=True)
        t.start()
        return None

    def _compact_pending(self, sid):
        """一轮结束了，运行中要求的整理还没兑现：对话空着就现在做；又有新的一轮在跑就继续等下一次问模型之前。"""
        from . import context
        with self.cv:
            lv = self._live(sid)
            req = lv.compact_req
            if req is None or req.get("begun") or lv.alive or lv.compacting or self.handoff_seq(sid):
                return
            lv.compact_req = None
            if not context.compressible(self.store.events(sid), full=True):
                self.emit(sid, "compact", {"state": "done", "compacted": False})
                return
            why = self._compact_start(sid, lv, req.get("focus"), req.get("before"))
            if why:
                self.emit(sid, "compact", {"state": "failed", "error": why})

    def compact_wanted(self, sid):
        """内核问：这个对话有没有等着做的整理请求（运行中用户打了 /compact）。"""
        lv = self.lives.get(sid)
        return lv.compact_req if lv is not None else None

    def compact_begin(self, sid):
        """内核在运行中动手整理之前调：告诉界面开始了。"""
        with self.cv:
            lv = self._live(sid)
            req = lv.compact_req
            if req is None or req.get("begun"):
                return req
            req["begun"] = True
            req["t0"] = time.time()
        p = {"state": "started", "midrun": True}
        if req.get("focus"):
            p["focus"] = req["focus"]
        self.emit(sid, "compact", p, store=False)
        return req

    def compact_finish(self, sid, compacted, error=None, cancelled=False):
        """内核在运行中整理完（或者没整理成）之后调。"""
        with self.cv:
            lv = self._live(sid)
            req, lv.compact_req = lv.compact_req, None
        if req is None or self.closing:
            return
        if cancelled:
            p = {"state": "cancelled"}
        elif error:
            p = {"state": "failed", "error": str(error)}
        else:
            p = self._compact_result(sid, req, compacted)
        try:
            self.emit(sid, "compact", p, store=not cancelled)
        except Exception:
            pass

    def _compact_result(self, sid, req, compacted):
        p = {"state": "done", "compacted": bool(compacted)}
        if compacted:
            p["secs"] = max(0, int(round(time.time() - (req.get("t0") or time.time()))))
            after = self._usage_now(sid)
            if req.get("before") is not None and after is not None:
                from . import context
                p["before"], p["after"] = int(req["before"]), int(after)
                p["limit"] = int(context.input_budget(self.cfg, None, self))
        return p

    def _compact_llm(self, lv):
        if self.lg is not None:
            return self.lg.compact_llm()
        if lv.llm is None:
            lv.llm = self.llm_factory()
        return lv.llm

    def _compact_run(self, sid, lv, req, ev):
        from . import context
        from .llm import Cancelled
        result = {"state": "done", "compacted": False}
        try:
            if ev.is_set():
                raise Cancelled()
            llm = self._compact_llm(lv)
            budget = max(4000, self.context_usage(sid, tools=False)["limit"])
            text = context.compress(self, sid, llm, budget, cancel=ev, focus=req.get("focus"), force=True)
            if text is not None:
                if self.lg is not None:
                    # 新内核：检查点作废，下次运行从账本（摘要 + 之后的发言）重新装载
                    self.lg.reset_thread(sid)
                result = self._compact_result(sid, req, True)
        except Cancelled:
            result = {"state": "cancelled"}
        except Exception as e:
            traceback.print_exc()
            result = {"state": "failed", "error": "整理失败：%s" % e}
        with self.cv:
            lv.unregister_model(ev)
            lv.compacting = False
            lv.compact_since = None
            again = lv.start_after and not self.closing
            lv.start_after = False
            self.cv.notify_all()
        if not self.closing:
            try:
                self.emit(sid, "compact", result, store=result.get("state") != "cancelled")
            except Exception:
                pass
        # 通知界面和启动下一轮之间，方块可能已经把对话停住。只根据加锁后的当前状态决定。
        with self.cv:
            if self.closing or ev.is_set() or lv.alive or lv.compacting:
                return
            session = self.store.session(sid)
            if not session or session["meta"].get("handoff_seq"):
                return
            if again and session["status"] == "running":
                self._start(sid)
            elif session["status"] in ("done", "idle"):
                try:
                    self.mq.flush(sid)
                except Exception:
                    traceback.print_exc()

    # ---------------- 状态（/状态） ----------------
    def _status_tools(self, ws, sid):
        """估算用的工具清单（工具定义）：按需加载时是这次会带上的那几组（docs/借鉴开源项目.md 3.9）。"""
        return self.status_toolset(sid, ws).specs()

    def _status_tool_objs(self, ws, sid):
        """内置工具按模式和开关过滤；连接器只算已经启动的（不为了估算去启动连接器）。"""
        from types import SimpleNamespace
        from . import modes
        mode = modes.of_session(self.store, sid)
        ctx = SimpleNamespace(rt=self, store=self.store, cfg=self.cfg, sid=sid, ws=ws, root=ws.get("path"),
                              is_sub=False, runner=None, mode=mode)
        out = []
        for t in toolreg.REGISTRY.values():
            if not modes.tool_allowed(mode, t.name):
                continue
            try:
                if t.enabled and not t.enabled(ctx):
                    continue
            except Exception:
                continue
            if self.store.tool_setting(t.name) == "deny":
                continue
            out.append(t)
        if modes.mcp_allowed(mode):
            out += toolreg.allowed_connectors(self.store, self._started_mcp_tools())
        return out, mode

    def _started_mcp_tools(self):
        """已经启动的连接器的工具（不去启动新的）。"""
        out = []
        try:
            if self.lg is not None:
                from .lg import tools as lgtools
                taken = set()
                with self.lg.lock:
                    ents = [(n, e) for n, e in self.lg.mcp.items() if e.get("tools")]
                for name, ent in ents:
                    out += lgtools.wrap_mcp(name, ent["tools"], taken)
            else:
                from .mcp import wrap_tools
                with self._mcp_lock:
                    ents = [(n, e.get("client")) for n, e in self._mcp.items()]
                for name, c in ents:
                    if c is not None and c.alive():
                        out += wrap_tools(name, c, self)
        except Exception:
            traceback.print_exc()
        return out

    def status_toolset(self, sid, ws=None):
        """这个对话现在带了哪些工具组：正在跑就用那次运行的；否则按"下一次运行会带哪些"现算
        （模式的默认组 ∪ 用过的组 ∪ 这一轮发言里的信号）。"""
        from . import toolsets
        lv = self.lives.get(sid)
        if lv is not None and lv.alive and getattr(lv, "toolset", None) is not None and lv.toolset.sid == sid:
            return lv.toolset
        if ws is None:
            s = self.store.session(sid)
            ws = self.store.workspace(s["workspace_id"]) if s else None
        tools, mode = self._status_tool_objs(ws or {}, sid)
        return toolsets.Toolset(self, sid, mode, tools)

    def context_usage(self, sid, tools=True, *, since=0):
        """估算下一次请求大概会发多少 token：系统提示 + 工具定义 + 账本投影出的对话（从最后一条摘要开始）。
        limit 是输入预算（上下文窗口 - 最大输出 - 1024），超过它就会自动压缩。"""
        from . import context
        limit = int(context.input_budget(self.cfg, None, self))
        s = self.store.session(sid)
        ws = self.store.workspace(s["workspace_id"]) if s else None
        used = 0
        if ws:
            from . import modes
            system = context.system_prompt(self, ws, mode=modes.norm((s or {}).get("mode")))
            used += context.estimate([{"role": "system", "content": system}])
            if tools:
                used += context.estimate_tools(self._status_tools(ws, sid))
                if self.lg is not None:
                    used += 400       # 新内核的 write_todos（和 lg/kernel.py 的 fixed_tokens 一致）
        ep = self.caps.front()
        messages = context.project(self.store.events(sid, since=since, types=(*context.CHAT_TYPES, "summary")))
        used += context.estimate(messages, ep)
        if tools:
            used = max(used, context.reported_floor(self.store, sid, ep, messages))
        return {"used": int(used), "limit": limit}

    def window_info(self, ep=None):
        """现在按多大的上下文窗口算，以及来源（config / clamped / detected / error / default）。看的是排在最前面、活着的模型。"""
        try:
            from . import capability
            caps = capability.get(self)
            ep = ep if isinstance(ep, dict) else caps.front()
            if ep is not None:
                p = caps.context_plan(ep)
                # 版本 34：full 是模型本身的大小（自动认出来的太大时封了顶，capped），max_output 是一次最多让它写多少
                return {"size": p["window"], "source": p["source"], "margin": p["margin"],
                        "full": p["full"], "capped": p["capped"], "max_output": caps.output_of(ep)}
        except Exception:
            pass
        return {"size": int(self.cfg.get("model", "context_window", default=32768) or 32768), "source": "default", "margin": 0.0}

    def route_info(self, ep):
        """只保留本次选中的服务显示名、请求模型 ID 和当时估计的窗口，不持久化密钥或地址。"""
        if not isinstance(ep, dict) or not ep.get("model"):
            return {}
        return {"model": str(ep["model"]), "service": str(ep.get("name") or ""), "window": self.window_info(ep)}

    def session_status(self, sid):
        """GET /api/sessions/<id>/status 的内容（docs/指令和主题.md 1.3）。"""
        from . import memory
        s = self.store.session(sid)
        if not s:
            raise KeyError("没有这个任务")
        eps = [e for e in (self.cfg.get("endpoints") or []) if isinstance(e, dict)]
        model = "mock" if self.mock else ((eps[0].get("model") or "") if eps else "")
        lv = self.lives.get(sid)
        idx = getattr(lv.llm, "idx", None) if lv is not None and lv.llm is not None and not self.mock else None
        if isinstance(idx, int) and 0 <= idx < len(eps):
            model = eps[idx].get("model") or model     # 过渡内核的客户端换过台：报它现在用的那个端点
        endpoint, route = "", {}
        last = self.store.one("SELECT payload FROM events WHERE session_id=? AND type='assistant_message' "
                              "ORDER BY seq DESC LIMIT 1", (sid,))
        if last:
            try:
                payload = json.loads(last["payload"]) if isinstance(last["payload"], str) else last["payload"]
                endpoint = payload.get("endpoint") or ""
                route = payload.get("route") or {}
            except Exception:
                endpoint = ""
        if self.mock:
            endpoint = endpoint or "mock"
        elif route:
            model, endpoint = route["model"], route.get("service") or ""
        else:
            hit = next((e for e in eps if endpoint and (e.get("name") == endpoint or e.get("base_url") == endpoint
                                                       or e.get("model") == endpoint)), None)
            if hit is not None:
                model = hit.get("model") or model
                endpoint = hit.get("name") or endpoint
            elif not endpoint and eps:
                endpoint = eps[0].get("name") or ""
        steps = self.store.one("SELECT COUNT(*) AS n FROM events WHERE session_id=? AND type='tool_result'", (sid,))
        mem = {}
        for target, wid in (("user", None), ("workspace", s["workspace_id"])):
            u = memory.usage(self.store, self.cfg, wid, target)
            mem[target] = {"used": u["used"], "limit": u["budget"]}
        from . import browser as bmod
        ws = self.store.workspace(s["workspace_id"])
        ts = self.status_toolset(sid, ws).status() if ws else None
        return {"model": model, "endpoint": endpoint, "kernel": self.kernel_name, "mode": s.get("mode") or "cariai",
                **({"last_route": route} if route else {}),
                "context": self.context_usage(sid),
                "window": self.window_info(),         # 版本 22：按多大的上下文窗口算、这个数哪来的
                "toolset": ts,
                "browser": bmod.get(self).status(sid) if self.browser is not None else {"open": False},
                "steps": int((steps or {}).get("n") or 0), "memory": mem,
                # 用量（版本 21）：这个对话的，和今天全部对话的（从本机当天零点算起）
                "usage": {"session": self.store.usage(sid=sid), "children": self.store.usage(sid=sid, children_only=True),
                          "today": self.store.usage(since_ts=_midnight())},
                "approval_mode": self.cfg.get("approval_mode"),
                "compacting": bool(lv is not None and lv.compacting),
                "compact_queued": bool(lv is not None and lv.compact_req is not None)}

    # ---- 分出新对话（版本 21）----
    FORK_TYPES = ("user_message", "assistant_message", "tool_started", "tool_result", "artifact", "skill", "summary")
    FORK_VOID = "这一步在分出新对话时还没有结果，按没做处理。"

    def fork(self, sid, seq=None):
        """从某一句话那里分出一个新对话：新对话里有这句话之前的全部内容，这句话本身不抄，交回给界面（改一改再发，或者原样重发）。
        原来的对话不动。seq 是那句用户发言的编号，不填是最后一句。
        做法照 pi 的 /fork（从之前的某句用户发言分出新会话）；Hermes 的 /retry、/undo 是在原对话上删，我们不删。
        返回 (新对话, 那句话的内容 {"text", "images", "files", ...})。"""
        s = self.store.session(sid)
        if not s or s.get("kind") != "task":
            raise KeyError("没有这个对话")
        users = self.store.events(sid, types=("user_message",))
        if not users:
            raise ValueError("这个对话里还没有说过话，没什么可分的。")
        if seq is None:
            cut = users[-1]
        else:
            cut = next((e for e in users if e["seq"] == int(seq)), None)
            if cut is None:
                raise KeyError("这个对话里没有这句话")
        title = (s.get("title") or "对话").replace("（分支）", "")[:60] + "（分支）"
        new = self.store.add_session(s["workspace_id"], title, mode=s.get("mode"),
                                     meta={"forked_from": sid, "forked_seq": cut["seq"]})
        self.store.copy_events(sid, new["id"], cut["seq"], self.FORK_TYPES, self.FORK_VOID)
        return self.store.session(new["id"]), dict(cut["payload"] or {})

    def set_tool_setting(self, tool, setting):
        """禁用与撤回尚未执行的批准一起落盘。已经启动的动作仍走正常停止流程。"""
        with self.cv:
            events = []
            with self.store.tx():
                self.store.set_tool_setting(tool, setting)
                if setting == "deny":
                    for row in self.store.q("SELECT id FROM actions WHERE state IN ('awaiting','approved') "
                                            "AND (tool=? OR (?='run_code' AND call_id GLOB 'ptc_*'))", (tool, tool)):
                        a = self.store.action(row["id"])
                        self.store.set_action(a["id"], "denied", {"by": "setting"})
                        self.store.audit(a["session_id"], a, "已禁用", "未执行")
                        events.append(self.store.add_event(a["session_id"], "approval_decided",
                                      {"action_id": a["id"], "allow": False, "always": False, "by": "setting"}))
            for event in events:
                self._publish_stored(event)
            self.cv.notify_all()

    def action_disabled(self, a):
        """两个内核在进入 running 前持有 cv 再查。重新启用工具也不能复活已撤销的批准。"""
        with self.cv:
            if self.store.one("SELECT 1 FROM actions WHERE id=? AND state='denied'", (a["id"],)):
                return True
            # 暂停或禁用时可能还没有生成下一个子动作。在真正执行前复核组合本身的权限。
            nested = (a.get("call_id") or "").startswith("ptc_")
            if (self.store.tool_setting(a["tool"]) != "deny"
                    and not (nested and self.store.tool_setting("run_code") == "deny")):
                return False
            self.store.set_action(a["id"], "denied", {"by": "setting"})
            self.store.audit(a["session_id"], a, "已禁用", "未执行")
            return True

    def start_tool_action(self, a, *, sub=False, wanted=None):
        """与暂停、禁用和批准方式变更共用临界区。自动放行不能冒充用户对这个动作的批准。
        wanted：全放行下"用户要了才做"的那几种，调用方按用户的话算好的结果（agent/autonomy.py）。"""
        from . import policy
        with self.cv, self.cfg.sync_lock:
            if self.action_disabled(a):
                return "deny"
            mode, setting = policy.mode_of(self.cfg), self.store.tool_setting(a["tool"])
            current = (policy.sub_decide(a["risk"], mode, setting) if sub
                       else policy.decide(a["risk"], mode, setting, wanted=wanted))
            if current != "allow" and not self.store.one(
                    "SELECT 1 FROM events WHERE session_id=? AND type='approval_decided' "
                    "AND json_extract(payload,'$.action_id')=? AND json_extract(payload,'$.allow')=1 LIMIT 1",
                    (a["session_id"], a["id"])):
                self.store.set_action(a["id"], "voided")
                self.store.audit(a["session_id"], a, "作废", "执行前批准方式已变更")
                return "ask"
            self.store.set_action(a["id"], "running")
            return "allow"

    def decide(self, action_id, allow, always=False):
        with self.cv:
            a = self.store.action(action_id)
            if not a:
                raise KeyError("没有这个操作")
            if allow and self.store.tool_setting(a["tool"]) == "deny":
                if a["state"] == "awaiting":
                    self.set_tool_setting(a["tool"], "deny")
                raise ValueError("这个工具已禁用，旧的批准请求已失效。")
            if a["state"] != "awaiting":
                raise ValueError("这个操作已经处理过了，或者已经失效")
            with self.store.tx():
                event = self.store.add_event(a["session_id"], "approval_decided",
                                             {"action_id": action_id, "allow": bool(allow), "always": bool(always)})
                self.store.set_action(action_id, "approved" if allow else "denied")
            self._publish_stored(event)
            from . import policy
            if allow and always and not policy.always_asks(a["risk"]) and a["risk"] not in ("read_outside", "write_outside"):
                if a["tool"].startswith("browser_") or a["tool"] == "web_fetch":
                    # 浏览器和读网页的"以后都允许"是允许这个网站（加进 browser.allowed_domains），不是让工具总是放行
                    self._allow_site(a)
                else:
                    # 卡片只授权当前这类读取，工作区外的读取仍按全局模式判断。
                    scope = "allow_inside" if a["tool"] == "read_file" and a["risk"] == "read" else "allow"
                    self.store.set_tool_setting(a["tool"], scope)
                    self.emit(None, "settings_changed", {}, store=False)
            # 任务暂停时只记录决定，用户点"继续"才接着跑
            self.cv.notify_all()

    def _allow_site(self, a):
        from . import browser as bmod
        host = ""
        for e in reversed(self.store.events(a["session_id"], types=("approval_requested",))):
            if e["payload"].get("action_id") == a["id"]:
                host = ((e["payload"].get("display") or {}).get("host") or "")
                break
        if not host and a["tool"] in ("browser_open", "web_fetch"):
            host = bmod.host_of(bmod.check_url((a["args"] or {}).get("url"), self.cfg)[0])
        host = bmod.norm_host(host)
        if not host:
            return
        cur = [str(x) for x in (self.cfg.get("browser", "allowed_domains") or [])]
        if not bmod.domain_match(host, cur):
            self.cfg.update({"browser": {"allowed_domains": cur + [host]}})

    def sub_limits(self):
        """同时跑几个子代理、一次最多派几个（设置 subagents）。"""
        def num(key, default, lo, hi):
            try:
                return max(lo, min(hi, int(self.cfg.get("subagents", key, default=default))))
            except (TypeError, ValueError):
                return default
        return {"max_parallel": num("max_parallel", 3, 1, 16), "max_tasks": num("max_tasks", 8, 1, 32)}

    def run_subagent(self, ctx, task):
        """派一个只读子代理，在当前线程里同步跑同一个循环，返回它的结论。"""
        if self.lg is not None:
            return self.lg.run_subagent(ctx, task)
        status, report, stop = self._sub_one(ctx, task, getattr(ctx.runner, "llm", None) or self.llm_factory())
        if stop is not None:
            raise stop
        return report

    def claim_child(self, ctx, index, task):
        """与 control 共用一把锁。扇出里等候线程的组在停止后不得再创建子会话。"""
        from . import delegation
        with self.cv:
            if self.closing:
                return None, "shutdown"
            lv = self._live(getattr(ctx.runner, "ctl", None) or ctx.sid)
            if lv.cancel or lv.pause:
                return None, "cancel" if lv.cancel else "pause"
            sub = delegation.child(ctx, index, task)
            if sub["status"] != "done":
                self.set_status(sub["id"], "running")
            return sub, None

    def _sub_one(self, ctx, task, llm, index=0, prog=None):
        """同一父动作重复进入时只跑未完成的子会话，原账本用于恢复步骤。"""
        from . import delegation
        sub, reason = self.claim_child(ctx, index, task)
        if reason:
            return "stopped", "", Shutdown() if reason == "shutdown" else Interrupt(reason)
        if prog is not None:
            prog.started(index)
        sid = sub["id"]
        if sub["status"] == "done":
            return "done", delegation.last_report(self.store, sid), None
        try:
            status = Runner(self, sid, llm, sub=True, ctl=getattr(ctx.runner, "ctl", ctx.sid)).run()
        except Shutdown as e:
            return "stopped", "", e
        except Interrupt as e:
            self.set_status(sid, "cancelled" if e.kind != "pause" else "paused",
                            {"pause": "用户暂停", "cancel": None, "stale": "主任务的要求已变更"}.get(e.kind))
            return "stopped", "", e
        return delegation.outcome(self.store, sid, status)

    def run_subagents(self, ctx, tasks):
        """同时派几个只读子代理（版本 26）。返回 [{task, status: done / failed / stopped, report}]，顺序和 tasks 一样。
        主任务暂停、取消或改了要求：各个子代理自己会停，都停下后把那个中断往上抛。
        新内核用 LangGraph 的 Send 扇出；过渡内核用线程池。"""
        n = min(self.sub_limits()["max_parallel"], len(tasks))
        from . import delegation
        prog = SubProgress(self, ctx.sid, ctx.call_id, len(tasks), automatic=bool(delegation.groups_for(ctx)))
        if self.lg is not None:
            return self.lg.run_subagents(ctx, tasks, n, prog)
        from concurrent.futures import ThreadPoolExecutor
        out, stops = [None] * len(tasks), []

        def one(i):
            try:
                status, report, stop = self._sub_one(ctx, tasks[i], self.llm_factory(), i, prog)
            except Exception as e:
                traceback.print_exc()
                status, report, stop = "failed", "子代理出错了：%s" % e, None
            if stop is not None:
                stops.append(stop)
            out[i] = {"task": tasks[i], "status": status, "report": report}
            prog.finished(i, status)

        with ThreadPoolExecutor(max_workers=n, thread_name_prefix="sub-" + ctx.sid) as pool:
            list(pool.map(one, range(len(tasks))))
        if stops:
            raise stops[0]
        return out

    def delete_session(self, sid):
        """删除任务记录（运行中的先取消）。不删用户文件。"""
        with self.cv:
            lv = self.lives.get(sid)
            if (lv and lv.alive) or self.handoff_seq(sid):
                self.control(sid, "cancel")
            if not self.wait_idle(sid, 10):
                raise Busy("任务还在停止，请稍后重试删除。")
            ids = [r["id"] for r in self.store.q(
                "WITH RECURSIVE tree(id) AS (SELECT id FROM sessions WHERE id=? UNION "
                "SELECT s.id FROM sessions s JOIN tree ON s.parent_id=tree.id) SELECT id FROM tree", (sid,))]
            for x in ids:
                live = self.lives.get(x)
                if live and (live.alive or live.compacting):
                    raise Busy("子任务还在运行，请稍后重试删除。")
            self.store.delete_sessions(ids)
            for x in ids:
                self.lives.pop(x, None)

    def _recover_handoff(self, sid, gave_up=False):
        """员工已交还、原网页随进程失去时，记录未核实的动作。"""
        published = []
        with self.store.tx():
            events = self.store.events(sid)
            turn, pending = pending_calls(events)
            for call in pending:
                if call.get("name") not in ("browser_open", "browser_do", "browser_look"):
                    continue
                # 按钮的答复可能已落盘，但网页复核还没结束。只看本轮该次调用的人工卡。
                card = next((ev for ev in reversed(events) if ev["seq"] > turn["seq"] and ev["type"] == "question"
                             and ev["payload"].get("kind") == "human_check" and ev["payload"].get("call_id") == call["id"]), None)
                if not card:
                    continue
                aid = card["payload"].get("action_id")
                action = self.store.action(aid) if aid else action_for(self.store, sid, call["id"])
                if not action or action["state"] != "running":
                    continue
                message = "程序在人工处理网页期间重启，结果未知。无法核实上次的网页验证是否完成。请重新打开任务网页核实当前状态，避免重复提交。"
                if gave_up:
                    message = "员工选择了“做不了，换个办法”。无法核实原网页的步骤；请换一个数据来源或说明任务卡在哪里。"
                result = {"ok": False, "state": "unknown", "content": message, "question_seq": card["seq"], "action_id": action["id"],
                          "call_id": call["id"], "tool": call["name"]}
                self.store.set_action(action["id"], "unknown", result)
                self.store.audit(sid, action, "恢复", "结果未知")
                published.append(self.store.add_event(sid, "tool_result", result))
        for ev in published:
            self._publish_stored(ev)

    def recover(self):
        """等待交还的任务保留原卡。其他中断任务留在暂停状态，等待员工继续。"""
        from . import browser
        from .tools.office_checkpoint import cleanup_interrupted
        cleanup_interrupted(self)
        rows = self.store.q("SELECT id, kind FROM sessions WHERE status IN ('running','waiting_approval','waiting_input')")
        for r in rows:
            with self.cv:
                sid = r["id"]
                s = self.store.session(sid)
                card = self.store.pending_handoff(sid)
                if card:
                    # 原进程持有的原生标签页无法跨进程认证；期间连打开新网页也不交回控制权。
                    browser.get(self).take_handoff(sid, None)
                    if s["meta"].get("handoff_epoch") != self.handoff_epoch:
                        with self.store.tx():
                            meta = dict(s["meta"], handoff_seq=card["seq"], handoff_detached=card["seq"], handoff_epoch=self.handoff_epoch)
                            self.store.set_session(sid, status="waiting_input", meta=meta)
                            ev = self.store.add_event(sid, "notice", {"text": "任务仍由你接管。程序已重启，无法核实重启前的原网页；请在原任务卡上交还。"})
                        self._publish_stored(ev)
                    continue
                self._recover_handoff(r["id"])
                if s["meta"].get("handoff_seq"):
                    # 崩溃发生在按钮答复落盘后、重新读取原网页结束前。
                    self.finish_handoff(sid, s["meta"]["handoff_seq"], "程序重启，无法核实刚才交还的原任务网页。请重新核实当前进度。", "closed")
                self.set_status(r["id"], "paused", "程序重启")
            if r["kind"] == "task":
                self.emit(r["id"], "notice", {"text": "上次运行在程序退出时中断，已保留进度。"})
        return [r["id"] for r in rows]

    def wait_idle(self, sid, timeout=10):
        with self.cv:
            return self.cv.wait_for(lambda: not self._live(sid).alive and not self._live(sid).compacting, timeout)

    def shutdown(self):
        """关闭：通知所有线程退出，但不改账本里的任务状态（下次启动由 recover 处理）。"""
        with self.cv:
            self.closing = True
            for lv in self.lives.values():
                lv.interrupt_models()
            self.cv.notify_all()
            threads = [lv.thread for lv in self.lives.values() if lv.thread is not None]
        self.scheduler.stop.set()
        try:
            self.gateway.stop()
        except Exception:
            traceback.print_exc()
        try:
            from . import chrome_relay
            chrome_relay.stop(self)     # 用你自己的 Chrome 的本机中转（版本 30）：断开扩展，不碰你的 Chrome
        except Exception:
            traceback.print_exc()
        self.reviewer.stop()
        self.caps.stop()
        self.hooks.stop()
        sh = getattr(self, "shared", None)
        if sh is not None:
            sh.stop()
        kb = getattr(self, "kb", None)
        if kb is not None:
            kb.close()
        self.close_browser()
        for t in threads:
            if t is not threading.current_thread():
                t.join(5)
        with self._mcp_lock:
            for ent in self._mcp.values():
                if ent.get("client"):
                    ent["client"].close()
            self._mcp.clear()
        if self.lg is not None:
            self.lg.close()
        with self._sub_lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(None)      # 让事件流连接结束
            except queue.Full:
                pass
        self.store.close()

    def close_browser(self):
        """关掉浏览器和它的专用线程（设置页的"关闭浏览器"、程序退出）。"""
        b = self.browser
        if b is not None:
            b.close()

    # ---------------- 连接器 ----------------
    def mcp_tools(self, ctx):
        servers = self.cfg.get("mcp_servers") or {}
        if not servers:
            return []
        if self.lg is not None:
            return self.lg.mcp_tools(ctx)
        from .mcp import wrap_tools
        out = []
        for name, conf in servers.items():
            client = self._mcp_client(name, conf, ctx)
            if client is not None:
                out += wrap_tools(name, client, self)
        return out

    def _mcp_client(self, name, conf, ctx=None):
        from .mcp import MCPClient
        key = json.dumps(conf, sort_keys=True, ensure_ascii=False)
        with self._mcp_lock:
            ent = self._mcp.get(name)
            if ent and ent["key"] == key:
                c = ent.get("client")
                if c is not None and c.alive():
                    return c
                if c is None and time.time() - ent["failed_at"] < 60:
                    return None        # 刚失败过，一分钟内不重试，免得每个任务都卡在启动上
            if ent and ent.get("client"):
                ent["client"].close()
            try:
                from .mcp import client_for, check_remote
                check_remote(self.cfg, name, conf)
                c = client_for(name, conf)          # 写了 url 的是远程连接器（版本 21），否则本机启动
                c.start()
                self._mcp[name] = {"key": key, "client": c, "failed_at": 0}
                return c
            except Exception as e:
                self._mcp[name] = {"key": key, "client": None, "failed_at": time.time()}
                if ctx is not None:
                    self.emit(ctx.sid, "notice", {"text": "连接器「%s」启动失败，已跳过：%s" % (name, e)})
                return None

    def reset_mcp(self):
        """设置里改了连接器配置后调用：关掉旧进程，下个任务按新配置启动。"""
        if self.lg is not None:
            self.lg.reset_mcp()
        with self._mcp_lock:
            for ent in self._mcp.values():
                if ent.get("client"):
                    ent["client"].close()
            self._mcp.clear()


def _make_dir(path):
    """不存在就创建。成功（或本来就是目录）返回 True。"""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return False
    return os.path.isdir(path)


def _same_path(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
