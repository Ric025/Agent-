"""操作桌面程序：驱动接口和注册表（docs/操控电脑.md 第 3 节）。

Windows 驱动在 agent.native，非 Windows 不导入平台依赖。测试注册的驱动优先。"""
from __future__ import annotations
from contextlib import nullcontext
from functools import lru_cache
import json, re, sys, threading


_APP = r"(?:microsoft\s+|微软\s*)?(?:excel|word|powerpoint|outlook|wps|记事本|计算器|notepad|calculator)"
_END = r"(?=\s*(?:$|[。！!；;，,]|\.(?:\s|$)))"
_LAUNCH = re.compile(
    r"^\s*(?:(?:请你?|帮我|帮忙|麻烦|先|please\b)\s*){0,4}"
    r"(?:打开|启动|切换到|open\s+|launch\s+|start\s+)\s*(?:桌面版|本机的?|本地的?)?\s*(?P<program>" + _APP + ")" + _END, re.I)
_OPENED = re.compile(r"(?:我)?(?:(?:已(?:经)?(?:为你)?(?:成功)?|成功)(?:打开|启动|切换到)了?\s*" + _APP
                     + r"|(?:打开|启动)了?\s*" + _APP + r"\s*成功|" + _APP + r"\s*已(?:经)?(?:打开|启动)|"
                     + r"(?:I (?:have )?)?(?:opened|launched|started)\s+" + _APP + r")" + _END, re.I)


def _without_launch(sentence):
    part = sentence.lstrip()
    match = _OPENED.match(part)
    if not match:
        return sentence
    # 逗号后的“但文件没有保存”等缺项仍要告诉员工。
    rest, found = re.subn(r"^\s*[，,；;]\s*(?:但(?:是)?|不过|but\b)?\s*", "", part[match.end():], flags=re.I)
    return rest if found else ""


def launch_intent(text):
    """只识别直接要求启动程序的句首。打开 Excel 表格、打开 Excel.xlsx 和询问用法走日常路径。"""
    return _LAUNCH.match(text or "")


_DIRECT = re.compile(r"(?:直接(?:操作|调用|使用|用|通过|在)|桌面版|本机(?:的|安装的)?|原生(?:操作)?|"
                     r"desktop\s+(?:app\s+)?|(?:open|use)\s+(?:the\s+)?native\s+)"
                     r"\s*(?:(?:桌面版|本机|微软|Microsoft)\s*){0,2}(word|excel)(?![A-Za-z.])", re.I)
_EDIT = re.compile(r"追加|替换|更新|改成|修改|填写|填上|写入|新建|创建|另存|保存|编辑|录入|"
                   r"\b(?:edit|append|replace|write|save|create)\b", re.I)
_NATIVE_DONE = re.compile(r"已(?:经)?(?:直接|成功)?(?:用|在|通过|调用|操作|打开|启动|切换|核对|处理|修改|追加|填|写|读|替换)|"
                          r"(?:打开|启动|修改|核对|处理|读取|写入)(?:好了|成功|完毕)|"
                          r"\b(?:opened|launched|updated|appended|verified)\b", re.I)


_PAIR = re.compile(r"\s*(?:和|与|及|、|以及|and\b|&)\s*(?:(?:桌面版|微软|Microsoft)\s*)?"
                   r"(word|excel)(?![A-Za-z.])", re.I)


def _requests(text):
    """同一句可用 Excel 读取而用 Word 写入。共享动词时核对列出的两个应用。"""
    matches = list(_DIRECT.finditer(text or ""))
    for index, match in enumerate(matches):
        start = match.start() if index else 0
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        writing = bool(_EDIT.search(text[start:end]))
        yield match[1].lower(), writing
        pair = _PAIR.match(text, match.end())
        if pair:
            yield pair[1].lower(), writing


def direct_apps(text):
    return {app for app, _ in _requests(text)}


def _app_key(value):
    name = re.sub(r"^(?:microsoft\s+|微软\s*)", "", str(value).lower().strip())
    return {"计算器": "calculator", "记事本": "notepad"}.get(name, name)


