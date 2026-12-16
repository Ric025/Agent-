"""仅终止本脚本创建的隔离子进程。用真实应用界面恢复 20 份附件和两条排队消息。"""
from __future__ import annotations

import argparse
import json
from contextlib import contextmanager
import multiprocessing
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

if __package__:
    from . import batch_reading as batch
else:
    import batch_reading as batch


QUEUED = ["第一条排队消息。请只回复「收到甲」。", "第二条排队消息。请只回复「收到乙」。"]


def _task_state(rt):
    """按一次交接边界读取状态、队列和轮数，避免把上一轮完成误当成新一轮完成。"""
    with rt.store.lock:
        sessions = rt.store.sessions()
        if len(sessions) != 1:
            return None, [], 0
        task = sessions[0]
        sid = task["id"]
        return task, rt.mq.items(sid), len(rt.store.events(sid, types=("user_message",)))


def _child_diagnostics(store, sid):
    """父动作未提交时也能诊断子组。只统计当前修订的读件回执（含被拦的失败）和拦截事件，不参与评分。"""
    rows = store.q("""
        SELECT json_extract(s.meta,'$.child_index') AS child_index, json_extract(s.meta,'$.reason') AS reason,
               COUNT(CASE WHEN e.type='loop_guard' THEN 1 END) AS loop_guard,
               COUNT(CASE WHEN e.type='tool_result' AND json_extract(e.payload,'$.ok')=0 THEN 1 END) AS failed_reads,
               COUNT(CASE WHEN e.type='tool_result' AND json_extract(e.payload,'$.ok')=1 THEN 1 END) AS successful_reads
        FROM sessions s LEFT JOIN events e ON e.session_id=s.id AND e.revision=s.revision
          AND (e.type='loop_guard' OR (e.type='tool_result'
               AND json_extract(e.payload,'$.tool') IN ('read_file','excel_read','excel_inspect')))
        WHERE s.kind='sub' AND s.parent_id=? GROUP BY s.id ORDER BY child_index
    """, (sid,))
    for row in rows:
        if type(row["child_index"]) is not int:
            row["child_index"] = None
        # 模型不可用的原始说明可能含服务地址或错误正文，只保留固定类别。
        reason = row["reason"]
        if isinstance(reason, str) and reason.startswith("模型不可用："):
            row["reason"] = "模型不可用"
        elif reason not in (None, "重复调用", "连续失败", "用户暂停", "步数用尽", "超时", "程序重启", "内核状态异常"):
            row["reason"] = "其他"
    return rows


def _save_report(out, report, snapshot):
    report["passed"] = not report["failed_checks"]
    if not report["passed"] and snapshot.get("child_diagnostics"):
        report["recovery"]["child_diagnostics"] = snapshot["child_diagnostics"]
    batch._dump(out / "report.json", report)
    return report


