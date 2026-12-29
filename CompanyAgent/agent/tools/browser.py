"""操作网页的三个工具：browser_open、browser_look、browser_do（docs/操控电脑.md 2.2 到 2.4）。

工具少而简单，名字和参数说明都短（三个加起来不超过 500 token）。动作自带新的页面概况，模型不用再单独看一次。
风险在执行前、拿到元素信息后算（risk 是函数）；不该做的（密码框、验证码、本机地址……）风险记为 none、
由处理函数拒绝并说明，这样两个内核都不用为"拒绝"另开一条路。"""
from __future__ import annotations
import json, os, re, time
from functools import wraps

from . import tool, S, ToolError
from .. import pageview, policy
from .. import browser as bmod

ACTIONS = ("click", "type", "select", "key", "back", "upload")
# 模型常按 Playwright、Playwright MCP、Selenium 的习惯写（fill、value、press…）：明确同义的换成我们的写法，
# 别的照旧由校验拒绝。（2026-11-25 用户的截图：fill / value 连错三次，四次失败后停下）
ACTION_ALIASES = {"fill": "type", "input": "type", "enter_text": "type", "type_text": "type", "fill_in": "type", "write": "type",
                  "press": "key", "press_key": "key", "keypress": "key", "key_press": "key", "keyboard": "key",
                  "select_option": "select", "choose": "select", "pick": "select",
                  "tap": "click", "click_element": "click", "go_back": "back", "navigate_back": "back",
                  "upload_file": "upload", "set_input_files": "upload", "file_upload": "upload"}
TEXT_ALIASES = ("value", "content", "input", "string", "keys", "key", "option", "values", "path", "file", "filepath")
REF_ALIASES = ("element_ref", "ref_id", "element_id", "target_ref")
NOTE_KEYS = ("element", "description", "reason", "thought", "explanation")    # 只是写给人看的说明（Playwright MCP 的 element）


def fix_do(args):
    """browser_do 的参数校正。只改明确同义的，不猜。"""
    a = dict(args)
    act = a.get("action")
    if isinstance(act, str):
        k = act.strip().lower().replace("-", "_").replace(" ", "_")
        a["action"] = ACTION_ALIASES.get(k, k if k in ACTIONS else act)
    for k in REF_ALIASES:
        if k in a and "ref" not in a:
            a["ref"] = a.pop(k)
    for k in TEXT_ALIASES:
        if k in a and "text" not in a:
            v = a.pop(k)
            if isinstance(v, list) and len(v) == 1:
                v = v[0]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = str(v)
            a["text"] = v
    for k in NOTE_KEYS:
        if k in a and isinstance(a[k], str):
            a.pop(k)
    if isinstance(a.get("text"), (int, float)) and not isinstance(a.get("text"), bool):
        a["text"] = str(a["text"])
    if isinstance(a.get("submit"), str) and a["submit"].strip().lower() in ("true", "false"):
        a["submit"] = a["submit"].strip().lower() == "true"
    return a

NEED_REF = ("click", "type", "select", "upload")
NEED_TEXT = ("type", "select", "key", "upload")
ROLE_CN = {"button": "按钮", "link": "链接", "textbox": "输入框", "searchbox": "搜索框", "checkbox": "勾选框",
           "radio": "单选项", "combobox": "下拉框", "listbox": "列表", "option": "选项", "tab": "标签",
           "menuitem": "菜单项", "switch": "开关", "spinbutton": "数字框", "cell": "单元格", "row": "行"}
DELETE_CN = ("删除", "移除", "作废")
DELETE_EN = re.compile(r"\b(delete|remove)\b", re.I)
# 动钱的、注销账号的（版本 39 从"删除"那一级里分出来，级别 pay）：任何批准方式下都先问，全放行也问。
# 全放行下别的都不弹卡了，唯独这一种留着——钱出去了追不回来，用户的话里说了"付款"也要再看一眼金额和收款方。
PAY_CN = ("支付", "付款", "转账", "购买", "下单", "注销", "汇款", "充值", "提现")
PAY_EN = re.compile(r"\b(pay|payment|purchase|buy|checkout|transfer|withdraw)\b", re.I)
SUBMIT_CN = ("提交", "发送", "确认", "保存", "发布", "批准", "同意", "驳回", "审批通过")
SUBMIT_EN = re.compile(r"\b(submit|send|confirm|save|publish|approve|reject)\b", re.I)
BUTTONISH = ("button", "link", "menuitem", "tab")      # 按名字判断"提交"只看这些（勾选框叫"我确认…"不算提交）
# 用你自己的 Chrome 时（版本 31）判"提交"更严：用的是你登录着的账号，宁可多问。
# 多认一批动词；不限于按钮（很多网页的"按钮"是普通的块）；回车在哪都算（聊天框里回车就是发送）；只有图标、没有名字的按钮也算
OWN_SUBMIT_CN = SUBMIT_CN + ("确定", "通过", "拒绝", "回复", "转发", "评论", "发表", "预订", "预约", "报名", "邀请", "分享",
                             "撤回", "撤销", "接受", "签收", "签到", "打卡", "订阅", "退订", "点赞", "关注", "投票", "办理", "完成")
