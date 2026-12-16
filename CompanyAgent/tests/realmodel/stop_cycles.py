"""同一个工作区多次调用暂停与继续。只连本机模拟 HTTP，检查连接关闭、会话隔离、旧轮次和消息队列。"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
for folder in (ROOT, ROOT / "tests"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from fake_openai import FakeOpenAI
from helpers import wait_until
from test_capability import RealEnv
from test_stop import Stalled
from agent.runtime import Busy


def require(state, detail):
    if not state:
        raise RuntimeError(detail)


class Clicks:
    """保留同一页面，交替测试普通方块和草稿旁的方块。"""

    def __init__(self, stack, rt, sid):
        from playwright.sync_api import sync_playwright
        from agent.server import make_server
        server = make_server(rt, 0)
        server.start()
        stack.callback(server.stop)
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch()
        stack.callback(browser.close)
        self.page = browser.new_page()
        self.page.set_default_timeout(4000)
        self.path = "/api/sessions/%s/control" % sid
        self.sent = []
        self.page.on("request", self.record)
        self.page.goto(server.url() + "#/task/" + sid)
        self.field = self.page.locator("#composer-input")
        self.resume_button = self.page.locator("#task-banner button").filter(has_text="继续")

    def record(self, req):
        if req.method == "POST" and req.url.endswith(self.path):
            self.sent.append(req.post_data_json["op"])

    def prepare(self, index, markers):
        from playwright.sync_api import expect
        width = 375 if index % 4 in (2, 3) else 1440
        self.page.set_viewport_size({"width": width, "height": 780})
        expect(self.page.locator("#composer-queue .queue-text")).to_have_text(markers)
        self.draft = ("仍是草稿 %03d" % index) if index % 2 else ""
        self.field.fill(self.draft)
        self.square = self.page.locator("#composer-stop" if self.draft else "#composer-send.is-stop")
        self.square.click(trial=True)

    def click(self, button, op):
        with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path)) as reply:
            button.click()
        require(reply.value.ok and reply.value.request.post_data_json["op"] == op, "按钮未控制原任务")
        return reply.value.request.post_data_json

    def pause(self, seq):
        require(self.click(self.square, "pause").get("turn_seq") == seq, "停止请求轮次不正确")
        self.resume_button.wait_for()
        require(self.field.input_value() == self.draft, "停止时草稿丢失")

    def resume(self):
        self.click(self.resume_button, "resume")


def exercise(kernel, cycles, children, *, ui=False):
    with ExitStack() as stack:
        fake = FakeOpenAI("本地连接测试")
        stack.callback(fake.close)
        e = RealEnv([fake.endpoint()], kernel=kernel, model={"timeout": 20, "retries": 1})
        stack.callback(e.close)
        rt = e.rt
        gate = Stalled(fake, children=children)
        stack.callback(gate.release.set)
        sid, other = e.session(), e.session()
        text, markers = "核实本轮进度", ["排队甲", "排队乙"]
        queued = initial = None
        expected = min(3, children or 1)
        old, elapsed = None, []
        buttons = None
        for index in range(cycles):
            gate.mode = ("headers", "stream", "error")[index % 3]
            if index == 0:
                rt.submit(sid, text)
            elif buttons:
                buttons.resume()
            else:
                rt.control(sid, "resume")
            count = expected * (index + 1)
            require(wait_until(lambda count=count: len(gate.waiting) >= count, 8), "未恢复至目标并发 " + str(index))
            state = rt.control_progress(sid)
            seq = state["turn_seq"]
            require(seq is not None and state["status"] == "running" and not state["stopping"], "运行状态不一致")
            if old:
                try:
                    rt.control(sid, "pause", expected_turn=old)
                except Busy:
                    pass
                else:
                    raise RuntimeError("收到了上一轮停止信号")
            else:
                for message in markers:
                    require(rt.submit(sid, message)["queued"], "未进入队列")
                queued = rt.mq.items(sid)
                initial = {s["id"] for s in rt.store.sessions(kind="sub")}
                if ui:
                    buttons = Clicks(stack, rt, sid)
            if buttons:
                buttons.prepare(index, markers)
            independent = "独立请求 %03d" % index
            # 同一端点、不同会话的正常请求与旧任务的停止尽量同时发生。
            rt.submit(other, independent)
            start = time.monotonic()
            if buttons:
                buttons.pause(seq)
            else:
                rt.control(sid, "pause", expected_turn=seq)
            require(rt.wait_idle(sid, 3), "未能在 3 秒内暂停")
            require(wait_until(lambda count=count: len(gate.closed) == count, 2), "模拟端仍有连接")
            elapsed.append(round((time.monotonic() - start) * 1000, 1))
            state = rt.control_progress(sid)
            require(state["status"] == "paused" and not state["stopping"], "暂停状态不一致")
            require(queued == rt.mq.items(sid), "排队消息在中断时变化")
            require(rt.wait_idle(other, 4) and rt.control_progress(other)["status"] == "done", "同端点的其他请求被中断")
            other_rows = rt.store.events(other, types=("assistant_message",))
            require(len(other_rows) == index + 1 and independent in other_rows[-1]["payload"]["content"],
                    "独立任务回复错位")
            subs = rt.store.sessions(kind="sub")
            require(len(subs) == (expected if children else 0) and all(s["status"] == "paused" for s in subs),
                    "暂停后仍在派工或子任务未停")
            require(initial == {s["id"] for s in subs}, "继续后替换了原有子任务")
            old = seq
        gate.release.set()
        if buttons:
            buttons.resume()
            require(buttons.sent == ["pause", "resume"] * cycles, "按钮请求缺失、重复或错序")
        else:
            rt.control(sid, "resume")
        require(wait_until(lambda: not rt.mq.count(sid) and rt.wait_idle(sid, .1), 12), "未能完成队列")
        sent = [ev["payload"]["text"] for ev in rt.store.events(sid, types=("user_message",))]
        require(sent == [text, *markers] and rt.control_progress(sid)["status"] == "done", "交付次数、顺序或状态不一致")
        require(len(gate.closed) == len(gate.waiting), "连接残留")
        for s in [sid, *(sub["id"] for sub in rt.store.sessions(kind="sub"))]:
            require(not any("partial-draft" in str(event["payload"]) for event in
                            rt.store.events(s, types=("assistant_message",))), "中断的模型草稿进入正式记录")
        residual = rt.lives[sid]
        require(not (residual.llm_cancel or residual.sub_cancels or residual.tool_cancels), "活动请求未清理")
        return dict(kernel=kernel, children=children, cycles=cycles, parallel=expected,
                    http_closed=len(gate.closed), isolated=cycles, rejected_stale=cycles - 1,
                    pause_ms=elapsed, fifo=True, passed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, choices=range(2, 101), metavar="2..100", default=10)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ui", action="store_true", help="用 Chromium 实际点击方块和继续。需要 Playwright。")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    results = []
    for kernel in ("builtin", "langgraph"):
        for children in (0, 6):
            row = exercise(kernel, args.cycles, children, ui=args.ui)
            print(kernel, children, "连接关闭", row["http_closed"], "最长", max(row["pause_ms"]), flush=True)
            results.append(row)
    report = {"kind": "loopback", "ui": args.ui, "passed": all(r["passed"] for r in results), "runs": results}
    (args.out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