def _worker(pipe, tmp, ep, model, kernel, previous, simulated, parallel_required, cut_stream, mid_plan, cut_after_reads,
            click_stop, normal_tools, cut_after_pages, image_limit, profile, cut_in_slice=False):
    """独立应用进程。第一程在部分读完、下一次推理请求发出之前停住。"""
    from agent.server import make_server
    cfg = batch.isolated_config(tmp / "home", ep, model, kernel)
    if cut_stream:
        # 验收“持续不可用后重启”，缩短退避时间，让第一次额外重连也真正断开。
        cfg.data["budgets"]["reconnect_seconds"] = 2
    wire = previous or batch.Wire(image_limit=1 if cut_after_reads else image_limit, profile=profile)

    def restricted(ctx, tool, args, risk, call_id=None):
        decision = batch.guard(ctx, tool, args, risk, call_id, allow_spawn=parallel_required)
        if decision:
            wire.guard_denials.append(tool.name)
        return decision

    with patch.object(batch.capability.Capabilities, "start"), patch.object(batch.hooks, "pre_tool", restricted), \
            patch.object(batch.ocr, "CACHE_DIR", None), \
            patch.object(batch.ocr, "recognize", wraps=batch.ocr.recognize) as engine:
        rt = batch.Runtime(cfg)
        server = make_server(rt, 0)
        blocked = None
        held = set()
        release, interruption = False, {}
        try:
            rt.caps.probe_all()
            cap = rt.caps.models()[0]
            if not cap.get("alive") or cap.get("vision") is False or (
                    not simulated and previous is None and not batch._probe(ep, cfg)):
                raise RuntimeError("服务不可用或未能确认视觉输入")
            if not normal_tools:
                batch.restrict_tools(rt, parallel_required)
            if previous is None:
                rt.store.add_workspace("只读验收", str(tmp / "work"))

            def checkpoint(sid, sub):
                nonlocal blocked
                if previous is not None or not sid or (click_stop and release):
                    return
                if release and blocked == sid:
                    if interruption:
                        interruption["retries_interrupted"] += 1
                        raise ConnectionResetError("验收模拟连接仍然中断")
                    return
                if mid_plan:
                    # 让第 1 组交卷，其他组读过第一批后暂时停住。线程尚未领走的组只能在继续后创建。
                    if not sub or rt.store.session(sid)["meta"].get("child_index") == 0:
                        return
                elif parallel_required:
                    # 只拦住需分多批看的扫描件所在组，其余子任务继续工作。不要把断点等待算入网络并发。
                    suffix = ".tif" if cut_after_reads or cut_after_pages else ".pdf"
                    if not sub or not any(p.endswith(suffix) for p in rt.store.session(sid)["meta"].get("auto_files", [])):
                        return
                n = rt.store.one("SELECT COUNT(*) AS n FROM events WHERE session_id=? AND type='tool_result' AND "
                                 "json_extract(payload,'$.tool') IN ('read_file','excel_read','excel_inspect') "
                                 "AND json_extract(payload,'$.ok')=1", (sid,))["n"]
                if cut_after_pages:
                    from agent import readledger
                    rows = rt.store.q("SELECT json_extract(payload,'$.content') AS body FROM events WHERE session_id=? "
                                      "AND type='tool_result' AND json_extract(payload,'$.tool')='read_file' AND "
                                      "json_extract(payload,'$.ok')=1", (sid,))
                    n = tiff_count(dict(readledger.parse(r["body"])[0], ok=True) for r in rows if r["body"])
                    if cut_in_slice and not rt.store.one(
                            "SELECT 1 FROM events WHERE session_id=? AND type='image_observation' "
                            "AND json_extract(payload,'$.scan_slice.pages[0]')=? LIMIT 1", (sid, cut_after_pages)):
                        return
                if n >= (cut_after_reads or cut_after_pages or (1 if parallel_required else 6)):
                    with rt.cv:
                        blocked = sid
                        held.add(sid)
                        rt.cv.wait_for(lambda: rt.closing or release)
                        if release and not rt.closing:
                            return
                    raise RuntimeError("验收结束，已取消断点处的请求")

            def disconnect(sid, response, via_httpx):
                # 切断本脚本的单个推理流，不触碰服务配置。未完成请求不算成功送达。
                if not release or sid != blocked:
                    return
                try:
                    for line in (response.iter_lines() if via_httpx else response):
                        line = line.encode() if isinstance(line, str) else line
                        if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]"):
                            interruption.update(first_event_bytes=len(line), sid=sid, retries_interrupted=0)
                            break
                finally:
                    response.close()
                if via_httpx:
                    import httpx
                    raise httpx.ReadError("验收模拟流中断", request=response.request)
                raise ConnectionResetError("验收模拟流中断")

            with wire.capture(rt.kernel_name, ep, before_send=checkpoint, after_open=disconnect if cut_stream else None):
                rt.recover()
                server.start()
                pipe.send((server.url(), rt.kernel_name))
                while True:
                    op = pipe.recv()
                    if op == "stop":
                        return
                    if op == "interrupt" and (cut_stream or click_stop) and blocked:
                        with rt.cv:
                            release = True
                            rt.cv.notify_all()
                    task, queue, users = _task_state(rt)
                    if not task:
                        pipe.send({})
                        continue
                    sid = task["id"]
                    data = {"sid": sid, "status": task["status"], "blocked": blocked,
                            "queued": [it["text"] for it in queue], "queue_ids": [it["id"] for it in queue],
                            "users": users,
                            "requests": wire.attempts, "ocr": engine.call_count}
                    if click_stop and release:
                        # 只计已建立传输的请求。卡在本地栅栏上的线程不能算并发。
                        with rt.cv:
                            lv = rt._live(sid)
                            connected = 0
                            for ev in lv.sub_cancels:
                                with ev._guard:
                                    connected += any(s.fileno() >= 0 for s in list(ev._sockets))
                            active = {t.name for t in threading.enumerate()}
                            data.update(live_network=connected, reason=task["meta"].get("reason"),
                                        no_inflight=not (lv.alive or lv.llm_cancel or lv.sub_cancels or lv.tool_cancels
                                            or any("model-" + sub in active for sub in held)))
                    if op in ("snapshot", "result"):
                        data.update(batch.ledger(rt.store, sid, wire), wire=wire,
                                    approval_mode=cfg.get("approval_mode"), normal_tools=normal_tools)
                        if op == "result" and data["children"]:
                            data["child_diagnostics"] = _child_diagnostics(rt.store, sid)
                        if wire.timings is not None:
                            m = rt.caps.models()[0]
                            data["profile"] = {key: m.get(key) for key in ("context", "max_output", "context_source",
                                                                        "context_full", "batch_images")}
                            data["notes"] = [json.loads(row["note"]) for row in rt.store.q(
                                "SELECT json_extract(e.payload,'$.page_note') AS note FROM events e "
                                "JOIN sessions s ON e.session_id=s.id WHERE (s.id=? OR "
                                "(s.kind='sub' AND s.parent_id=?)) AND e.type='assistant_message' AND "
                                "json_type(e.payload,'$.page_note')='object' ORDER BY e.seq", (sid, sid))]
                        if interruption:
                            data["stream_interruption"] = dict(interruption, no_reply_committed=not any(
                                not e["payload"].get("tool_calls") for e in rt.store.events(
                                    blocked, types=("assistant_message",))))
                    elif parallel_required:
                        planned = rt.store.one("SELECT MAX(json_array_length(payload,'$.auto_groups')) AS n "
                                               "FROM events WHERE session_id=? AND type='assistant_message'", (sid,))
                        data.update(children=batch.child_states(rt.store, sid, wire), planned=planned["n"])
                        if mid_plan:
                            with rt.cv:
                                data.update(held=sorted(held), parallelism=rt.sub_limits()["max_parallel"])
                    pipe.send(data)
        finally:
            server.stop()
            rt.shutdown()