OWN_SUBMIT_EN = re.compile(r"\b(submit|send|confirm|save|publish|approve|reject|post|reply|forward|comment|book|order|invite|share|"
                           r"accept|decline|ok|yes|agree|sign|subscribe|unsubscribe|follow|unfollow|like|vote|rsvp|done|finish|"
                           r"complete|apply|register|join|leave|archive|resolve|merge)\b", re.I)
OWN_NOT_CLICKY = ("checkbox", "radio", "switch", "textbox", "searchbox", "combobox", "listbox", "option", "spinbutton", "slider")
ENTER_KEYS = ("enter", "return", "numpadenter")
SPACE_KEYS = ("space", "spacebar")
OWN_LINK_TEXT = ("这一步会去 %s，不在“你自己的 Chrome”允许的名单里，没有点。在你自己的 Chrome 里只能去名单里的网站；"
                 "需要的话请用户把它加进名单（设置 → 联网和网页 → 你自己的 Chrome）。")
BOUND_TEXT = ("未执行：页面和批准时不一样了（批准的是「%s」，现在这一步是「%s」）。先用 browser_look 看一下页面，"
              "还要做的话重新发这个操作。")


def own_submit_like(action, text, submit, info):
    """在你自己的 Chrome 里，这一步算不算"提交"（任何批准方式下都先问）。"""
    if submit or action == "upload":
        return True
    info_role = (info or {}).get("role") or ""
    name = (info or {}).get("name") or ""
    if action == "key":
        raw = str(text or "")
        key = raw.strip().lower().split("+")[-1]
        if key in ENTER_KEYS:
            return True                             # 聊天框、搜索框、表单里回车都可能是"发出去"
        if raw == " " or key in SPACE_KEYS:
            if info is None:
                return True                         # 不知道焦点在哪：按空格可能就是按了某个按钮
            action = "click"                        # 空格按在按钮上 = 点它
        else:
            return False
    if action != "click" or info is None:
        return False
    if info.get("submit_button"):
        return True
    if info_role in OWN_NOT_CLICKY:
        return False                                # 勾选框叫"我确认…"、输入框叫"回复内容"：点它不是提交
    if info_role in ("button", "menuitem") and not name.strip():
        return True                                 # 只有图标的按钮：看不出是做什么的
    return any(w in name for w in OWN_SUBMIT_CN) or bool(OWN_SUBMIT_EN.search(name))


def own_target(ctx, action, text, submit, info):
    """在你自己的 Chrome 里，这一步会把标签页带去哪个名单以外的网站：返回那个网站，没有就 None。
    点链接看链接的网址；提交表单（点提交按钮、表单里回车、submit 参数）看表单提交到的网址。"""
    if info is None:
        return None
    urls = []
    key = str(text or "").strip().lower().split("+")[-1] if action == "key" else ""
    if action == "click" or key in ENTER_KEYS or key in SPACE_KEYS or str(text or "") == " ":
        urls.append(info.get("href") or "")
    if info.get("in_form") and (submit or info.get("submit_button") or key in ENTER_KEYS):
        urls.append(info.get("form_action") or "")
    for u in urls:
        if re.match(r"^https?://", u or "", re.I) and not _own_ok(ctx, u):
            return bmod.host_of(u) or u
    return None
CAPTCHA = re.compile(r"(验证码|校验码|动态码|动态密码|短信码|captcha|otp|one[- ]?time|verification code|2fa|totp)", re.I)
PASSWORD_TEXT = "密码要由用户自己输入。请用 ask_user 请用户在网页面板里输入（面板就是对话右边显示的这个网页），输完告诉你再继续。"
CAPTCHA_TEXT = "验证码要由用户自己输入。请用 ask_user 请用户在网页面板里输入，输完告诉你再继续。"
# 整页的人机验证（Cloudflare、滑块、点选图片等）：不自己做，交给用户（docs/操控电脑.md 9.5）
HUMAN_CHECK = re.compile(r"(人机验证|安全验证|请完成验证|完成下方验证|拖动滑块|滑动验证|向右滑动|点击按钮进行验证|请按顺序点击|确认您?是真人|"
                         r"验证您?是真人|我不是机器人|verify you are human|are you a robot|i'?m not a robot|checking your browser|"
                         r"just a moment|recaptcha|hcaptcha|turnstile|captcha)", re.I)
# 网址本身就说明是验证页（Google 的"异常流量"、Cloudflare 的检查页……）
HUMAN_URL = re.compile(r"(/sorry/|challenges\.cloudflare\.com|/cdn-cgi/challenge|/captcha|captcha\.|/challenge\b|/verify/human)", re.I)
HUMAN_TEXT = ("【这个页面还在要求人机验证】不要自己尝试点选、拖动或输入验证内容，也不要想办法绕过。"
              "用户已经处理过这个网站的验证了，没有过去：不要再反复打开或查看它，换个网站或数据来源，或者停下来告诉用户这一步做不了。")

