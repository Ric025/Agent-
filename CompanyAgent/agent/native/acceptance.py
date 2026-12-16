"""本机 Windows 验收。只能使用内置 Windows 驱动和隔离的合成样本，不访问已配置模型或员工资料。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

if __name__ in ("__main__", "__mp_main__") and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent import __version__, desktop
from agent.native import WindowsDriver

QUEUE = ("排队甲", "排队乙")


class Failed(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Failed(message)


def _driver():
    d = desktop.current()
    require(type(d) is WindowsDriver and not d._custom and d.available()[0],  # 不允许注册的替身通过验收
            "内置 Windows 驱动不可用。请检查 pywin32、uiautomation、comtypes、Pillow 和交互桌面。")
    return {"transport": "windows-uia"}


@contextmanager
def _runtime(folder, script):
    from agent.config import Config
    from agent.llm import MockLLM
    from agent.runtime import Runtime
    root, home = folder / "samples", folder / "local"
    root.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    cfg = Config(str(home))
    cfg.update({"approval_mode": "full", "kernel": "builtin", "desktop": {"enabled": True},
                "model": {"retries": 0, "caps": {"tools": True, "vision": False}},
                "endpoints": []})
    model = MockLLM(script)  # 固定调用顺序，不发网络请求。实际工具仍走审批、工作区、Windows 进程和交付校验。
    rt = Runtime(cfg, lambda: model)
    try:
        ws = rt.store.workspaces()[0] if rt.store.workspaces() else rt.store.add_workspace("本地验收", str(root))
        yield rt, ws, model
    finally:
        rt.shutdown()


def _step(app, action, path, **kwargs):
    return {"tool_calls": [("desktop_" + app, dict(action=action, path=path, **kwargs))]}


def _word_steps():
    return [_step("word", "create", "原文.docx", text="公司交接测试\n编号 00123"),
            _step("word", "replace", "交接.docx", source="原文.docx", find="00123", text="00654"),
            _step("word", "append", "交接.docx", text="只追加一次"),
            _step("word", "read", "交接.docx")]


def _excel_steps():
    return [_step("excel", "create", "原表.xlsx", sheet="核算", rows=[
                ["编号", "件数"], ["00123", 65], ["00789", 23], ["合计", "=SUM(B2:B3)"]]),
            _step("excel", "write", "交接.xlsx", source="原表.xlsx", sheet="核算", address="B3", rows=[[27]]),
            _step("excel", "read", "交接.xlsx", sheet="核算", address="A1:B4")]


def office_round(folder, app):
    from agent.native.office import APPS
    steps = _word_steps() if app == "word" else _excel_steps()
    with _runtime(folder, steps + [{"content": "验收步骤结束。"}]) as (rt, ws, model):
        sid = rt.store.add_session(ws["id"])["id"]
        rt.submit(sid, "请核对验收样本")
        require(rt.wait_idle(sid, 125 * len(steps)), "操作超时")
        results = [e["payload"] for e in rt.store.events(sid, types=("tool_result",))]
        require(len(results) == len(steps), "本机应用调用次数不符")
        for result in results:
            require(result["ok"], "本机工具未完成，请检查 Office 激活状态、弹窗和驱动安装。")
        replies = [json.loads(r["content"]) for r in results]
        for item in replies:
            require(item.get("backend") == APPS[app] and item.get("verified"), "缺少本机应用核验结果")
            require(item["action"] == "read" or item["reopened"], "缺少关闭重开回执")
        for sample in (replies[0], replies[-2]):
            path = Path(ws["path"]) / sample["path"]
            require(hashlib.sha256(path.read_bytes()).hexdigest() == sample["sha256"], "来源或成品字节与回执不符")
        if app == "word":
            from docx import Document
            want = ["公司交接测试", "编号 00654", "只追加一次"]
            require(replies[-1]["text"] == "\n".join(want), "Word 回读不符")
            require([p.text for p in Document(path).paragraphs] == want, "Word 独立校验不符")
            extra = {"paragraphs": len(want)}
        else:
            from openpyxl import load_workbook
            require(replies[0]["values"][-1] == ["合计", 88] and replies[-1]["values"][-1] == ["合计", 92],
                    "Excel 公式结果不符")
            for sample, expected in ((replies[0], 88), (replies[1], 92)):
                path = Path(ws["path"]) / sample["path"]
                for data_only, value in ((True, expected), (False, "=SUM(B2:B3)")):
                    book = load_workbook(path, data_only=data_only, read_only=True)
                    try:
                        tab = book["核算"]
                        require(tab["A2"].value == "00123", "Excel 编号丢失前导零")
                        require(tab["B4"].value == value, "Excel 成品中的公式或重算缓存不符")
                    finally:
                        book.close()
            extra = {"totals": [88, 92]}
        return dict(extra, operations=len(results), source_unchanged=True, reopened=True)


def format_round(folder):
    """单独核实 Excel 的错误类型、负数和显示格式，不依赖业务文件或模型服务。"""
    from openpyxl import Workbook
    name = "显示核验.xlsx"
    step = _step("excel", "read", name, sheet="核对", address="A1:E1")
    with _runtime(folder, [step, {"content": "已核对样本。"}]) as (rt, ws, _):
        path = Path(ws["path"]) / name
        book = Workbook()
        try:
            sheet = book.active
            sheet.title = "核对"
            sheet.append(["#DIV/0!", -2146826281, .25, 45292, "#N/A"])
            sheet["C1"].number_format = "0%"
            sheet["D1"].number_format = 'yyyy"-"mm"-"dd'
            for col in "ABCDE":
                sheet.column_dimensions[col].width = 26
            book.save(path)
        finally:
            book.close()
        digest = hashlib.sha256(path.read_bytes()).digest()
        sid = rt.store.add_session(ws["id"])["id"]
        rt.submit(sid, "核对单元格显示样本")
        require(rt.wait_idle(sid, 130), "Excel 显示核验超时")
        results = [e["payload"] for e in rt.store.events(sid, types=("tool_result",))]
        require(len(results) == 1 and results[0]["ok"], "Excel 未返回样本")
        reply = json.loads(results[0]["content"])
        require(reply.get("backend") == "Excel.Application" and reply.get("verified")
                and reply.get("action") == "read", "缺少本机 Excel 只读回执")
        require(reply.get("values") == [["#DIV/0!", -2146826281, .25, 45292, "#N/A"]]
                and reply.get("errors") == {"A1": "#DIV/0!", "E1": "#N/A"}, "未能区分错误值、负数和原始数值")
        shown = reply.get("display") or {}
        require("".join(shown.get("C1", "").split()) == "25%", "百分比显示不符")
        require(shown.get("D1") == "2024-01-01", "日期显示不符")
        require(hashlib.sha256(path.read_bytes()).digest() == digest, "只读样本被改动")
        return dict(errors_separated=True, numeric_preserved=True, percent_display=True,
                    date_display=True, source_unchanged=True)


def _interrupt(pipe, folder):
    """只在新建临时目录里强制中断自己的验收进程，Office 在此之前已经关闭。"""
    from agent.tools import fs
    tempfile.tempdir = str(folder)
    _driver()
    try:
        with _runtime(folder, [_step("word", "create", "交接.docx", text="初稿"), _word_steps()[2]]) as (rt, ws, model):
            event = threading.Event()
            publish = fs.publish
            def cut(ctx, *args, **kwargs):
                if rt.store.action(ctx.action_id)["args"]["action"] == "append":
                    event.set()
                    threading.Event().wait(350)
                return publish(ctx, *args, **kwargs)
            fs.publish = cut
            sid = rt.store.add_session(ws["id"])["id"]
            rt.submit(sid, "核对中断恢复样本")
            require(event.wait(260), "未到达强杀位置")
            for text in QUEUE:
                require(rt.submit(sid, text)["queued"], "未能排队")
            pipe.send((sid, [row["id"] for row in rt.mq.items(sid)]))
            threading.Event().wait(350)
    except Exception:
        pipe.send(None)


def restart_round(folder):
    from docx import Document
    fork = multiprocessing.get_context("spawn")
    parent, child = fork.Pipe(duplex=False)
    proc = fork.Process(target=_interrupt, args=(child, folder))
    proc.start()
    child.close()
    try:
        require(parent.poll(280), "等待测试进程超时")
        details = parent.recv()
        require(details, "未到达写入与登记之间的强杀位置")
        sid, ids = details
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(15)
        parent.close()
    require(not proc.is_alive(), "测试进程未退出")
    replies = ["验收结束", "收到甲", "收到乙"]
    with _runtime(folder, [{"content": s} for s in replies]) as (rt, ws, model):
        require(sid in rt.recover(), "未恢复原任务")
        require(sid in [s["id"] for s in rt.recoverable_sessions()] and not model.calls, "查找原任务时提前执行")
        require([row["id"] for row in rt.mq.items(sid)] == ids and len(ids) == 2, "排队消息丢失或换序")
        rt.control(sid, "resume")
        until = time.monotonic() + 45
        while rt.mq.count(sid) and time.monotonic() < until:
            time.sleep(.05)
        require(rt.wait_idle(sid, 15) and not rt.mq.count(sid), "队列未完成")
        actions = rt.store.actions(sid)
        require(len(actions) == 2 and all(a["state"] == "done" for a in actions)
                and json.loads(actions[-1]["result"]["content"]).get("recovered"), "未核对原写入的回执")
        require(len(rt.store.events(sid, types=("artifact",))) == 2, "成品登记不符")
        require([p.text for p in Document(Path(ws["path"]) / "交接.docx").paragraphs] == ["初稿", "只追加一次"],
                "追加次数不符")
        turns = [e["payload"] for e in rt.store.events(sid, types=("user_message", "assistant_message"))
                 if not e["payload"].get("tool_calls")]
        require([p.get("content") or p.get("text") for p in turns][1:] ==
                [replies[0], QUEUE[0], replies[1], QUEUE[1], replies[2]], "队列答复顺序不符")
        return {"reconciled": True, "append_count": 1, "queue_once_fifo": True}


def _hold_office(pipe, app):
    """在这个子进程里按正式路径启动一个隐藏的专用 Office 实例，然后停住，等验收把这个子进程强行结束。
    没认出、没绑上那个 Office 进程就正常收尾（让它自己退出），不把它留在后台。"""
    try:
        sys.coinit_flags = 2  # 和正式的 Office 工作进程一样：STA
        from agent.native import office
        kept = []

        def guard():
            kept.append(office._guard())
            return kept[-1]

        with office._instance(app, office._new_application, guard):
            bound = bool(kept and kept[0].job is not None)
            pipe.send(kept[0].pid if bound else 0)
            if bound:
                threading.Event().wait(120)
    except Exception:
        pipe.send(None)


def stop_round(app):
    """版本 37：操作到一半工作进程被结束（停止、超时）时，它启动的那个 Office 进程跟着结束，不留在后台。"""
    from agent.native import office
    system = office._System()
    fork = multiprocessing.get_context("spawn")
    parent, child = fork.Pipe(duplex=False)
    proc = fork.Process(target=_hold_office, args=(child, app))
    proc.start()
    child.close()
    try:
        require(parent.poll(90), "等待 Office 启动超时")
        pid = parent.recv()
        require(pid is not None, "没能启动独立的 Office 实例")
        require(pid, "没有认出这次启动的 Office 进程。停止或超时后它会留在后台，需要人工检查")
        require(pid in system.pids(), "Office 进程在停止之前就没了")
        proc.kill()  # 和员工点停止、操作超时一样：只结束自己的工作进程
        proc.join(15)
        require(not proc.is_alive(), "测试进程未退出")
        until = time.monotonic() + 20
        while pid in system.pids() and time.monotonic() < until:
            time.sleep(.1)
        require(pid not in system.pids(), "工作进程结束后，隐藏的 Office 进程还留在后台")
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(15)
        parent.close()
    return {"bound": True, "ended_with_worker": True}


def run(rounds, *, progress=None):
    if type(rounds) is not int or not 1 <= rounds <= 10:
        raise ValueError("请指定 1 到 10 轮验收。")
    report = {"version": __version__, "platform": sys.platform, "requested": rounds,
              "checks": [], "passed": False, "status": "not_run"}
    if sys.platform != "win32":
        return report
    report["status"] = "running"

    def check(label, fn):
        started = time.monotonic()
        item = {"name": label, "passed": False}
        report["checks"].append(item)
        if progress:
            progress(report)  # 窗口或 Office 无响应时，保留已完成项和当前卡住的步骤。
        try:
            item.update(fn())
            item["passed"] = True
        except Failed as exc:
            item["reason"] = str(exc)
        except Exception as exc:
            item["reason"] = type(exc).__name__  # 不写入正文、路径、账户或窗口标题
        item["seconds"] = round(time.monotonic() - started, 3)
        print(label, "通过" if item["passed"] else "失败", item.get("reason", ""), flush=True)
        return item["passed"]
    if not check("driver", _driver):
        report["status"] = "failed"
        return report

    def window():
        from agent.native.fixture_window import exercise
        return exercise()

    def sample(fn):
        # 将建目录与清理也归入对应检查项，文件仍被占用时要记录失败。
        with tempfile.TemporaryDirectory(prefix="company-office-test-") as tmp:
            return fn(Path(tmp))

    check("window", window)
    for i in range(1, rounds + 1):
        for app, fn in (("word", lambda p: office_round(p, "word")), ("excel", lambda p: office_round(p, "excel")),
                        ("format", format_round), ("restart", restart_round)):
            check("%s-%d" % (app, i), lambda fn=fn: sample(fn))
    for app in ("word", "excel"):
        check("stop-" + app, lambda app=app: stop_round(app))
    passed = len(report["checks"]) == 4 + 4 * rounds and all(item["passed"] for item in report["checks"])
    report.update(passed=passed, status="passed" if passed else "failed")
    return report


def write_report(target, rounds):
    """只新建本次验收报告。每次开始前刷新，未跑完的报告始终不能标为通过。"""
    with target.open("x", encoding="utf-8") as dest:
        def update(report):
            data = json.dumps(report, ensure_ascii=False, indent=2)
            dest.seek(0)
            dest.write(data + "\n")
            dest.truncate()
            dest.flush()

        report = run(rounds, progress=update)
        update(report)
        return report


def main():
    parser = argparse.ArgumentParser(description="使用合成样本验收 Windows UIA 和本机 Word / Excel")
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--out", type=Path, help="新建本地 JSON 报告，已有文件不会被覆盖")
    args = parser.parse_args()
    os.environ.update(COMPANYAGENT_SITE="", LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false",
                      ANONYMIZED_TELEMETRY="FALSE")
    sys.coinit_flags = 0
    target = args.out or Path.home() / ("CompanyAgent-Windows-%d.json" % time.time_ns())
    try:
        report = write_report(target, args.rounds)
    except FileExistsError:
        parser.error("报告文件已存在，请指定新的文件名。")
    except OSError:
        parser.error("无法写入验收报告，请检查目录及写入权限。")
    print(report["status"], target)
    return 0 if report["passed"] else 2 if report["status"] == "not_run" else 1


if __name__ == "__main__":
    raise SystemExit(main())