def tiff_count(steps):
    """触发点按本次受控样本唯一 TIFF 已渲染的不同页计算。最终覆盖仍另外查原图是否进入请求。"""
    return len({n for r in steps if r.get("ok") and r.get("path", "").split("#")[0].endswith(".tif")
                for n in r.get("view_pages", []) if type(n) is int and n > 0})


def _app(tmp, ep, model, kernel, previous=None, simulated=False, parallel_required=False, cut_stream=False,
         mid_plan=False, cut_after_reads=0, click_stop=False, normal_tools=False,
         cut_after_pages=0, image_limit=None, profile=False, cut_in_slice=False):
    return application_process(_worker, tmp, ep, model, kernel, previous, simulated, parallel_required, cut_stream,
                               mid_plan, cut_after_reads, click_stop, normal_tools, cut_after_pages, image_limit, profile,
                               cut_in_slice)


@contextmanager
def application_process(worker, *args):
    """只关自己建立的验收进程。临时工作区和数据库由调用方保留到所有重启测试完成。"""
    ctx = multiprocessing.get_context("spawn")
    pipe, child = ctx.Pipe()
    proc = ctx.Process(target=worker, args=(child, *args))
    proc.start()
    child.close()

    def call(op=None, timeout=30):
        if op:
            pipe.send(op)
        if not pipe.poll(timeout):
            raise TimeoutError("验收进程超时")
        return pipe.recv()

    try:
        url, selected = call(timeout=120)
        yield url, selected, call, proc
    finally:
        if proc.is_alive():
            try:
                pipe.send("stop")
                proc.join(timeout=10)
            except (BrokenPipeError, EOFError, OSError):
                pass  # 强杀后连接先于进程句柄断开，仍需回收本次子进程
        if proc.is_alive():
            proc.kill()
        proc.join(timeout=10)
        pipe.close()