# 人机验证交给用户（docs/操控电脑.md 9.8）：程序停下来，在对话和网页面板里请用户自己完成；
# 员工点原卡的“我做完了，继续”才复核原网页；聊天输入和队列均独立处理。
HANDOFF_Q = "请在任务打开的网页里亲自完成验证。在右侧面板中可以用鼠标点选，也可以按住左键拖动后松开。"
OWN_HANDOFF_Q = "请在你的 Chrome 里「助手」那组标签页上亲自完成验证，做完点下面的按钮。"
# 版本 30：用你自己的 Chrome 时，只能去"允许的网站"（设置 → 操作网页 → 你自己的 Chrome）
OWN_SITE_TEXT = ("这个网站不在“你自己的 Chrome”允许的名单里：%s。在你自己的 Chrome 里只能打开名单里的网站"
                 "（设置 → 操作网页 → 你自己的 Chrome → 允许的网站）。不要换个网址绕过；需要的话请用户把它加进名单。")
OWN_LEFT_TEXT = ("这个标签页现在在 %s，不在“你自己的 Chrome”允许的名单里：它的内容我不看，也不在上面操作。"
                 "回到名单里的网站（browser_open），或者请用户把这个网站加进名单。")
HANDOFF_DONE = "我做完了，继续"
HANDOFF_GIVEUP = "做不了，换个办法"
HANDOFF_QUIET = 600             # 用户处理过的那一页，这么久里不再请第二次
LOOP_TEXT = "同一个动作已经连做 3 次，页面没有变化。换个办法（先用 browser_look 看一下），或者问用户。"


def _enabled(ctx):
    from .. import capability
    return capability.get(ctx.rt).ok("browser")


def _vision(ctx):
    from .. import capability
    try:
        return capability.get(ctx.rt).ok("browser_vision")
    except Exception:
        return False


def _mgr(ctx):
    return bmod.get(ctx.rt)

def agent_screen_tool(handler=None, *, desktop=False):
    """工具返回前再次核对控制权，涵盖缓存结果与整屏截图。"""
    if handler is None:
        return lambda fn: agent_screen_tool(fn, desktop=desktop)

    @wraps(handler)
    def guarded(ctx, *args, **kwargs):
        try:
            with _mgr(ctx).agent_access(None if desktop else ctx.sid, should_stop=_should_stop(ctx)):
                return handler(ctx, *args, **kwargs)
        except (bmod.EmployeeControl, bmod.Stopped) as exc:
            raise ToolError(str(exc)) from exc
    return guarded


def _should_stop(ctx):
    def f():
        rt = ctx.rt
        if getattr(rt, "closing", False):
            return True
        runner = getattr(ctx, "runner", None)
        lv = runner.live() if runner is not None and hasattr(runner, "live") else None
        return bool(lv is not None and (lv.cancel or lv.pause))
    return f


def _counters(ctx):
    runner = getattr(ctx, "runner", None)
    return getattr(runner, "counters", None)


def _count_action(ctx):
    c = _counters(ctx)
    if c is None:
        return
    from ..context import limit_of
    limit = int(limit_of(ctx.cfg.get("browser", "max_actions", default=0)))     # 0 = 不限（版本 33 起的默认）
    n = getattr(c, "browser_actions", 0)
    if limit and n >= limit:
        raise ToolError("这次运行里浏览器动作已经做了 %d 次，先停下来，把进展告诉用户。" % n)
    c.browser_actions = n + 1


def _limit(ctx, after=False):
    from .. import capability
    try:
        cw = capability.get(ctx.rt).feature_context("browser")
    except Exception:
        cw = ctx.cfg.get("model", "context_window", default=32768)
    return pageview.budget(cw, after)


def _cache_view(ctx, tab, version, *, more=None, refs=None):
    m = _mgr(ctx)
    with m.lock:
        m.agent_epoch(ctx.sid)
        if m.tab(ctx.sid) is not tab or tab.version != version:
            raise ToolError(bmod.STALE_TEXT)
        if more is not None:
            tab.more = more
        if refs is not None:
            tab.refs = refs


def _cfg(ctx):
    return getattr(ctx, "cfg", None) or getattr(getattr(ctx, "rt", None), "cfg", None)


def _own(ctx):
    from .. import chrome_relay
    cfg = _cfg(ctx)
    return cfg is not None and chrome_relay.own_mode(cfg)


def _own_ok(ctx, url):
    from .. import chrome_relay
    return chrome_relay.host_ok(url, chrome_relay.own_conf(_cfg(ctx))["sites"])


def own_guard(ctx, t):
    """用你自己的 Chrome 时：标签页跑到了名单以外的网站，内容不看、也不操作（你的账号在那个网站上也是登录着的）。"""
    if t is not None and _own(ctx) and not _own_ok(ctx, t.url):
        raise ToolError(OWN_LEFT_TEXT % (bmod.host_of(t.url) or t.url))


def _render_view(ctx, tab, after=False):
    own_guard(ctx, tab)
    version, snapshot = tab.version, tab.snap
    text, rest = pageview.render(snapshot, tab.title, tab.url, _limit(ctx, after))
    _cache_view(ctx, tab, version, more=rest, refs=pageview.refs(pageview.parse(snapshot)))
    return text


