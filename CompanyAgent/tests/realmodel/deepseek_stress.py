"""DeepSeek V4.1 Flash 1017 离线协议压测。仅向脚本自建的 127.0.0.1 端口发送合成样本。

运行 .venv/bin/python tests/realmodel/deepseek_stress.py --out /tmp/1017-run --rounds 2
近窗和超限都按真实到达回环服务的请求估算，不能用于评估模型准确率、推理速度或真实 token 数。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import socket
import sys
import tempfile
import threading
import time
from collections import Counter, deque
from contextlib import contextmanager
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from agent import context
from fake_openai import FakeOpenAI

MODEL = "DeepSeek-V4.1-Flash-1017"
WINDOW = 1_048_576
OUTPUT_CAP = 384 * 1024
DRIFT = 3
LONG = "跨批长文.txt"
IMAGES = ["原始票据甲.png", "原始票据乙.png"]
QUEUE = ["排队消息甲", "排队消息乙"]
READ_PROMPT = "逐段核对这份附件的全文，读到末尾再回答最后一行的标签。保留原件。"
FALSE_CLAIM = "全部读完。提前提交。"
CUT_REPLY = "全部读完。半截回复不能提交。"
EDGE = "边界核对"
LAST = "核对结束标志"
PARALLEL_PROMPT = "逐份阅读这批交接材料全文。每份文件一行，带完整文件名，按出现顺序抄录交接码原值。保留原件。"
# 小段考验 128 次以上的进度，后段把实际请求推过压缩线，避免 144 次都重复传大块。
SIZES = (800,) * 126 + (78_000,) * 18


class Failure(RuntimeError):
    pass


def check(ok, reason):
    if not ok:
        raise Failure(reason)


def _images(messages):
    for m in messages:
        if isinstance(m.get("content"), list):
            for item in m["content"]:
                if item.get("type") == "image_url":
                    url = item["image_url"]["url"]
                    check(url.startswith("data:image/") and ";base64," in url, "图像没有内嵌在请求中")
                    yield hashlib.sha256(base64.b64decode(url.split(",", 1)[1], validate=True)).hexdigest()


def measure(body, drift=0):
    """只记录量和图像指纹。忽略 FakeOpenAI 写死的 usage，输出额度按真实请求读取。"""
    messages = body["messages"]
    check(not context.validate_messages(messages), "上行工具结果顺序或调用 ID 有误")
    reserve = body.get("max_completion_tokens") or body.get("max_tokens")
    check(type(reserve) is int and 0 < reserve <= OUTPUT_CAP, "请求的输出额度不在模拟服务范围内")
    tools = body.get("tools") or []
    size = context.estimate(messages) + context.estimate_tools(tools)
    return {"estimated_input": size, "reserved_output": reserve, "peer_total": (size * (100 + drift) + 99) // 100 + reserve,
            "messages": len(messages), "tool_schemas": len(tools), "image_hashes": list(_images(messages)),
            "tool_results": sum(m.get("role") == "tool" for m in messages)}


def boundary_stats(rows):
    """必须真实接近窗口、遭到拒绝，并在新的预算内成功；仅设置大窗口不能过关。"""
    rejected = [i for i, row in enumerate(rows) if row["status"] == 400]
    check(rejected, "没有触发超窗")
    near = max((row["estimated_input"] for row in rows[:rejected[0]] if row["status"] == 200), default=0)
    check(near >= WINDOW * .94, "超窗前的成功请求未逼近窗口")
    check(all(row["peer_total"] <= WINDOW for row in rows if row["status"] == 200), "违规接受了超窗请求")
    check(all(rows[i]["peer_total"] > WINDOW for i in rejected), "模拟拒绝没有实际超过窗口")
    retry = rejected[-1] + 1
    check(retry < len(rows) and rows[retry]["status"] == 200 and
          rows[retry]["estimated_input"] < rows[rejected[0]]["estimated_input"], "未缩短请求并成功重试")
    return {"near_input": near, "refusals": len(rejected), "overflow_peer_total": rows[rejected[0]]["peer_total"],
            "retry_peer_total": rows[retry]["peer_total"]}


def audit_chunks(rows, name, source):
    """按原件逐字符复核，独立于应用的进度判断。"""
    actions, cursor = set(), 0
    for row in rows:
        aid = row.get("action_id")
        check(row.get("ok") and aid and aid not in actions, "失败或重复的读件动作")
        actions.add(aid)
        data = json.loads(row["content"])
        text = data.get("text")
        check(data.get("path") == name and data.get("offset") == cursor and text and
              source[cursor:cursor + len(text)] == text, "读件有缺段、错位或与原文不符")
        cursor += len(text)
    check(cursor == len(source), "原文没有完整返回")
    return {"chars": cursor, "read_actions": len(actions), "exact_contiguous_copy": True}


def sample(n, width):
    head = f"第{n:04d}段"
    row = "本批检验数据仅供本机回环压测。财务核对单据后签收归档，交接清单留存原件。"
    return (head + row * (width // len(row) + 1))[:width]


def reply(text="", calls=()):
    msg = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            for cid, name, args in calls]
    return 200, msg


class Peer:
    """HTTP 请求已经完整到达本机后才执行脚本。拒绝写入正文和 Base64 到测试报告。"""

    direct_report = False

    def __init__(self, drift=0):
        self.drift = drift
        self.rows = []
        self.summaries = []
        self.probes = []
        self.error = ""

    def __call__(self, body):
        try:
            check(body.get("model") == MODEL, "请求的模型不符")
            row = measure(body, self.drift)
            if not body.get("stream"):
                check("<messages>" in body["messages"][-1]["content"], "出现非摘要的后台请求")
                self.summaries.append(len(self.rows))
                check(row["peer_total"] <= WINDOW, "摘要请求本身也超限")
                return reply("已按顺序查看前面的材料。按最新要求继续核对，不修改原件。")
            check(self.direct_report or row["tool_schemas"] > 0, "请求未携带工具定义")
            self.rows.append(row)
            if row["peer_total"] > WINDOW:
                row["status"] = 400
                return 400, ("This model's maximum context length is %d tokens. However, you requested %d tokens."
                             % (WINDOW, row["peer_total"]))
            code, response = self.answer(body["messages"], row)
            row["status"] = code
            return code, response
        except Exception as exc:
            self.error = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            return 400, "local protocol check failed"

    def verify(self):
        check(not self.error, self.error)


@contextmanager
def loopback(folder):
    """硬性限制测试进程的 TCP 连接只能访问这一临时端口。禁用后台能力探测，显式执行本机探测。"""
    from agent import capability, ocr
    svc = FakeOpenAI("本机协议模拟", model=MODEL, max_len=WINDOW, tools=True, vision=True)
    svc.requests = deque(maxlen=0)  # FakeOpenAI 默认缓存每个请求，长任务只需汇总量。
    connect = socket.socket.connect

    def local(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check(address[:2] == ("127.0.0.1", svc.port), "已阻止非本次回环服务的连接")
        return connect(sock, address)

    env = {"COMPANYAGENT_HOME": str(folder / "home"), "COMPANYAGENT_SITE": "",
           "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false", "ANONYMIZED_TELEMETRY": "FALSE",
           "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1", "LANGCHAIN_OPENAI_TCP_KEEPALIVE": "0"}
    try:
        with patch.dict(os.environ, env), patch.object(socket.socket, "connect", local), \
                patch.object(capability.Capabilities, "start"), patch.object(ocr, "CACHE_DIR", None):
            yield svc
    finally:
        svc.close()


@contextmanager
def runtime(folder, svc, peer, parallel=None):
    from agent import tools
    from agent.runtime import Runtime
    from realmodel.batch_reading import isolated_config
    ep = svc.endpoint()
    cfg = isolated_config(folder / "home", ep, {
        "context_auto": True, "context_use_max": 0, "retries": 1, "timeout": 45, "local_ocr": False}, "langgraph")
    cfg.data["budgets"].update(max_steps=0, max_minutes=0)
    if parallel:
        cfg.data["subagents"]["max_parallel"] = parallel
        allowed = {"read_file", "spawn_agent"}
    else:
        cfg.data["subagents"]["auto_split"] = False
        allowed = {"read_file", "list_dir"}
    rt = Runtime(cfg)
    try:
        check(rt.kernel_name == "langgraph", "需要项目的 LangGraph 内核")
        rt.caps.probe_all()
        cap = rt.caps.models()[0]
        plan = rt.caps.context_plan(ep)
        check(cap.get("alive") and cap.get("tools") and cap.get("vision") and cap["context"] == WINDOW and
              plan["source"] == "detected" and plan["detected"] == WINDOW, "回环服务未通过 1017 能力探测")
        peer.probes.append({"source": plan["source"], "window": plan["window"],
                            "tools": cap["tools"], "vision": cap["vision"]})
        for name in tools.REGISTRY.keys() - allowed:
            rt.store.set_tool_setting(name, "deny")
        with patch.object(svc, "answer", peer):
            yield rt
    finally:
        rt.shutdown()


def fingerprint(path):
    return path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()


def finished(rt, sid, peer, expected="done", timeout=300):
    idle = rt.wait_idle(sid, timeout)
    peer.verify()
    state = rt.store.session(sid)["status"]
    check(idle and state == expected, f"等待 {expected} 未通过，实际状态 {state}")


class LongRead(Peer):
    def __init__(self, source):
        super().__init__()
        self.source = source
        self.tail = ""
        self.source_tokens = 0.0
        self.seen = set()
        self.cursor = 0
        self.transient = self.persistent = 0
        self.pause, self.ready = threading.Event(), threading.Event()
        self.recovered = False
        self.stream_recovered = False
        self.cuts = self.lengths = 0
        self.early = False

    def answer(self, messages, row):
        last = messages[-1]
        if last["role"] == "user" and last["content"] in QUEUE:
            return reply("收到" + last["content"][-1])
        if last["role"] == "tool" and last["tool_call_id"] not in self.seen:
            data = json.loads(last["content"])
            width = SIZES[len(self.seen)]
            check(data["path"] == LONG and data["offset"] == self.cursor and
                  data["text"] == self.source[self.cursor:self.cursor + width], "上行的长文分段与原件不一致")
            self.tail = data["text"].splitlines()[-1]
            self.source_tokens += context.estimate_text(data["text"])
            self.cursor += width
            self.seen.add(last["tool_call_id"])
        count = len(self.seen)
        row["read_count"] = count
        if count == 16 and not self.transient:
            self.transient += 1
            return 503, "transient failure"
        if count == 72 and not self.recovered:
            self.pause.set()
            check(self.ready.wait(35), "等待消息入队超时")
            self.persistent += 1
            return 503, "persistent failure"
        if count == 129 and not self.stream_recovered:
            # HTTP 状态正常，有正文，但没有终止帧。此时两条消息已经跨过一次重启。
            self.cuts += 1
            return 200, {"role": "assistant", "content": CUT_REPLY, "_finish": None, "_done": False}
        if count == 136 and not self.lengths:
            self.lengths += 1
            return 200, {"role": "assistant", "content": CUT_REPLY, "_finish": "length"}
        if count == len(SIZES) - 1:
            check(not self.early, "模型提前声称读完，系统未按唯一已知位置补读")
            self.early = True
            return reply(FALSE_CLAIM)
        if count == len(SIZES):
            return reply("已全部读完，" + self.tail)
        return reply(calls=[(f"part-{count}", "read_file",
                             {"path": LONG, "offset": self.cursor, "max_chars": SIZES[count]})])


def queued(rt, sid):
    return [item["text"] for item in rt.mq.items(sid)]


def read_ids(rt, sid):
    ids = rt.store.q("SELECT id FROM actions WHERE session_id=? AND tool='read_file' AND state='done' "
                     "ORDER BY rowid", (sid,))
    return [r["id"] for r in ids]


def long_run(folder, root, svc, n):
    label = f"标签第{n}轮"
    source = "".join(sample(i + n * 200, size) for i, size in enumerate(SIZES))
    source = source[:-len(label)-1] + "\n" + label
    path = root / LONG
    path.write_text(source, encoding="utf-8", newline="")
    original = fingerprint(path)
    peer = LongRead(source)
    with runtime(folder, svc, peer) as rt:
        wid = rt.store.add_workspace("回环样本", str(root))["id"]
        sid = rt.store.add_session(wid)["id"]
        rt.submit(sid, READ_PROMPT, files=[LONG])
        deadline = time.monotonic() + 300
        while not peer.pause.wait(.2):
            peer.verify()
            check(not rt.wait_idle(sid, 0) and time.monotonic() < deadline, "未抵达故障注入点")
        try:
            for msg in QUEUE:
                check(rt.submit(sid, msg)["queued"], "任务尚未暂停时消息未排队")
        finally:
            peer.ready.set()
        finished(rt, sid, peer, "paused")
        saved = read_ids(rt, sid)
        check(len(saved) == 72 and queued(rt, sid) == QUEUE and peer.transient == 1 and peer.persistent >= 2,
              "暂时故障未重试，或持续故障后动作、队列错误")
        check([r["status"] for r in peer.rows if r.get("read_count") == 16] == [503, 200],
              "短时 503 后没有在同一进度自动重试成功")
        check(str(rt.store.session(sid)["meta"].get("reason")).startswith("模型不可用"), "暂停原因非模型不可用")
        check(fingerprint(path) == original, "故障时原件已被改动")
        check(not any(not ev["payload"].get("tool_calls") for ev in rt.store.events(sid, types=("assistant_message",))),
              "读件未完成已给出结论")
        faults = [e["seq"] for e in rt.store.events(sid, types=("error",))]
        check(len(faults) == 1, "持续 503 应只对应一个暂停错误")
        before = len(peer.rows)
    with runtime(folder, svc, peer) as rt:
        rt.recover()
        finished(rt, sid, peer, "paused")
        automatic = len(peer.rows) - before
        check(read_ids(rt, sid) == saved and queued(rt, sid) == QUEUE and not automatic,
              "重开运行时错误地执行了任务或丢失队列")
        peer.recovered = True
        rt.control(sid, "resume")
        finished(rt, sid, peer, "paused")
        second = read_ids(rt, sid)
        check(peer.cuts >= 2 and len(second) == 129 and second[:len(saved)] == saved
              and queued(rt, sid) == QUEUE and fingerprint(path) == original, "断流时错序、漏读、提前出队或改动原件")
        check(not any(not ev["payload"].get("tool_calls") for ev in rt.store.events(sid, types=("assistant_message",))),
              "未正常终止的流被提交为答复")
        errors = [e["seq"] for e in rt.store.events(sid, types=("error",))]
        check(len(errors) == 2 and errors[:1] == faults, "断流后没有正确保留两次故障记录")
        before = len(peer.rows)
    with runtime(folder, svc, peer) as rt:
        rt.recover()
        finished(rt, sid, peer, "paused")
        automatic += len(peer.rows) - before
        check(read_ids(rt, sid) == second and queued(rt, sid) == QUEUE and not automatic,
              "第二次重开时自动执行、读取位置或消息错误")
        peer.stream_recovered = True
        rt.control(sid, "resume")
        # _end 会先通知空闲，待原线程退出才会自动派发队首。两条排队消息都完成后再取快照。
        with rt.cv:
            drained = rt.cv.wait_for(lambda: rt.wait_idle(sid, 0) and
                                     (not rt.mq.count(sid) or rt.store.session(sid)["status"] != "done"), 300)
        check(drained, "排队消息未及时处理")
        finished(rt, sid, peer)
        events = rt.store.events(sid)
        reads = [e["payload"] for e in events if e["type"] == "tool_result"]
        users = [e["payload"]["text"] for e in events if e["type"] == "user_message"]
        replies = [e["payload"] for e in events if e["type"] == "assistant_message"]
        finals = [p["content"] for p in replies if not p.get("tool_calls")]
        summaries = [e["payload"] for e in events if e["type"] == "summary"]
        check(users == [READ_PROMPT, *QUEUE] and not queued(rt, sid) and
              finals == ["已全部读完，" + label, "收到甲", "收到乙"], "最终答复、排队顺序或原文标签有误")
        check(peer.early and sum(bool(p.get("file_continuation")) for p in replies) == 1 and
              all(FALSE_CLAIM not in p["content"] for p in replies), "提前完成的说法未被挡住")
        check([e["seq"] for e in events if e["type"] == "error"] == errors, "恢复后出现新的错误")
        checks = [e for e in events if e["type"] == "model_retry" and e["payload"].get("reason") == "output_limit"]
        check(peer.lengths == len(checks) == 1 and all(CUT_REPLY not in p["content"] for p in replies)
              and read_ids(rt, sid)[:len(second)] == second, "输出截断未拦截、重试次数错误或读取动作被替代")
        check(not any(e["type"] in ("question", "approval_requested") or
                      e["payload"].get("file_coverage") for e in events), "长文出现异常提问、错误或覆盖误报")
        check(read_ids(rt, sid)[:len(saved)] == saved and len(reads) == len(peer.seen) == len(SIZES)
              and read_ids(rt, sid) == [p.get("action_id") for p in reads], "恢复后重复或漏掉读件")
        check(peer.cursor == len(source) and fingerprint(path) == original, "未完整发送或原文件发生变化")
        check(peer.summaries and summaries and any(LONG in s["text"] and "offset=" in s["text"] for s in summaries),
              "自动压缩未保留当前长文的进度")
        peak = max(r["estimated_input"] for r in peer.rows if r["status"] == 200)
        check(peer.source_tokens > WINDOW and peak >= WINDOW * .90, "长文实际请求未达到压力阈值")
        i = peer.summaries[0]
        check(0 < i < len(peer.rows), "未观察到压缩前后请求")
        old, new = peer.rows[i-1:i+1]
        check(old["status"] == new["status"] == 200 and new["read_count"] == old["read_count"] + 1 and
              new["estimated_input"] < .75 * old["estimated_input"], "摘要未有效缩短请求或丢失了读件进度")
        return {**audit_chunks(reads, LONG, source), "observed_wire_chunks": len(peer.seen),
                "probes": peer.probes, "estimated_source_tokens": math.ceil(peer.source_tokens),
                "compression": {"after_read": old["read_count"], "from_input": old["estimated_input"],
                                "to_input": new["estimated_input"]},
                "requests": len(peer.rows), "peak_estimated_input": peak, "summaries": len(summaries),
                "transient_503": peer.transient, "persistent_503": peer.persistent,
                "paused_after": len(saved), "same_actions_after_restart": True,
                "stream_cut_after": len(second), "closed_without_finish": peer.cuts, "runtime_restarts": 2,
                "truncated_after": 136, "shorter_retries": len(checks),
                "automatic_calls_before_resume": automatic, "manual_resume": True,
                "queue_fifo_replies": finals[1:], "queue_remaining": 0, "early_claim_blocked": True,
                "file_continuation": 1, "original_unchanged": True, "status": rt.store.session(sid)["status"]}


class Boundary(Peer):
    def __init__(self, expected):
        super().__init__(DRIFT)
        self.expected = expected
        self.pictures = self.last = False

    def answer(self, messages, row):
        text = messages[-1].get("content")
        if isinstance(text, str) and text.startswith(EDGE):
            return reply(calls=[("listing", "list_dir", {"path": "."}),
                                ("image-a", "read_file", {"path": IMAGES[0]}),
                                ("image-b", "read_file", {"path": IMAGES[1]})])
        if isinstance(text, str) and text.startswith(LAST):
            check(row["image_hashes"] == self.expected and row["tool_results"] == 3,
                  "紧急缩窗后丢失最近图片或工具结果")
            self.last = True
            return reply("最新要求仍在。")
        if row["tool_results"]:
            check(row["tool_results"] == 3 and row["image_hashes"] == self.expected, "三项工具或两张图未按序送达")
            labels = [part["text"] for m in messages if isinstance(m.get("content"), list)
                      for part in m["content"] if part["type"] == "text"]
            check(all(any(name in label for label in labels) for name in IMAGES), "上行图片没有来源标记")
            self.pictures = True
            return reply("两份样图已收到。")
        return reply("本段已记录。")


def boundary_run(folder, root, svc, n):
    from agent import doctext
    from realmodel.batch_reading import _image
    expected = []
    for i, name in enumerate(IMAGES):
        path = root / name
        path.write_bytes(_image(i + 1, str(610000 + n * 2 + i)).getvalue())
        url = doctext.view_url(str(path))
        expected.append(hashlib.sha256(base64.b64decode(url.split(",", 1)[1])).hexdigest())
    originals = [fingerprint(root / name) for name in IMAGES]
    peer = Boundary(expected)
    with runtime(folder, svc, peer) as rt:
        wid = rt.store.add_workspace("回环样图", str(root))["id"]
        sid = rt.store.add_session(wid)["id"]

        def send(text, files=None):
            check(not rt.submit(sid, text, files=files)["queued"], "独立对话被意外排队")
            finished(rt, sid, peer)

        # 实际逐轮提交长文本，按上一次 HTTP 计数补足，避免依赖不同版本的工具定义长度。
        for i in range(5):
            send(sample(n * 10 + i, 220000))

        def padding(target):
            prev = peer.rows[-1]
            wanted = (target * WINDOW - prev["reserved_output"]) / (1 + DRIFT / 100)
            width = int((wanted - prev["estimated_input"]) / .75)
            check(0 < width < 300000, "前序消息已丢失或估算异常")
            return sample(n, width)

        send(EDGE + "，请查看两张票据并保留原件。" + padding(.983), IMAGES)
        check(peer.pictures, "近窗时未收到原图")
        send(LAST + "，仅回答本轮要求是否保留。" + padding(1.010))
        stats = boundary_stats(peer.rows)
        plan = rt.caps.context_plan(svc.endpoint())
        check(peer.last and plan["window"] < WINDOW and plan["margin"] > 0, "未按超窗反馈收缩预算并保留最新要求")
        results = rt.store.events(sid, types=("tool_result",))
        names = [ev["payload"]["tool"] for ev in results]
        check(Counter(names) == Counter({"list_dir": 1, "read_file": 2}) and
              all(ev["payload"]["ok"] for ev in results), "多工具请求被遗漏或重复执行")
        check(not rt.store.events(sid, types=("approval_requested", "question", "error")), "出现非预期错误或人工等待")
        check(originals == [fingerprint(root / name) for name in IMAGES], "样图原件发生变化")
        check(len(rt.store.events(sid, types=("user_message",))) == 7, "用户对话轮次不一致")
        return {**stats, "probes": peer.probes, "turns": 7, "drift_percent": peer.drift, "learned_window": plan["window"],
                "margin": plan["margin"], "image_hashes_verified": len(expected), "tools": names,
                "originals_unchanged": True, "last_request_preserved": peer.last, "wire": peer.rows}


def parallel_reply(outputs):
    """脚本看不到文件或答案。子任务只读工具返回的正文，父任务只合并交回的逐行报告。"""
    check(outputs, "无工具记录就请求汇总，未自动派工或读取")
    if "reports" in outputs[0]:
        reports = outputs[0]["reports"]
        check(len(outputs) == 1 and reports, "主任务未通过一次分组汇总取得报告")
        lines = {}
        for r in reports:
            group = r["files"]
            rows = r["report"].splitlines()
            check(r["status"] == "done" and group and len(rows) == len(group), "未完成或缺行的子报告")
            for path, line in zip(group, rows):
                check(path not in lines and line.startswith(path + " "), "子报告重复或错配")
                lines[path] = line
        # 样本文件名使用两位序号，按文件名排列即为附件顺序。
        return reply("\n".join(lines[name] for name in sorted(lines)))

    texts, pending = {}, {}
    for item in outputs:
        name, start, part = item["path"], item["offset"], item["text"]
        pos = pending.get(name) if name in texts else 0
        check(part and type(start) is int and start == pos, "上行分段有缺口或重复")
        texts.setdefault(name, []).append(part)
        if item.get("truncated"):
            check(item.get("next_offset") == start + len(part), "上行下一段位置有误")
            pending[name] = item["next_offset"]
        else:
            check(item.get("next_offset") is None, "上行结束标志与续读位置冲突")
            pending.pop(name, None)
    if pending:
        return reply(calls=[(f"next-{len(outputs)}-{i}", "read_file", {"path": name, "offset": pos})
                            for i, (name, pos) in enumerate(pending.items())])
    lines = []
    for path, parts in texts.items():
        fields = re.findall(r"交接码=(\d{6})(?!\d)", "".join(parts))
        check(fields, "工具正文中无交接码")
        lines.append(" ".join([path, *fields]))
    return reply("\n".join(lines))


class Parallel(Peer):
    direct_report = True  # 系统核验完读件后可撤回工具定义，让子任务和主任务直接交卷。

    def __init__(self, limit):
        super().__init__()
        self.first = threading.Barrier(limit, timeout=15)
        self.started = set()
        self.lock = threading.Lock()

    def answer(self, messages, row):
        outputs = [json.JSONDecoder().raw_decode(m["content"])[0] for m in messages if m["role"] == "tool"]
        status, msg = parallel_reply(outputs)
        row["parent"] = "reports" in outputs[0]
        if msg.get("tool_calls"):
            check(row["tool_schemas"] > 0, "续读时工具定义缺失")
            # 首批不同组的 HTTP 请求均抵达后再响应。若实际串行，会超时而非误报成功。
            group = frozenset(r["path"] for r in outputs)
            with self.lock:
                wait = group not in self.started and len(self.started) < self.first.parties
                self.started.add(group)
            if wait:
                self.first.wait()
        return status, msg


def group_intervals(stats, limit):
    """按子会话首个 HTTP 请求到末次响应关闭的相对时间复核分批，单次请求之间仍占一组。"""
    timeline = []
    for child in stats["children"]:
        spans = [r for r in stats["request_intervals"] if r["sid"] == child["sid"]]
        check(len(spans) > 1, "子任务未多轮请求模型")
        timeline.append({"start_ns": min(s["start_ns"] for s in spans),
                         "end_ns": max(s["end_ns"] for s in spans), "requests": len(spans)})
    check(len(timeline) > limit and stats["child_request_peak"] == limit, "未实际分批并行或超出上限")
    for group in timeline:
        active = sum(other["start_ns"] <= group["start_ns"] < other["end_ns"] for other in timeline)
        check(active <= limit, "子任务跨批次重叠超过并发上限")
    return timeline


def parallel_run(folder, root, svc, n):
    from realmodel.batch_reading import Wire, ledger, _audit
    # 每轮交接码独立且可重放。每份 6 个码，首尾各一个，中间分散 4 个。
    codes = iter(random.Random(1017 + n).sample(range(100000, 1000000), 120))
    expected, originals = {}, {}
    for i in range(20):
        name = f"交接材料{i+1:02d}.txt"
        expected[name] = [str(next(codes)) for _ in range(6)]
        filler = sample(i + 1, 21000 + 1900 * (i % 4))
        text = filler.join(f"交接码={code}。" for code in expected[name])
        path = root / name
        path.write_text(text, encoding="utf-8", newline="")
        originals[name] = fingerprint(path)

    limit = 3 if n % 2 else 2
    peer, wire = Parallel(limit), Wire()
    with runtime(folder, svc, peer, parallel=limit) as rt:
        wid = rt.store.add_workspace("分组长文", str(root))["id"]
        sid = rt.store.add_session(wid)["id"]
        with wire.capture("langgraph", svc.endpoint()):
            rt.submit(sid, PARALLEL_PROMPT, files=list(expected))
            finished(rt, sid, peer)
        evidence = ledger(rt.store, sid, wire)
        events = evidence["events"]
        result = _audit(events, expected, wire, evidence=evidence)
        stats, score = result["parallel"], result["score"]
        children = stats["children"]
        check(stats["automatic_partition"], "没有完整自动分派本轮附件")
        timeline = group_intervals(stats, limit)
        check(stats["all_results_delivered"] and not stats["missing_child_reads"] and not stats["out_of_scope"]
              and all(c["status"] == "done" and not c["incorrect_files"] for c in children), "子报告缺失或越界")
        check([a["tool"] for a in rt.store.actions(sid)] == ["spawn_agent"] and wire.request_counts[sid] == 1
              and sum(r["parent"] for r in peer.rows) == 1 and len(wire.requests) == len(peer.rows)
              and all(r["status"] == 200 for r in peer.rows), "父任务重复派工、自行读取或请求失败")
        check(not result["coverage_gaps"] and not result["coverage_warnings"] and not result["incomplete_claims"]
              and not any(e["type"] in ("question", "approval_requested", "error")
                          for e in [*events, *evidence["child_events"]]), "并行任务有缺件、误报或人工等待")
        check(all(r["ok"] and r["delivered"] for r in result["reads"]), "有读件失败或没有发到模型")
        check(score["complete_files"] == len(expected) and not score["duplicate_files"] and
              result["answer"].splitlines() == [" ".join([name, *codes]) for name, codes in expected.items()],
              "父汇总没有逐项保留全部文件名、原值和顺序")
        # 与计分代码独立地核对每个 action 的原文、起点和文件归属，逐个确认原件未被改动。
        receipts = {name: [] for name in expected}
        for event in evidence["child_events"]:
            if event["type"] == "tool_result":
                row = event["payload"]
                check(row["tool"] == "read_file", "子任务执行了读件以外的操作")
                receipts[json.loads(row["content"])["path"]].append(row)
        chars, tokens = 0, 0.0
        for name, rows in receipts.items():
            check(len(rows) >= 2 and fingerprint(root / name) == originals[name], "原件变化或未分段读取")
            source = (root / name).read_text(encoding="utf-8")
            chars += audit_chunks(rows, name, source)["chars"]
            tokens += context.estimate_text(source)
        check(tokens > WINDOW, "分组实际返回的合计原文未超过一个窗口")
        return {"files": len(expected), "chars": chars, "estimated_source_tokens": math.ceil(tokens),
                "probes": peer.probes, "automatic_partition": True, "groups": len(children),
                "group_sizes": [len(c["files"]) for c in children], "parallel_limit": limit,
                "group_intervals": timeline, "parent_requests": wire.request_counts[sid],
                "child_request_peak": stats["child_request_peak"], "child_requests": len(wire.child_spans),
                "peak_child_input": max(r["estimated_input"] for r in peer.rows if not r["parent"]),
                "parent_input": next(r["estimated_input"] for r in peer.rows if r["parent"]),
                "read_actions": len(result["reads"]), "chunks_per_file": [len(v) for v in receipts.values()],
                "all_chunks_delivered": True, "exact_contiguous_copy": True, "all_reports_delivered": True,
                "correct_fields": score["correct_fields"], "total_fields": score["total_fields"],
                "parent_order_verified": True, "originals_unchanged": True}


def run(path, rounds):
    report = {"kind": "loopback", "kernel": "langgraph", "profile": MODEL,
              "max_position_embeddings": WINDOW, "api_output_cap": OUTPUT_CAP,
              "meter": "项目估算。中日韩字符 0.75，其余每 3.3 字符 1，图片每张 800，另计消息、工具定义和参数。",
              "limits": "仅脚本化 HTTP 回环。无模型权重或真实分词器。图文边界的模拟服务把估算输入上调 3%，再加请求的输出预留。"
                        "分组场景的原文长度为跨会话合计，首批请求到齐后才响应。未测试真实模型推理、输出上限、服务吞吐或识别质量。",
              "rounds_requested": rounds, "rounds": [], "passed": False}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as fp:
        try:
            for n in range(1, rounds + 1):
                item = {"round": n}
                report["rounds"].append(item)
                for key, scenario in (("long_read", long_run), ("boundary", boundary_run), ("parallel", parallel_run)):
                    started = time.monotonic()
                    with tempfile.TemporaryDirectory(prefix="ca_1017_") as tmp:
                        folder = Path(tmp)
                        root = folder / "work"
                        root.mkdir()
                        with loopback(folder) as svc:
                            result = scenario(folder, root, svc, n)
                    item[key] = {**result, "seconds": round(time.monotonic() - started, 2)}
                    print(f"第 {n} 轮 {key} 通过，用时 {item[key]['seconds']} 秒", flush=True)
            report["passed"] = True
        except Failure as exc:
            report["failure"] = str(exc)
            print("未通过", exc, file=sys.stderr)
        finally:
            json.dump(report, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
    return 0 if report["passed"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="新 JSON 文件或输出目录")
    parser.add_argument("--rounds", type=int, default=2, help="完整模拟次数，默认 2")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds 必须为正整数")
    path = args.out if args.out.suffix.lower() == ".json" else args.out / "report.json"
    if path.exists():
        parser.error("结果文件已存在，请换一个输出路径。")
    return run(path, args.rounds)


if __name__ == "__main__":
    raise SystemExit(main())