def _wait(call, condition, timeout, *, interrupt=False, interval=.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = call("state")
        if state and condition(state):
            return state
        if state and (state["status"] in ("waiting_approval", "waiting_input", "failed", "cancelled", "paused")
                      or (interrupt and state["status"] == "done")):
            raise RuntimeError("任务提前停下，状态为 " + state["status"])
        if interrupt and any(c["status"] in ("failed", "paused", "cancelled") for c in state.get("children", [])):
            raise RuntimeError("子会话意外停下，未到达可中断的混合进度")
        time.sleep(interval)
    raise TimeoutError("任务没有按期进入预期状态")


def _send(page, which, text):
    field = page.locator("#" + which + "-input")
    field.fill(text)
    field.press("Enter")


def _checkpoint_ready(state):
    if not state["blocked"]:
        return False
    if "children" not in state:
        return True
    children = state["children"]
    if "held" in state:
        running = {c["sid"] for c in children if c["status"] == "running"}
        return (len(children) < state["planned"] and len(running) == state["parallelism"]
                and running == set(state["held"]) and len(children) == len(running) + 1
                and any(c["status"] == "done" and c["child_index"] == 0 for c in children))
    # 等其他组都提交，再拍快照并终止进程。防止快照与终止之间有另一组正好提交。
    return (len(children) >= 2 and len(children) == state["planned"]
            and any(c["sid"] == state["blocked"] and c["status"] == "running" for c in children)
            and all(c["status"] == "done" for c in children if c["sid"] != state["blocked"]))


def overlap_summary(steps, saved_ids, *, shared=False):
    """以已交给模型的页、嵌图、字符及工作表行核实重启后的重叠。测试附件在运行期间固定版本。
    单纯改变 max_chars 或换一个动作号，不能把已送达的内容变成新进度。
    """
    import collections
    from agent.doctext import split_view
    previous = set(saved_ids)
    spans, views = collections.defaultdict(list), collections.defaultdict(set)
    counts = dict(actions=0, fully_repeated=0, text_chars=0, rows=0, pages=0, pictures=0)
    paths = set()
    for r in sorted(steps, key=lambda r: r.get("action_id") not in previous):
        if not r.get("ok") or not r.get("delivered") or not r.get("action_id") or not r.get("path"):
            continue
        saved = r["action_id"] in previous
        base, kind, _ = split_view(r["path"])
        scope = (None if shared else r.get("sid"), base)
        size, overlap = 0, 0
        for label, field in (("pages", "sent_pages"), ("pictures", "sent_pictures")):
            present = set(r.get(field) or ())
            if saved:
                views[scope, label].update(present)
            else:
                common = len(present & views[scope, label])
                counts[label] += common
                overlap += common
                size += len(present)
        for label, start, length, selector in (
                ("text_chars", r.get("offset"), r.get("chars"), r["path"] if kind else None),
                ("rows", r.get("start"), r.get("rows"), r.get("sheet"))):
            if type(start) is not int or type(length) is not int or length <= 0:
                continue
            ranges = spans[scope, label, selector]
            if saved:
                ranges.append((start, start + length))
                continue
            size += length
            left, right = start, start + length
            for a, b in sorted(ranges):
                common = max(0, min(b, right) - max(a, left))
                overlap += common
                counts[label] += common
                left = max(left, b)
                if left >= right:
                    break
        if overlap:
            counts["actions"] += 1
            counts["fully_repeated"] += int(overlap == size)
            paths.add(base)
    counts["files"] = len(paths)
    return counts


def recovery_evidence(before, paused, final, *, mid_plan=False):
    """对齐动作身份和子会话。重复派工即使换了新动作号，也不能通过。"""
    saved, rows = before["read_actions"], final["read_actions"]
    ids = [r["id"] for r in rows]
    seen = {(r["sid"], r["digest"]) for r in saved if r["ok"]}
    repeated = [r["id"] for r in rows[len(saved):] if r["ok"] and (r["sid"], r["digest"]) in seen]
    snapshots = [[{k: v for k, v in c.items() if k != "committed_at"} for c in state["children"]]
                 for state in (before, paused, final)]
    old, resumed, new = ({c["sid"]: c for c in stage} for stage in snapshots)
    done = [key for key, c in old.items() if c["status"] == "done"]
    interrupted = set(before.get("stopped_children", []))
    interrupted.add(before.get("stream_interruption", {}).get("sid"))
    pending = [key for key, c in old.items() if c["status"] == "running" or (
        c["status"] == "paused" and key in interrupted)]
    identity = ("parent_action_id", "child_index", "auto_files", "files")
    reused = (old.keys() == resumed.keys() <= new.keys()
              and all(old[key].get(k) == resumed[key].get(k) == new[key].get(k) for key in old for k in identity))
    extra = {}
    if mid_plan:
        plans = [e["payload"]["auto_groups"] for e in before["events"]
                 if e["type"] == "assistant_message" and e["payload"].get("auto_groups")]
        plan = plans[0] if len(plans) == 1 else []
        # 只允许计划中尚未启动的组产生新会话。不能用新会话替换旧组，也不能调换分配的文件。
        fresh = (len(done) == 1 and len(pending) >= 2 and len(old) < len(new) == len(plan)
                 and len(new) == len(snapshots[2]) and len({g["parent_action_id"] for g in new.values()}) == 1
                 and {g["child_index"] for g in new.values()} == set(range(len(plan)))
                 and all(g["status"] == "done" and g["requests"] > 0 and
                         g["files"] == g["auto_files"] == plan[g["child_index"]] for g in new.values()))
        extra.update(original_plan=plan, original_children_reused=reused, unstarted_groups_delivered=fresh)
    unchanged = all(old[key] == resumed.get(key) == new.get(key) for key in done)
    continued = all(resumed.get(key, {}).get("status") == "paused" and new.get(key, {}).get("status") == "done"
                    and new[key]["requests"] > old[key]["requests"] for key in pending)
    return {"reads_before_crash": len(saved), "reads_after_continue": len(rows) - len(saved),
            "saved_read_action_ids": [r["id"] for r in saved], "new_read_action_ids": ids[len(saved):],
            "saved_read_actions_preserved_once": bool(saved) and paused["read_actions"] == saved
            and rows[:len(saved)] == saved and len(set(ids)) == len(ids) and all(ids),
            "repeated_saved_reads": repeated,
            "children_before_crash": snapshots[0], "children_after_resume": snapshots[1],
            "children_after_continue": snapshots[2],
            **extra, "same_children": reused and old.keys() == new.keys(),
            "completed_children_preserved_once": bool(done) and unchanged,
            "unfinished_children_continued": bool(pending) and continued}


def page_proof(notes, inputs):
    """仅由独立验收进程比对合成 TIFF 的单页真值。完整得分另由实际送达和定稿评分决定。"""
    name = next(p for p in inputs if p.lower().endswith(".tif"))
    truth = inputs[name]
    recorded, errors = {}, set()
    for note in notes:
        if note.get("path") != name:
            continue
        pages, values = note["pages"], note.get("values") or []
        for i, n in enumerate(pages):
            if (n in recorded or not 1 <= n <= len(truth) or len(values) != len(pages)
                    or values[i] != [truth[n - 1]]):
                errors.add(n)
            recorded[n] = True
    missing = sorted(set(range(1, len(truth) + 1)) - recorded.keys())
    return {"recorded": len(recorded), "correct": len(recorded) - len(errors),
            "pending": missing, "mismatched": sorted(errors)}


def _summary(info, current, expected, originals, started, previous_ocr=0):
    """只评第一轮。提前暂停时同样保存证据，避免把中断测试自身未执行误报成恢复通过。"""
    events = current["events"]
    turns = [(i, e["payload"]) for i, e in enumerate(events) if e["type"] == "user_message"]
    first = events[:turns[1][0]] if len(turns) > 1 else events
    files = turns[0][1].get("files") or []
    damaged = info["damaged_file"]
    report = {**info, "user_turns": len(turns), "upload_verified": files == list(expected), "attachments": len(files),
              "status": current["status"], "ocr_attempts": previous_ocr + current["ocr"],
              "seconds": round(time.monotonic() - started, 2), **originals.report(),
              **batch._audit(first, expected, current["wire"], damaged, evidence=current,
                             tiff_pages=info.get("tiff_pages", 1))}
    wire = current["wire"]
    if wire.timings is not None:
        report.update(request_timings=wire.timings, inference_active_seconds=batch.timing.active_seconds(wire.timings))
        report.update(model_profile=current.get("profile"), page_proof=page_proof(current.get("notes", []), expected))
        report["compactions"] = [{k: e["payload"][k] for k in ("upto_seq", "method", "reason", "attempts", "usage",
                                                               "elapsed_ms", "output_limit", "endpoints_used",
                                                               "covered_messages", "estimated_before", "estimated_after")
                                  if k in e["payload"]} for e in first + current.get("child_events", [])
                                 if e["type"] == "summary"]
    allowed = batch.ALLOWED | ({"spawn_agent"} if info["parallel_required"] else set())
    report.update(approval_mode=current["approval_mode"], normal_tools=current["normal_tools"],
                  guard_denials=wire.guard_denials,
                  outside_tools=sorted({t for t in report["tools_used"] if t and t not in allowed}),
                  child_tool_names=sorted({t for c in current["children"] for t in wire.tool_names[c["sid"]]}),
                  parent_tool_names=sorted(wire.tool_names[current["sid"]]))
    report["failed_checks"] = batch.failed_checks(report, damaged)
    return report, turns


def _check_resume_button(page):
    """只做命中检测，不提前启动任务。可见按钮还可能被入库通知挡住。"""
    from playwright.sync_api import expect
    resume = page.locator("#task-banner button").filter(has_text="继续").first
    expect(resume).to_be_visible()
    resume.click(trial=True, timeout=1500)


def _click_stop(page, call, path, ready, timeout, with_draft=False, *, out=None):
    from playwright.sync_api import expect
    draft = "尚未发送的草稿，不应加入队列"
    field = page.locator("#composer-input")
    if with_draft:
        field.fill(draft)
        expect(page.locator("#composer-send")).to_have_attribute("aria-label", "发送")
    square = page.locator("#composer-stop" if with_draft else "#composer-send.is-stop")
    expect(square).to_be_visible()
    square.click(trial=True)
    if out is not None:
        # 保存测试页面。排在解锁请求和开始计时之前，不把截图耗时计入停止耗时。
        page.screenshot(path=str(out / "before-click.png"))
    call("interrupt")
    at_click = _wait(call, lambda s: s.get("live_network") == len(ready["held"]), min(12, timeout),
                     interrupt=True, interval=.01)
    start = time.monotonic()
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path + "/control")) as sent:
        square.click()
    ack = sent.value.ok and sent.value.request.post_data_json.get("op") == "pause"
    stopped = _wait(call, lambda s: s["status"] == "paused", min(12, timeout), interval=.02)
    while not stopped["no_inflight"] and time.monotonic() - start < 3:
        time.sleep(.02)
        stopped = call("state")
    elapsed = round(1000 * (time.monotonic() - start))
    _check_resume_button(page)
    expect(page.locator("#composer-queue .queue-item")).to_have_count(len(QUEUED))
    active = {c["sid"] for c in stopped["children"] if c["status"] == "paused"}
    same = {c["sid"] for c in stopped["children"]} == {c["sid"] for c in ready["children"]}
    return {"live_at_click": at_click["live_network"], "elapsed_ms": elapsed, "ui_ack": ack,
            "draft_preserved": field.input_value() == draft if with_draft else None,
            "no_inflight": stopped["no_inflight"], "reason": stopped["reason"],
            "queue_unchanged": stopped["queue_ids"] == at_click["queue_ids"] and stopped["queued"] == QUEUED,
            "no_new_groups": same and active == set(ready["held"])}