def _view(ctx, t, after=False, prefix="", image=False):
    note = ""
    if human_check(t):
        r = handoff(ctx, _mgr(ctx), t)
        if r is not None:
            note, t = r
            if t is None:
                return prefix + note
    text = _render_view(ctx, t, after)
    if note:
        text = note + "\n" + text
    elif human_check(t):
        text += "\n" + HUMAN_TEXT
    text = prefix + text
    if image and _vision(ctx):
        from . import WithImage
        try:
            return WithImage(text, _mgr(ctx).screenshot(ctx.sid))
        except bmod.EmployeeControl:
            raise
        except bmod.BrowserError:
            return text + "\n（截图没有成功）"
    return text


def human_check(t):
    """页面像是在要求人机验证：看网址、标题和页面开头（不看整页，免得正文里提到"验证码"就误判）。"""
    head = (t.title or "") + "\n" + "\n".join((t.snap or "").splitlines()[:60])
    url = getattr(t, "url", "") or ""
    try:
        from urllib.parse import urlsplit
        u = urlsplit(url)
        path = u.netloc + u.path
    except Exception:
        path = url
    return bool(HUMAN_CHECK.search(head) or (path and HUMAN_URL.search(path)))


def _answer_of(rt, sid, cid, question_seq):
    for e in rt.store.events(sid, since=question_seq, types=("answer", "question")):
        p = e["payload"]
        if p.get("call_id") == cid:
            if e["type"] == "question":
                break
            if p.get("question_seq") == question_seq and (p.get("closed") or p.get("source") == "card"):
                return p
    return None


# 交给用户的三种事（版本 18 加了后两种：原来只是报错让模型再去问一遍，现在和人机验证走同一条路）。
# 参考：OpenClaw"登录由人在浏览器里完成，不把密码交给模型"；Cloudflare / Browserbase / BrowserAct 的 handoff 都把登录、短信码和验证码放在一起。
HANDOFF_WHAT = {
    "check": {"label": "人机验证", "q": None, "undone": "页面看起来还在验证"},
    "password": {"label": "输入密码", "undone": "页面还停在原来那一页",
                 "q": "密码只能由你自己输入。请在任务打开的网页里输入并登录。"},
    "code": {"label": "输入验证码", "undone": "页面还停在原来那一页",
             "q": "请在任务打开的网页里自己输入短信码或动态验证码。"},
}


def _page_mark(t):
    """这一页是哪一页：同一份文档、同一个地址（不看 # 后面）。"""
    return (getattr(t, "doc", None), (getattr(t, "url", "") or "").split("#", 1)[0])


def _blocked(what, t, mark, field):
    """登录页重新载入或跳到带报错参数的地址时，只要原输入框还在就继续等。"""
    if what == "check":
        return human_check(t)
    doc, url = _page_mark(t)
    if url == mark[1] and (doc is None or mark[0] is None or doc == mark[0] or field is None):
        return True
    return field is not None and field in pageview.refs(pageview.parse(t.snap)).values()


def _stuck_sites(m):
    """没过去的交接：{(对话, 网站, 哪种事): 时间}。记在浏览器管理器上，换了标签页、换了网址也还在。"""
    d = getattr(m, "handoff_stuck", None)
    if d is None:
        d = m.handoff_stuck = {}
    return d


def _mark_stuck(m, sid, what, *urls):
    with m.lock:
        d = _stuck_sites(m)
        for u in urls:
            h = bmod.host_of(u or "")
            if h:
                d[(sid, h, what)] = time.time()


def _is_stuck(m, sid, what, url):
    with m.lock:
        return time.time() - _stuck_sites(m).get((sid, bmod.host_of(url or ""), what), 0) < HANDOFF_QUIET