def unverified(ctx, user, answer, claimed):
    """只对明确的原生操作交付做核验。普通格式转换、用法咨询和如实报告缺项不强行启动应用。"""
    text = user["text"] or ""
    launch = launch_intent(text)
    needs = list(_requests(text))
    apps = {app for app, _ in needs}
    if not (launch or apps) or not (claimed or _NATIVE_DONE.search(answer) or _OPENED.match(answer.strip())):
        return []
    from . import capability
    if launch and not capability.get(ctx.rt).ok("desktop"):
        launch = None  # explain_unavailable 交代缺少组件等具体原因
    opened, operations = set(), {}
    for row in ctx.store.q(
        "SELECT a.tool,a.args,json_extract(e.payload,'$.content') AS content FROM events e "
        "JOIN actions a ON a.id=json_extract(e.payload,'$.action_id') AND a.session_id=e.session_id "
        "WHERE e.session_id=? AND e.seq>? AND e.type='tool_result' AND json_extract(e.payload,'$.ok')=1 "
        "AND a.state='done' AND a.call_id=json_extract(e.payload,'$.call_id') AND a.revision=e.revision "
        "AND a.tool=json_extract(e.payload,'$.tool') AND a.tool IN ('desktop_open','desktop_word','desktop_excel')",
        (ctx.sid, user["seq"])):
        args = json.loads(row["args"])
        if row["tool"] == "desktop_open":
            opened.add(_app_key(args.get("app")))
            continue
        app = row["tool"].split("_", 1)[1]
        try:
            receipt, _ = json.JSONDecoder().raw_decode(row["content"])
            if (receipt.get("verified") is True and receipt.get("action") == args["action"] and
                    receipt.get("backend") == app.title() + ".Application" and
                    (args["action"] == "read" or receipt.get("reopened") is True)):
                operations.setdefault(app, set()).add(args["action"])
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    issues = []
    if launch and _app_key(launch["program"]) not in opened:
        issues.append("没有核实指定程序已打开 " + launch["program"])
    for app in sorted(apps):
        modes = operations.get(app, set())
        write = (app, True) in needs
        if not modes or (write and not modes.difference({"read"})):
            issues.append("没有核实针对 %s 的原生%s操作" % (app.title(), "写入" if write else ""))
    return issues


_OTHER_PLACES = re.compile(r"桌面|下载|文档目录|全盘|所有(?:目录|文件夹)|(?:desktop|downloads|documents)\b", re.I)
_NOT_FOUND = re.compile(r"没(?:有)?(?:搜|查|找|看到|发现)(?:到)?|未(?:搜到|查到|找到|发现)|都没有|均没有|not found", re.I)


def explain_unavailable(ctx, user, answer):
    """模型可能只答“取消了”而漏掉系统给出的原因。保留可行的文件操作答复。"""
    if not launch_intent(user.get("text")):
        return answer
    from . import capability
    feature = capability.get(ctx.rt).feature("desktop")
    if feature["ok"] or feature.get("unknown"):
        return answer
    if ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND (type='steer' OR "
                     "(type='tool_result' AND json_extract(payload,'$.ok')=1 AND "
                     "json_extract(payload,'$.tool')='desktop_open')) LIMIT 1", (ctx.sid, user["seq"])):
        return answer
    reason = feature["reason"]
    # 不能同时把缺少组件和已经启动程序告诉员工。
    parts = [_without_launch(part) for part in re.split(r"(?<=[。！？!\n])|(?<=\.)(?=\s)", answer)]
    if _OTHER_PLACES.search(answer) and ctx.store.one(
            "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='tool_result' "
            "AND json_extract(payload,'$.tool') IN ('list_dir','search_files') "
            "AND json_extract(payload,'$.ok')=0 LIMIT 1", (ctx.sid, user["seq"])):
        # 列目录失败或查找被拒绝时，不能把工作区内的阴性结果推广到电脑其它位置。
        for i, part in enumerate(parts):
            if _OTHER_PLACES.search(part) and _NOT_FOUND.search(part):
                parts[i] = "有目录未能查完，无法确认文件是否在这些位置。"
    answer = "".join(parts).strip()
    if not answer or reason in answer:
        return answer or reason
    return reason + "\n\n" + answer


class Driver:
    """桌面驱动的接口。真实驱动继承它，实现下面几个方法。"""

    name = "base"
    platforms = ()            # 例如 ("win32",)；sys.platform 以其中之一开头才会被选用
    needs_vision = False      # 驱动需要模型看截图才能用
    structured = False
    office = False

    def session(self, ctx):
        return nullcontext(self)

    def available(self):
        """(能不能用, 原因)。"""
        return False, "没有实现"

    def open_app(self, name):
        """打开或切换到一个程序。返回一句结果。"""
        raise NotImplementedError

    def look(self, image=False):
        """返回 {"title": 窗口标题, "text": 界面元素清单（每行一个元素，带编号）, "image": PNG 字节或 None}。"""
        raise NotImplementedError

    def do(self, action, target, text):
        """做一个动作（click、type、key……）。target 是元素编号或名字。返回一句结果。"""
        raise NotImplementedError


_lock = threading.Lock()
DRIVERS = []


def register(driver):
    """注册一个驱动（实例）。后注册的排在前面，方便测试覆盖。"""
    with _lock:
        DRIVERS.insert(0, driver)
    return driver


def unregister(driver):
    with _lock:
        if driver in DRIVERS:
            DRIVERS.remove(driver)


@lru_cache(maxsize=1)
def _windows():
    from .native import WindowsDriver
    return WindowsDriver()


def current():
    """按当前系统选驱动：平台对得上、而且 available() 为真的第一个。没有返回 None。"""
    with _lock:
        ds = list(DRIVERS)
    if sys.platform == "win32":
        ds.append(_windows())
    for d in ds:
        if d.platforms and not any(sys.platform.startswith(p) for p in d.platforms):
            continue
        try:
            ok, _ = d.available()
        except Exception:
            ok = False
        if ok:
            return d
    return None


def component_ok():
    d = current()
    if d is None:
        return False, "这台电脑上还没有桌面操控组件"
    return True, ""