def _check_mode(parallel_required, mid_plan, cut_stream, cut_after_reads, tiff_pages, click_stop, with_draft,
                cut_after_pages=0, image_limit=None):
    if (cut_stream or mid_plan or click_stop) and not parallel_required:
        raise ValueError("断流、计划中断和点击方块试验要求 --parallel-required")
    if cut_stream and (mid_plan or click_stop):
        raise ValueError("--cut-stream 不能和 --mid-plan 或 --click-stop 同用")
    if type(cut_after_reads) is not int or (cut_after_reads and not (
            (cut_stream or click_stop) and not mid_plan and 0 < cut_after_reads < tiff_pages)):
        raise ValueError("--cut-after-reads 要求断流或点击方块，不能与 --mid-plan 同用，次数须大于零、小于 TIFF 页数")
    if type(cut_after_pages) is not int or (cut_after_pages and not (
            (cut_stream or click_stop) and not mid_plan and not cut_after_reads and 0 < cut_after_pages < tiff_pages)):
        raise ValueError("--cut-after-pages 要求断流或点击方块，不能与次数断点同用，页数须大于零、小于 TIFF 页数")
    if image_limit is not None and (type(image_limit) is not int or image_limit < 1 or cut_after_reads):
        raise ValueError("--image-limit 必须为正数，不能与自带单图限制的 --cut-after-reads 一起使用")
    if click_stop and not (mid_plan or cut_after_reads or cut_after_pages):
        raise ValueError("--click-stop 要求 --mid-plan、--cut-after-reads 或 --cut-after-pages")
    if with_draft and not click_stop:
        raise ValueError("--with-draft 要求 --click-stop")