STUCK_TEXT = ("这个网站刚才已经请用户处理过一次，没有过去。%d 分钟内不会再请用户：不要反复打开、查看或重试这个网站；"
              "换一个网站或数据来源，或者停下来把卡在哪一步告诉用户。" % (HANDOFF_QUIET // 60))


def handoff(ctx, m, t, what="check", field=None):
    """持有原网页直到员工在原卡上明确作出选择。等候期间只等本机账本通知。

    同一个网站的同一种事，用户处理过一次还没过去（页面还在验证、或者用户说做不了），HANDOFF_QUIET 之内不再出第二张卡。
    起因：用户反馈"卡在死循环"——页面一直要求验证（Google 对自动化的浏览器常常这样），原来是每看一眼就再出一张卡，
    用户点完又报"还在验证"，没完没了；而且原来只按网址记，验证页的网址每次都不一样，等于没记。"""
    from ..loop import Shutdown
    rt, sid, cid = ctx.rt, ctx.sid, getattr(ctx, "call_id", None)
    if getattr(ctx, "is_sub", False) or not cid or not sid:
        return None
    m = m or _mgr(ctx)
    seen = getattr(t, "handed", None)
    if seen is None:
        seen = t.handed = {}
    if time.time() - seen.get(t.url, 0) < HANDOFF_QUIET or _is_stuck(m, sid, what, t.url):
        return None
    original_url = t.url
    mark = _page_mark(t)
    words = HANDOFF_WHAT[what]
    tag = "【%s】" % words["label"]
    with rt.cv:
        if rt.handoff_seq(sid) or m.current_handoff(sid) is not None:
            raise ToolError("员工已接管网页，请等待原任务卡交还。")
        target = m.take_handoff(sid, t, from_snapshot=True)
        try:
            q = rt.create_handoff(sid, {
                "call_id": cid, "action_id": getattr(ctx, "action_id", None),
                "question": words["q"] or (OWN_HANDOFF_Q if _own(ctx) else HANDOFF_Q), "options": [HANDOFF_DONE, HANDOFF_GIVEUP],
                "kind": "human_check", "what": what, "host": bmod.host_of(original_url), "title": t.title or "", "url": original_url})
        except BaseException:
            m.release_handoff(sid, target)
            raise

    seq = q["seq"]
    accepted = False
    wait_started = time.monotonic()
    stop = _should_stop(ctx)
    try:
        with rt.cv:
            while True:
                if rt.closing:
                    raise Shutdown()
                answer = _answer_of(rt, sid, cid, seq)
                if answer is not None:
                    accepted = True
                    break
                if stop():
                    accepted = True
                    raise ToolError(tag + "用户已停止这次接手，无法核实这一步是否完成。")
                rt.cv.wait()
            counters = _counters(ctx)
            if counters is not None:
                counters.waited += time.monotonic() - wait_started
        if answer.get("closed"):
            raise ToolError(tag + "本次接手已结束，无法核实这一步是否完成。")
        said = answer.get("text")
        context = ("\n" + answer["hook_context"]) if answer.get("hook_context") else ""
        if said == HANDOFF_GIVEUP:
            seen[original_url] = time.time()
            _mark_stuck(m, sid, what, original_url)
            return (tag + "用户说：%s。不要自己去做，也不要想办法绕过验证；换一个网站或数据来源，或者告诉用户这一步做不了。" % said + context, None)
        if said != HANDOFF_DONE:
            raise ToolError(tag + "没有收到原卡的完成确认，无法核实这一步是否完成。")
        try:
            tab = m.verify_handoff(sid, target)
        except bmod.TabClosed as exc:
            raise ToolError(tag + "用户已交还网页。任务网页已关闭，请重新打开网页。无法核实这一步是否完成。") from exc
        except bmod.BrowserError as exc:
            raise ToolError(tag + "用户已交还网页。暂时读不到原任务网页，无法核实这一步是否完成。") from exc
        finally:
            if rt.closing:
                raise Shutdown()
        if _blocked(what, tab, mark, field):
            seen[original_url] = seen[tab.url] = time.time()
            _mark_stuck(m, sid, what, original_url, tab.url)
            raise ToolError(tag + words["undone"] + "，无法核实这一步已完成。" + STUCK_TEXT)
        seen[original_url] = seen[tab.url] = time.time()
        return (tag + "用户已在原卡交还网页。下面是重新读取的原网页，接着做%s。" % ("" if what == "check" else "（不要再去填那个框）") + context, tab)
    finally:
        with rt.cv:
            if accepted and not rt.closing:
                m.release_handoff(sid, target, resume_tool=True)
                rt.finish_handoff(sid, seq)


def _allowed(ctx, host):
    return bmod.domain_match(host, ctx.cfg.get("browser", "allowed_domains") or [])


def _display(title, t=None, host=None, text=""):
    return {"kind": "browser", "title": title, "page": (t.title if t else "") or "",
            "host": host if host is not None else (bmod.host_of(t.url) if t else ""), "text": text or ""}


def _el_desc(info, ref):
    if not info:
        return "元素 %s" % ref
    role = ROLE_CN.get(info.get("role"), "元素")
    name = info.get("name") or ""
    return "%s「%s」" % (role, name) if name else "%s %s" % (role, ref)


# ---------------- 风险判定（带缓存：同一页面、同样参数，判定结果不变） ----------------

def assess_open(ctx, args):
    url, why = bmod.check_url(args.get("url"), ctx.cfg, getattr(ctx.rt, "http_port", None))
    host = bmod.host_of(url)
    disp = _display("打开 %s" % (host or url), None, host)
    if why:
        return {"risk": "none", "refuse": why, "display": disp, "url": url}
    if _own(ctx):
        if not _own_ok(ctx, url):
            return {"risk": "none", "refuse": OWN_SITE_TEXT % (host or url), "display": disp, "url": url}
        return {"risk": "read", "refuse": None, "display": disp, "url": url}       # 名单是你自己定的
    from .web import site_risk          # 和 web_fetch 同一条规矩（版本 29）：允许名单里的、文件夹设成"直接打开"的不问
    return {"risk": site_risk(ctx, host), "refuse": None, "display": disp, "url": url}


def _words(info):
    return " ".join(str(info.get(k) or "") for k in ("name", "label"))


def assess_do(ctx, args):
    m = _mgr(ctx)
    try:
        with m.agent_access(ctx.sid, should_stop=_should_stop(ctx)):
            return _assess_cached(ctx, args, m)
    except bmod.EmployeeControl as exc:
        return {"risk": "none", "refuse": str(exc), "display": _display("员工正在操作网页"), "info": None}


def _assess_cached(ctx, args, m):
    t = m.tab(ctx.sid)
    key = (ctx.sid, t.version if t else -1, json.dumps(args, sort_keys=True, ensure_ascii=False))
    hit = m.assess_cache.get(key)
    if hit is not None:
        return hit
    res = _assess_do(ctx, args, m, t)
    with m.lock:
        m.agent_epoch(ctx.sid)
        if len(m.assess_cache) > 200:
            m.assess_cache.clear()
        m.assess_cache[key] = res
    return res


def _assess_do(ctx, args, m, t):
    action = args.get("action")
    ref = (args.get("ref") or "").strip() or None
    text = args.get("text")
    submit = bool(args.get("submit"))

    def refuse(msg, title="网页操作"):
        return {"risk": "none", "refuse": msg, "display": _display(title, t), "info": None}
    if action not in ACTIONS:
        return refuse("action 只能是 %s 之一。" % "、".join(ACTIONS))
    if action in NEED_REF and not ref:
        return refuse("%s 需要 ref：要操作的元素编号（页面概况里的 [ref=…]）。" % action)
    if action in NEED_TEXT and not (isinstance(text, str) and text.strip() if action != "type" else isinstance(text, str)):
        need = {"type": "要填的文字", "select": "要选的选项", "key": "按键名，例如 Enter", "upload": "工作区里的文件路径"}[action]
        return refuse("%s 需要 text：%s。" % (action, need))
    if t is None:
        return refuse("还没有打开网页，先用 browser_open 打开一个网址。")
    if _own(ctx) and not _own_ok(ctx, t.url):
        return refuse(OWN_LEFT_TEXT % (bmod.host_of(t.url) or t.url))
    info = None
    if ref:
        info = m.inspect(ctx.sid, ref)
        if info is None:
            why = getattr(m, "inspect_reason", None)
            return refuse(why(ctx.sid, ref) if callable(why) else bmod.STALE_TEXT)
    desc = _el_desc(info, ref)
    shown = ""
    if action == "click":
        title = "点击" + desc
    elif action == "type":
        title, shown = "在%s里填写" % desc, text
    elif action == "select":
        title, shown = "在%s里选择「%s」" % (desc, text), text
    elif action == "key":
        title = "按键 %s" % text + ("（在%s上）" % desc if ref else "")
    elif action == "back":
        title = "后退"
    else:
        title, shown = "上传文件到%s" % desc, text
    disp = _display(title, t, text=shown)
    if info is not None and action in ("type", "key"):
        if info.get("type") == "password" or "password" in (info.get("autocomplete") or ""):
            return {"risk": "none", "refuse": PASSWORD_TEXT, "display": disp, "info": info}
        if CAPTCHA.search(_words(info)) or "one-time-code" in (info.get("autocomplete") or ""):
            return {"risk": "none", "refuse": CAPTCHA_TEXT, "display": disp, "info": info}
    name = (info or {}).get("name") or ""
    if info is not None and (any(w in name for w in PAY_CN) or PAY_EN.search(name)):
        risk = "pay"
    elif info is not None and (any(w in name for w in DELETE_CN) or DELETE_EN.search(name)):
        risk = "delete"
    elif (submit or action == "upload"
          or (action == "key" and str(text).strip().lower() == "enter"
              and (info is None or (info.get("in_form") and info.get("tag") == "input")))
          or (action == "click" and info is not None
              and (info.get("submit_button")
                   or (info.get("role") in BUTTONISH and (any(w in name for w in SUBMIT_CN) or SUBMIT_EN.search(name)))))):
        risk = "submit"
    else:
        risk = "web"
    if _own(ctx):
        away = own_target(ctx, action, text, submit, info)
        if away:
            return {"risk": "none", "refuse": OWN_LINK_TEXT % away, "display": disp, "info": info}
        if risk == "submit" or (risk not in ("delete", "pay") and own_submit_like(action, text, submit, info)):
            risk = "own_submit"     # 你自己的 Chrome 里提交、发送、上传：任何批准方式下都先问
        return {"risk": risk, "refuse": None, "display": disp, "info": info}
    if risk == "web" and not _allowed(ctx, bmod.host_of(t.url)):
        risk = "external"           # 跳到了允许名单以外的网站：至少按"对外"
    return {"risk": risk, "refuse": None, "display": disp, "info": info}


def check_bound(ctx, a):
    """批准绑定具体内容（版本 31）。动手前再核对两件事，不一样就不做：
    1. 这一步现在的级别和登记时不一样，而且现在这一级是要先问的（两个内核各有一层同样的检查，这里是最后一道）；
    2. 用户点过批准的：卡片上写的是哪个元素、哪个网站，现在要动的还是不是它
       （同一条回复里前一步换了页面，同一个编号就可能是另一个按钮）。"""
    store, aid = getattr(ctx, "store", None), getattr(ctx, "action_id", None)
    act = store.action(aid) if store is not None and aid else None
    if not act or act.get("tool") != "browser_do":
        return
    cfg = _cfg(ctx)
    mode = policy.mode_of(cfg) if cfg is not None else "auto"
    now = a["display"].get("title") or ""
    if policy.drifted(act.get("risk"), a["risk"], mode, store.tool_setting("browser_do")):
        raise ToolError(BOUND_TEXT % (policy.RISK_LABEL.get(act.get("risk"), act.get("risk")), now))
    card = None
    try:
        rows = store.q("SELECT payload FROM events WHERE session_id=? AND type='approval_requested' ORDER BY seq DESC LIMIT 30",
                       (ctx.sid,))
        for r in rows:
            p = json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
            if p.get("action_id") == aid:
                card = p.get("display") if isinstance(p.get("display"), dict) else None
                break
    except Exception:
        card = None
    if card and card.get("title") and (card["title"] != now or (card.get("host") or "") != (a["display"].get("host") or "")):
        raise ToolError(BOUND_TEXT % (card["title"], now))


def _risk_open(ctx, args):
    return assess_open(ctx, args)["risk"]


def _disp_open(ctx, args):
    return assess_open(ctx, args)["display"]


def _risk_do(ctx, args):
    return assess_do(ctx, args)["risk"]


def _disp_do(ctx, args):
    return assess_do(ctx, args)["display"]


def _disp_look(ctx, args):
    m = _mgr(ctx)
    if m.current_handoff(ctx.sid):
        return _display("员工正在操作网页")
    t = m.tab(ctx.sid)
    f = (args.get("find") or "").strip() if isinstance(args.get("find"), str) else ""
    return _display("在页面里找「%s」" % f if f else "看页面", t)


def _look_variant(ctx, t):
    """看网页截图可用时，browser_look 多一个 image 参数。"""
    if not _vision(ctx):
        return t
    props = dict(t.props)
    props["image"] = {"type": "boolean", "description": "附上截图"}
    return t.with_parameters(props)


# ---------------- 工具 ----------------

@tool("browser_open", "在对话右边的网页面板里打开网址，返回页面概况。只是查资料用 web_search、web_fetch", {"url": S("网址")}, risk=_risk_open, enabled=_enabled, display=_disp_open,
      output=S(""))
def browser_open(ctx, url):
    a = assess_open(ctx, {"url": url})
    if a["refuse"]:
        raise ToolError(a["refuse"])
    return _open_allowed(ctx, a["url"])


@agent_screen_tool
def _open_allowed(ctx, url):
    _count_action(ctx)
    m = _mgr(ctx)
    try:
        t = m.open(ctx.sid, url, _should_stop(ctx))
    except bmod.BrowserError as e:
        raise ToolError(str(e))
    except Exception as e:
        raise ToolError("打开失败：%s" % _short(e))
    return "已打开 %s。\n%s" % (bmod.host_of(t.url) or t.url, _view(ctx, t))


@tool("browser_look", "看当前页面。不带参数返回概况；find 在整页找文字；more 接着往下看",
      {"find": S("要找的文字"), "more": {"type": "boolean", "description": "接着上次往下看"}},
      required=[], enabled=_enabled, display=_disp_look, variant=_look_variant,
      output=S(""))
@agent_screen_tool
def browser_look(ctx, find=None, more=False, image=False):
    m = _mgr(ctx)
    t = m.tab(ctx.sid)
    if t is None:
        raise ToolError("还没有打开网页，先用 browser_open 打开一个网址。")
    _count_action(ctx)
    own_guard(ctx, t)
    if more and not find:
        if not t.more:
            return "已经看到页面末尾了，没有更多内容。"
        version = t.version
        text, rest = pageview.cut(["页面：%s" % t.title, "网址：%s（接着上次往下）" % t.url], t.more, _limit(ctx))
        _cache_view(ctx, t, version, more=rest)
        return "接着往下看。\n" + text
    try:
        m.look(ctx.sid, _should_stop(ctx))
    except bmod.BrowserError as e:
        raise ToolError(str(e))
    if find:
        own_guard(ctx, t)
        version, snapshot = t.version, t.snap
        hits, total = pageview.find(snapshot, find)
        _cache_view(ctx, t, version, refs=pageview.refs(pageview.parse(snapshot)))
        if not hits:
            return "页面里没有找到「%s」。" % find
        head = "在页面里找到「%s」%d 处%s。" % (find, total, "，只列前 %d 处" % len(hits) if total > len(hits) else "")
        return head + "\n" + pageview.wrap(["页面：%s" % t.title, "网址：%s" % t.url], hits)
    return _view(ctx, t, prefix="看了页面。\n", image=image)


TYPE_MAX = 500              # 「资料不外传」开着时，往公司外面的网页的一个输入框里最多填这么多字


def _keep_inside(ctx, action, url, text):
    """「资料不外传」（agent/egress.py）：网页在公司外面时，不能往上面传文件，也不能把资料里的原话填进去。
    公司里面的网页（内网地址、设置里列的公司网址）不受影响。"""
    from .. import egress
    cfg = ctx.rt.cfg
    if action not in ("type", "upload") or not egress.keep_inside(cfg) or egress.is_inside_url(url or "", egress.inside_hosts(cfg)):
        return
    host = egress.host_of(url) or "这个网页"
    if action == "upload":
        raise ToolError(egress.UPLOAD_TEXT % host)
    try:
        egress.check_outgoing(ctx.rt, ctx.sid, text, "往公司外面的网页（%s）里填的字" % host, "", limit=TYPE_MAX)
    except egress.Blocked as e:
        raise ToolError(str(e))


@tool("browser_do", "在页面上做一个动作，返回结果和新的页面概况",
      {"action": S("click、type、select、key、back、upload 之一", list(ACTIONS)), "ref": S("元素编号，如 e13"),
       "text": S("要填的字、选项、按键名或工作区文件路径"), "submit": {"type": "boolean", "description": "这一步是提交"}},
      required=["action"], risk=_risk_do, display=_disp_do, enabled=_enabled, fix=fix_do,
      output=S(""))
@agent_screen_tool
def browser_do(ctx, action, ref=None, text=None, submit=False):
    args = {"action": action}
    for k, v in (("ref", ref), ("text", text), ("submit", submit)):
        if v not in (None, False, ""):
            args[k] = v
    m = _mgr(ctx)
    t = m.tab(ctx.sid)
    # 执行前再判一次（页面可能变了）：密码框、验证码、失效的编号都在这里拦住
    a = _assess_do(ctx, args, m, t)
    if a["refuse"]:
        # 密码、验证码：不替用户填，也不只是报个错——直接请用户在面板里自己输，输完接着做
        what = "password" if a["refuse"] == PASSWORD_TEXT else "code" if a["refuse"] == CAPTCHA_TEXT else None
        r = handoff(ctx, m, t, what, field=(a["info"]["role"], a["info"]["name"])) if what else None
        if r is None:
            raise ToolError(a["refuse"])
        note, t = r
        if t is None:
            return note
        return note + "\n" + _render_view(ctx, t, after=True)
    check_bound(ctx, a)
    ref = (ref or "").strip() or None
    key = json.dumps([action, ref, text], ensure_ascii=False)
    before = t.digest()
    h = t.history
    if len(h) >= 2 and all(x[0] == key and x[1] == x[2] == before for x in h[-2:]):
        raise ToolError(LOOP_TEXT)
    _count_action(ctx)
    _keep_inside(ctx, action, t.url, text)
    path = None
    if action == "upload":
        try:
            path = policy.resolve(ctx.root, text)
        except policy.PathError as e:
            raise ToolError(str(e))
        if not os.path.isfile(path):
            raise ToolError("工作区里没有这个文件：%s" % text)
    act = action
    payload = path if action == "upload" else text
    if action == "type" and submit:
        act = "type"
    try:
        r = m.act(ctx.sid, act, ref, payload, accept_dialogs=bool(submit), should_stop=_should_stop(ctx))
        if action == "type" and submit:
            r2 = m.act(ctx.sid, "enter", ref, None, accept_dialogs=True, should_stop=_should_stop(ctx))
            r = {"new_tabs": r["new_tabs"] + r2["new_tabs"], "dialogs": r["dialogs"] + r2["dialogs"],
                 "downloads": r["downloads"] + r2["downloads"]}
    except bmod.BrowserError as e:
        raise ToolError(str(e))
    except Exception as e:
        raise ToolError("没有做成：%s" % _short(e))
    t = m.tab(ctx.sid) or t
    t.history = (h + [(key, before, t.digest())])[-6:]
    notes = []
    if r["new_tabs"]:
        notes.append("点击后打开了新标签页，已经切换过去。")
    for d in r["dialogs"]:
        if d["type"] in ("confirm", "prompt"):
            if submit:
                notes.append("页面弹出确认框「%s」，已经点了确定。" % d["message"])
            else:
                notes.append("页面弹出确认框「%s」，没有替用户点确定。如果确实要确定，再做一次同样的动作并带上 submit=true（会先征求用户同意）。"
                             % d["message"])
        elif d["type"] == "alert":
            notes.append("页面弹出提示「%s」，已关闭。" % d["message"])
    if r["downloads"]:
        from .fs import publish
        try:
            folder = policy.resolve(ctx.root, "下载", write=True)
            for p, digest in m.save_downloads(r["downloads"], folder, sid=ctx.sid, with_hash=True):
                try:
                    publish(ctx, p, "从网页下载", expected_hash=digest)
                except ToolError as e:
                    notes.append("%s：%s" % (policy.relpath(ctx.root, p), e))
                    continue
                notes.append("下载了文件：%s" % policy.relpath(ctx.root, p))
        except Exception as e:
            notes.append("下载没有保存成功：%s" % _short(e))
    head = "已" + a["display"]["title"] + "。"
    if action == "type":
        head = "已%s「%s」%s。" % (a["display"]["title"], text, "并按了回车" if submit else "")
    return "\n".join([head] + notes + [_view(ctx, t, after=True)])


def _short(e):
    s = str(e).strip().splitlines()
    return (s[0] if s else type(e).__name__)[:200]