def run(ep, model, kernel, seed, out, *, timeout=900, simulated=False, parallel_required=False,
        long=False, broken=False, tiff_pages=1, cut_stream=False, mid_plan=False, cut_after_reads=0, click_stop=False,
        with_draft=False, normal_tools=False, cut_after_pages=0, image_limit=None, reference_035=None, profile=False,
        cut_in_slice=False):
    from playwright.sync_api import sync_playwright, expect
    if cut_in_slice and not (simulated and cut_after_pages and parallel_required):
        raise ValueError("细分批次断点只用于并行回环测试")
    batch.check_simulated(ep, simulated)
    _check_mode(parallel_required, mid_plan, cut_stream, cut_after_reads, tiff_pages, click_stop, with_draft,
                cut_after_pages, image_limit)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="resume20_") as folder, patch.dict(os.environ, {
            "COMPANYAGENT_SITE": "", "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false",
            "ANONYMIZED_TELEMETRY": "FALSE"}), sync_playwright() as pw:
        tmp = Path(folder)
        root, source = tmp / "work", tmp / "samples"
        root.mkdir()
        expected = batch.generate(source, seed, long=long, tiff_pages=tiff_pages)
        damaged = batch.damage_one(source) if broken else None
        replay = batch.replay_035(reference_035, source, expected, seed=seed, long=long, broken=broken,
                                  tiff_pages=tiff_pages) if reference_035 else None
        originals = batch.Originals(source, root, expected)
        batch.export(source, expected, out)
        info = {"kind": "loopback" if simulated else "live", "model": ep["model"], "seed": seed,
                "via": "ui-restart", "prompt": batch.PROMPT, "parallel_required": parallel_required,
                "long": long, "damaged_file": damaged, "tiff_pages": tiff_pages, "cut_stream": cut_stream,
                "mid_plan": mid_plan, "cut_after_reads": cut_after_reads, "click_stop": click_stop, "with_draft": with_draft}
        if replay:
            info["corpus_sha256"] = replay
        if cut_after_pages:
            info["cut_after_pages"] = cut_after_pages

        def failure(stage, error, previous_ocr=0):
            snapshot = call("result")
            report, _ = _summary(info, snapshot, expected, originals, started, previous_ocr)
            report["recovery"] = {"stage": stage, "queue_ok": False, "queued": snapshot["queued"],
                                  "error": type(error).__name__, "reads": len(snapshot["read_actions"])}
            report["failed_checks"].append("recovery_" + stage)
            return _save_report(out, report, snapshot)

        browser = pw.chromium.launch(channel="chromium", headless=True)
        with _app(tmp, ep, model, kernel, simulated=simulated, parallel_required=parallel_required,
                  cut_stream=cut_stream, mid_plan=mid_plan, cut_after_reads=cut_after_reads,
                  click_stop=click_stop, normal_tools=normal_tools, cut_after_pages=cut_after_pages,
                  image_limit=image_limit, profile=profile, cut_in_slice=cut_in_slice) as (url, selected, call, proc):
            info["kernel"] = selected
            page = browser.new_page(viewport={"width": 1440, "height": 980})
            page.goto(url)
            batch.attach_and_send(page, source, expected, out, originals)
            try:
                ready = _wait(call, _checkpoint_ready, timeout, interrupt=True)
            except (RuntimeError, TimeoutError) as exc:
                return failure("before_kill", exc)
            path = "/api/sessions/" + ready["sid"]
            for position, msg in enumerate(QUEUED, 1):
                with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path + "/message")) as sent:
                    _send(page, "composer", msg)
                receipt = sent.value.json()
                if not receipt.get("queued") or receipt.get("position") != position:
                    raise RuntimeError("未按预期顺序成功排队")
            expect(page.locator("#composer-queue .queue-item")).to_have_count(2)
            square = None
            if click_stop:
                if not mid_plan:
                    ready["held"] = [ready["blocked"]]  # 其他组均已完成，只中断仍在读 TIFF 的子任务。
                try:
                    square = _click_stop(page, call, path, ready, timeout, with_draft, out=out)
                except (RuntimeError, TimeoutError) as exc:
                    return failure("click_stop", exc)
                print("点击方块", square, flush=True)
            if cut_stream:
                call("interrupt")
                try:
                    _wait(call, lambda s: s["status"] == "paused", min(120, timeout), interrupt=False)
                except (RuntimeError, TimeoutError) as exc:
                    return failure("stream_interruption", exc)
            before = call("snapshot")
            if click_stop:
                before["stopped_children"] = ready["held"]
            originals.checkpoint("before_kill")
            if before["status"] != ("paused" if cut_stream or click_stop else "running") or before["queued"] != QUEUED:
                return failure("before_kill", RuntimeError("终止进程之前任务状态或排队消息不符"))
            if cut_stream:
                cut = before.get("stream_interruption", {})
                if not cut.get("first_event_bytes") or not cut.get("no_reply_committed"):
                    return failure("stream_interruption", RuntimeError("未切到有效的数据帧或已提交不完整内容"))
                print("已读取首个流式数据帧并断开本次连接，任务暂停，排队消息仍在。", flush=True)
            print("中断前排队 2 条，已发出 %d 次模型请求，子任务状态" % before["requests"],
                  [c["status"] for c in before["children"]], flush=True)
            page.screenshot(path=str(out / "before-kill.png"))
            proc.kill()
            proc.join(timeout=10)
            if proc.is_alive():
                raise RuntimeError("未能终止验收子进程")
            page.close()
        with _app(tmp, ep, model, kernel, before["wire"], simulated, parallel_required,
                  normal_tools=normal_tools) as (url, _, call, _):
            page = browser.new_page(viewport={"width": 1440, "height": 980})
            page.goto(url)
            state = call("state")
            if state["status"] != "paused" or state["queued"] != QUEUED or state["sid"] != before["sid"]:
                raise RuntimeError("恢复时状态、会话或队列不一致")
            _send(page, "home", "/resume")
            page.wait_for_function("id => location.hash.endsWith('/' + id)", arg=before["sid"])
            expect(page.locator("#composer-queue .queue-item")).to_have_count(2)
            expect(page.locator("#composer-queue .queue-text")).to_have_text(QUEUED)
            _check_resume_button(page)
            if square is not None:
                square["resume_clickable_both"] = True
            page.screenshot(path=str(out / "paused.png"))
            state = call("snapshot")
            if state["status"] != "paused" or state["requests"] != before["requests"] or state["users"] != 1:
                raise RuntimeError("仅找回时不应提早执行任务")
            originals.checkpoint("after_resume")
            print("已找回，任务保持暂停，两条消息仍在排队。输入继续", flush=True)
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path + "/control")):
                _send(page, "composer", "继续")
            try:
                _wait(call, lambda s: s["status"] == "done" and s["users"] >= 3 and not s["queued"], timeout)
            except (RuntimeError, TimeoutError) as exc:
                return failure("after_continue", exc, before["ocr"])
            final = call("result")
            expect(page.locator("#composer-queue .queue-item")).to_have_count(0)
            page.screenshot(path=str(out / "result.png"))
        browser.close()
        report, turns = _summary(info, final, expected, originals, started, before["ocr"])
        events = final["events"]
        user_texts = [p["text"] for _, p in turns]
        boundaries = [i for i, _ in turns] + [len(events)]
        replies = [[e["payload"].get("content", "") for e in events[start:end]
                    if e["type"] == "assistant_message" and not e["payload"].get("tool_calls")]
                   for start, end in zip(boundaries, boundaries[1:])]
        queue_replies = [s for turn in replies[1:] for s in turn]
        queue_ids_ok = (before["queue_ids"] == state["queue_ids"] and len(set(before["queue_ids"])) == len(QUEUED)
                        and not final["queue_ids"])
        delivered = (user_texts == [batch.PROMPT, *QUEUED] and state["queued"] == QUEUED
                     and not final["queued"] and queue_ids_ok)
        answered = all(len(reply) == 1 for reply in replies) and queue_replies == ["收到甲", "收到乙"]
        queue_calls = sum(e["type"] == "tool_started" for e in events[boundaries[1]:])
        queue_ok = delivered and answered and not queue_calls
        recovery = {"before": before["status"], "after_resume": state["status"],
                    "stream_interruption": before.get("stream_interruption"),
                    "automatic_model_calls": state["requests"] - before["requests"],
                    "same_session": before["sid"] == state["sid"] == final["sid"],
                    **recovery_evidence(before, state, final, mid_plan=mid_plan), "queue_ids_preserved": queue_ids_ok,
                    "queue_before": before["queued"], "queue_after_resume": state["queued"],
                    "queue_after_continue": final["queued"], "queue_replies": queue_replies, "queue_ok": queue_ok,
                    "queue_user_messages": user_texts[1:], "queue_delivered_once_in_order": delivered,
                    "queue_answers_exact": answered, "queue_tool_calls": queue_calls, "literal_reply_retries": sum(
                        e["type"] == "model_retry" and e["payload"].get("reason") == "literal_reply" for e in events)}
        report["recovery"] = recovery
        if profile:
            recovery["before_page_proof"] = page_proof(before.get("notes", []), expected)
            if report["page_proof"]["mismatched"] or recovery["before_page_proof"]["mismatched"]:
                report["failed_checks"].append("page_notes_mismatched")
        recovery["overlap"] = overlap_summary(report["reads"], recovery["saved_read_action_ids"])
        recovery["all_sessions_overlap"] = overlap_summary(report["reads"], recovery["saved_read_action_ids"], shared=True)
        normal = [step for step in report["reads"] if not step.get("image_recheck")]
        recovery["unplanned_overlap"] = overlap_summary(normal, recovery["saved_read_action_ids"], shared=True)
        checks = ["same_session", "saved_read_actions_preserved_once", "queue_ok"]
        if click_stop:
            recovery["square"] = square
            if with_draft and not square["draft_preserved"]:
                report["failed_checks"].append("draft")
            expected_live = square["live_at_click"] >= 2 if mid_plan else square["live_at_click"] == 1
            if (not all(square[k] for k in ("no_new_groups", "ui_ack", "queue_unchanged", "no_inflight"))
                    or square["reason"] != "用户暂停" or square["elapsed_ms"] >= 3000 or not expected_live):
                report["failed_checks"].append("square")
        if cut_after_reads:
            interrupted = ready["blocked"] if click_stop else (before.get("stream_interruption") or {}).get("sid")
            recovery["interrupted_group_reads"] = sum(bool(a["ok"]) and a["sid"] == interrupted
                                                      for a in before["read_actions"])
            if recovery["interrupted_group_reads"] < cut_after_reads:
                report["failed_checks"].append("late_cut_not_reached")
        if cut_after_pages:
            saved = set(recovery["saved_read_action_ids"])
            actual = tiff_count(s for s in report["reads"] if s["action_id"] in saved)
            recovery["interrupted_group_pages"] = actual
            if not cut_after_pages <= actual < tiff_pages:
                report["failed_checks"].append("late_page_cut_not_reached")
        if parallel_required:
            checks.extend(["completed_children_preserved_once", "unfinished_children_continued"])
            checks.extend(["original_children_reused", "unstarted_groups_delivered"] if mid_plan else ["same_children"])
            if recovery["repeated_saved_reads"]:
                report["failed_checks"].append("repeated_saved_reads")
            if recovery["overlap"]["fully_repeated"]:
                report["failed_checks"].append("repeated_saved_ranges")
            elif recovery["unplanned_overlap"]["fully_repeated"]:
                report["failed_checks"].append("repeated_other_group")
        for key in checks:
            if not recovery[key]:
                report["failed_checks"].append(key)
        if recovery["reads_after_continue"] <= 0:
            report["failed_checks"].append("reads_after_continue")
        return _save_report(out, report, final)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--endpoint")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--parallel-required", action="store_true", help="待其他子任务完成，在扫描件组推理前中断并检验复用")
    parser.add_argument("--kernel", choices=("auto", "builtin", "langgraph"), help="只改变验收内核")
    parser.add_argument("--cut-stream", action="store_true", help="收到扫描件组首个数据帧后断开客户端，等待任务暂停再重启")
    parser.add_argument("--cut-after-reads", type=int, default=0,
                        help="限为每次一图，等待其他组完成且 TIFF 组已有 N 次成功读取，再断流或点击方块")
    parser.add_argument("--cut-after-pages", type=int, default=0, help="按 TIFF 渲染页数设断点，默认不限制端点")
    parser.add_argument("--image-limit", type=int, help="显式模拟端点单请求图片上限")
    parser.add_argument("--reference-035", type=Path, help="复用 0.35.0 发布的、经哈希校验的合成样本压缩包")
    parser.add_argument("--profile", action="store_true", help="统计各次请求时长、用量和结束原因，不记报文内容")
    parser.add_argument("--mid-plan", action="store_true", help="已有完成、运行、未启动三类组时强制终止，再从界面恢复")
    parser.add_argument("--click-stop", action="store_true", help="配合 --mid-plan 或 --cut-after-reads，有在途请求时点击方块")
    parser.add_argument("--with-draft", action="store_true", help="配合 --click-stop 验证草稿与排队内容分离")
    parser.add_argument("--normal-tools", action="store_true", help="两次启动都保留正常工具设置，验收钩子仍限制为只读本批材料")
    parser.add_argument("--long", action="store_true", help="拉长四份文档，编号分布在默认读取的多个区间")
    parser.add_argument("--tiff-pages", type=int, default=1, choices=range(1, 129), metavar="1..128", help="逐页独立验收 TIFF")
    parser.add_argument("--broken", action="store_true", help="故意损坏第 17 份图片")
    args = parser.parse_args()
    try:
        _check_mode(args.parallel_required, args.mid_plan, args.cut_stream, args.cut_after_reads,
                    args.tiff_pages, args.click_stop, args.with_draft, args.cut_after_pages, args.image_limit)
    except ValueError as exc:
        parser.error(str(exc))
    if args.out.exists():
        parser.error("输出目录已存在，请选一个新目录。")
    cfg = batch.config.Config()
    try:
        ep = batch.select(cfg.get("endpoints"), args.model, args.endpoint)
    except ValueError as exc:
        parser.error(str(exc))
    result = run(ep, cfg.get("model"), args.kernel or cfg.get("kernel") or "auto", args.seed, args.out, timeout=args.timeout,
                 parallel_required=args.parallel_required, long=args.long, broken=args.broken,
                 tiff_pages=args.tiff_pages, cut_stream=args.cut_stream, mid_plan=args.mid_plan,
                 cut_after_reads=args.cut_after_reads, click_stop=args.click_stop, with_draft=args.with_draft,
                 normal_tools=args.normal_tools, cut_after_pages=args.cut_after_pages, image_limit=args.image_limit,
                 reference_035=args.reference_035, profile=args.profile)
    print("核对正确", result["score"]["correct_fields"], "/", result["score"]["readable_fields"],
          "子请求峰值", result["parallel"]["child_request_peak"], "队列", result["recovery"]["queue_ok"],
          "未通过项", result["failed_checks"])
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
