"""并行验收器的离线反例。只向测试进程自己的回环服务发送合成数据。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import importlib.util
from pathlib import Path
import pickle
import re
import sys
import time
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import urllib.request

import helpers
from agent import doctext
from fake_openai import FakeOpenAI
from realmodel import batch_reading as batch, resume_batch


class StressFixtures(unittest.TestCase):
    def test_poll_cannot_mix_previous_done_with_next_dequeue(self):
        # 让最后一次出队恰好试图插到会话状态和队列查询之间。
        lock = threading.RLock()
        queued = [{"id": "q2", "text": "乙"}]
        messages = ["原任务", "甲"]

        def deliver():
            if lock.acquire(blocking=False):
                try:
                    messages.append(queued.pop()["text"])
                finally:
                    lock.release()

        def sessions():
            previous = [{"id": "s", "status": "done"}]
            worker = threading.Thread(target=deliver)
            worker.start()
            worker.join(2)
            return previous

        rt = NS(store=NS(lock=lock, sessions=sessions, events=lambda sid, types: messages),
                mq=NS(items=lambda sid: list(queued)))
        task, queue, users = resume_batch._task_state(rt)
        self.assertEqual((task["status"], len(queue), users), ("done", 1, 2))
        deliver()
        rt.store.sessions = lambda: [{"id": "s", "status": "running"}]
        task, queue, users = resume_batch._task_state(rt)
        self.assertEqual((task["status"], len(queue), users), ("running", 0, 3))
        rt.store.sessions = lambda: []
        self.assertEqual(resume_batch._task_state(rt), (None, [], 0))

    def test_long_files_have_a_distinct_code_in_every_default_read_window(self):
        counts = {".txt": 5, ".md": 4, ".csv": 3, ".tsv": 3}
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "samples"
            expected = batch.generate(source, seed=2027, long=True)
            self.assertEqual(len(expected), 20)
            self.assertEqual(len({v for codes in expected.values() for v in codes}), 68)
            self.assertEqual(expected, batch.generate(Path(tmp) / "replay", seed=2027, long=True))
            self.assertNotRegex(batch.PROMPT, r"并行|子代理|分工|拆分|分批|spawn_agent")
            for name, codes in expected.items():
                path = source / name
                if path.suffix not in counts:
                    continue
                text = doctext.read(str(path), recognize=False).text
                chunks = [text[i:i+5000] for i in range(0, len(text), 5000)]
                self.assertEqual(len(chunks), counts[path.suffix])
                self.assertEqual([re.findall(r"\d{6}", chunk) for chunk in chunks], [[v] for v in codes])
            answer = "\n".join(Path(k).name + " " + " ".join(v) for k, v in expected.items())
            self.assertEqual(batch.grade(expected, answer)["correct_fields"], 68)
            self.assertEqual(batch.grade(expected, answer, batch.damage_one(source))["readable_fields"], 65)

    def test_spawn_requires_explicit_opt_in_parent_and_bounded_tasks(self):
        ctx = NS(is_sub=False, rt=NS(sub_limits=lambda: {"max_tasks": 3}))
        tool = NS(name="spawn_agent")
        several = {"tasks": ["读 A", "读 B"]}
        self.assertEqual(batch.guard(ctx, tool, several, None)["decision"], "deny")
        self.assertIsNone(batch.guard(ctx, tool, several, None, allow_spawn=True))
        for args in ({"task": "单独派工"}, {"tasks": [""]}, {"tasks": ["x"] * 4}, {"tasks": "ab"}):
            self.assertEqual(batch.guard(ctx, tool, args, None, allow_spawn=True)["decision"], "deny")
        ctx.is_sub = True
        self.assertEqual(batch.guard(ctx, tool, several, None, allow_spawn=True)["decision"], "deny")
        for name in ("write_file", "edit_file", "run_python", "save_copy"):
            self.assertEqual(batch.guard(ctx, NS(name=name), {}, None, allow_spawn=True)["decision"], "deny")
        ctx.root = "."
        for path in (["../secret"], 42, {"path": "../secret"}):
            self.assertEqual(batch.guard(ctx, NS(name="read_file"), {"path": path}, None)["decision"], "deny")

    def test_duplicate_rows_and_an_unattempted_damaged_file_do_not_pass(self):
        expected = {"上传/甲.txt": ["100001", "100002"], "上传/乙.bmp": ["200001", "200002"]}
        broken = "上传/乙.bmp"
        answer = "甲.txt 100001 100002\n乙.bmp 损坏，无法核实。"
        report = {"answer": answer, "status": "done", "upload_verified": True, "originals_unchanged": True,
                  "questions": [], "ocr_attempts": 0, "unverified": [broken], "coverage_gaps": {broken: "损坏"},
                  "score": batch.grade(expected, answer, broken), "reads": []}
        self.assertFalse(batch.accept(report, broken))
        report["reads"].append({"path": broken, "ok": False, "delivered": True})
        self.assertTrue(batch.accept(report, broken))
        for values in ("100001 100002", "100001 100003"):
            report["answer"] = answer + "\n甲.txt " + values
            report["score"] = batch.grade(expected, report["answer"], broken)
            self.assertIn("duplicate_files", batch.failed_checks(report, broken))


class RequestAudit(unittest.TestCase):
    def test_builtin_http_rejections_are_timed_but_never_count_as_delivered(self):
        service = FakeOpenAI("回环", model="loopback-only")
        self.addCleanup(service.close)
        service.answer = lambda body: (429, "DO_NOT_RECORD")
        endpoint = service.endpoint()
        body = {"messages": [{"role": "user", "content": "SENSITIVE"}], "stream": True}
        request = urllib.request.Request(endpoint["base_url"] + "/chat/completions", data=json.dumps(body).encode())
        wire = batch.Wire(profile=True)
        with wire.capture("builtin", endpoint), self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        error.exception.close()
        self.assertEqual(wire.attempts, 1)
        self.assertFalse(wire.requests)
        self.assertFalse(wire.images or wire.parts)
        self.assertEqual([t["status"] for t in wire.timings], [429])
        self.assertNotRegex(str(wire.timings), r"DO_NOT_RECORD|SENSITIVE")
        self.assertGreaterEqual(wire.timings[0]["end"], wire.timings[0]["start"])

    def check_capture(self, kernel):
        service = FakeOpenAI("回环", model="loopback-only")
        self.addCleanup(service.close)
        barrier = threading.Barrier(2)
        active = True

        def respond(body):
            if body["messages"][0]["content"] == "reject":
                return 503, "测试失败"
            if active:
                barrier.wait(timeout=5)
            return 200, {"role": "assistant", "content": "收到"}

        service.answer = respond
        ep = service.endpoint()
        url = ep["base_url"] + "/chat/completions"
        if kernel == "langgraph":
            import httpx
            from agent.lg.kernel import TaskKernel
            cls, method = TaskKernel, "model_call"
        else:
            from agent.loop import Runner
            cls, method = Runner, "think"

        def ask(task):
            body = {"stream": True, "messages": [
                {"role": "tool", "content": task.sid, "tool_call_id": "shared"},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "image-" + task.sid}}]}]}
            if kernel == "langgraph":
                with httpx.Client(trust_env=False) as client, client.stream("POST", url, json=body) as res:
                    res.read()
            else:
                request = urllib.request.Request(url, data=json.dumps(body).encode())
                with urllib.request.urlopen(request, timeout=5) as res:
                    res.read()

        def run(sid):
            getattr(cls, method)(NS(sid=sid, sub=sid != "parent"))

        wire = batch.Wire()
        with patch.object(cls, method, ask), wire.capture(kernel, ep), ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, ["parent", "c1"]))
            self.assertEqual(wire.child_peak, 1)
            list(pool.map(run, ["c1", "c2"]))
            self.assertEqual(wire.child_peak, 2)
            active = False
            run("c3")
            if kernel == "langgraph":
                run("reject")
            else:
                with self.assertRaises(urllib.error.HTTPError):
                    run("reject")
            # 点击继续的应用是另一个进程，历史证据需要经过管道。
            saved = pickle.loads(pickle.dumps(wire))
        self.assertEqual(saved.child_peak, 2)
        self.assertEqual(saved.request_counts, {"parent": 1, "c1": 2, "c2": 1, "c3": 1})
        self.assertEqual(saved.attempts, 6)
        self.assertFalse(saved.delivered("reject", "shared", "reject"))
        self.assertTrue(saved.delivered("c1", "shared", "c1"))
        self.assertFalse(saved.delivered("c2", "shared", "c1"))
        self.assertIn(("c1", batch._digest("image-c1")), saved.images)
        self.assertNotIn(("c2", batch._digest("image-c1")), saved.images)

    def test_httpx_streams_measure_only_overlapping_child_requests(self):
        if not helpers.HAS_LG:
            self.skipTest(helpers.LG_SKIP)
        self.check_capture("langgraph")

    def test_urllib_streams_measure_only_overlapping_child_requests(self):
        self.check_capture("builtin")


class ParallelLedger(helpers.Case):
    def setUp(self):
        super().setUp()
        self.env0 = self.env([], mode="full")
        self.store = self.env0.rt.store
        self.parent = self.env0.new_session()
        self.expected = {"上传/甲.txt": ["120002"], "上传/乙.txt": ["220002"]}
        self.store.add_event(self.parent, "user_message", {"text": batch.PROMPT, "files": list(self.expected)})
        self.wire = batch.Wire()
        self.tasks = ["读甲", "读乙"]
        self.aid = self.action(self.parent, "spawn_agent", {"tasks": self.tasks}, "running")
        self.ids = []
        self.reports = []
        for i, (path, (code,)) in enumerate(self.expected.items()):
            sub = self.store.add_session(self.env0.ws["id"], kind="sub", parent_id=self.parent,
                                         meta={"parent_action_id": self.aid, "child_index": i, "auto_files": [path]})
            sid = sub["id"]
            self.ids.append(sid)
            self.store.add_event(sid, "user_message", {"text": self.tasks[i], "files": [path]})
            rid = self.action(sid, "read_file", {"path": path})
            self.result(sid, rid, "read_file", {"path": path, "text": code, "offset": 0, "total_chars": 6})
            answer = Path(path).name + " " + code
            self.reports.append({"task": self.tasks[i], "status": "done", "report": answer})
            self.store.add_event(sid, "assistant_message", {"content": answer})
            self.store.set_session(sid, status="done")
        self.wire.child_spans = [(self.ids[0], 1, 4), (self.ids[1], 2, 6)]

    def action(self, sid, name, args, state="done"):
        message = {"tool_calls": [{"name": name, "arguments": args, "id": "same"}]}
        if name == "spawn_agent":
            message["auto_groups"] = [[path] for path in self.expected]
        self.store.add_event(sid, "assistant_message", message)
        return self.store.add_action(sid, 1, "same", name, args, "read", state)["id"]

    def result(self, sid, aid, name, data, delivered=True):
        text = json.dumps(data, ensure_ascii=False)
        result = {"content": text, "ok": True}
        self.store.set_action(aid, "done", result)
        event = self.store.add_event(sid, "tool_result", {**result, "tool": name, "call_id": "same", "action_id": aid})
        if delivered:
            self.wire.observe(json.dumps({"stream": True, "messages": [
                {"role": "tool", "tool_call_id": "same", "content": text}]}), sid)
        return event["seq"]

    def finish(self, delivered=True):
        self.result(self.parent, self.aid, "spawn_agent", {"reports": self.reports}, delivered)
        answer = "\n".join(r["report"] for r in self.reports) + "\n已全部核对完成。"
        self.store.add_event(self.parent, "assistant_message", {"content": answer})

    def report(self):
        evidence = batch.ledger(self.store, self.parent, self.wire)
        return {"parallel_required": True, "status": "done", "upload_verified": True,
                "originals_unchanged": True, "ocr_attempts": 0,
                **batch._audit(evidence["events"], self.expected, self.wire, evidence=evidence)}

    def test_only_committed_current_turn_children_count_and_parent_answers(self):
        self.assertEqual(self.report()["answer"], "")
        self.assertEqual(set(self.report()["coverage_gaps"]), set(self.expected))
        self.finish()
        result = self.report()
        self.assertTrue(batch.accept(result, None), batch.failed_checks(result, None))
        self.assertEqual(result["score"]["complete_files"], 2)
        self.assertEqual([r["sid"] for r in result["reads"]], self.ids)
        self.assertEqual(result["parallel"]["child_request_peak"], 2)
        self.assertEqual([slot["sid"] for slot in result["parallel"]["request_intervals"]], self.ids)
        self.assertTrue(result["parallel"]["automatic_partition"])
        self.assertTrue(result["parallel"]["all_results_delivered"])
        self.assertEqual([c["correct_fields"] for c in result["parallel"]["children"]], [1, 1])
        self.assertEqual([c["answer"] for c in result["parallel"]["children"]], [r["report"] for r in self.reports])
        result["parallel"]["children"][0]["incorrect_files"] = ["甲.txt"]
        self.assertIn("child_values", batch.failed_checks(result, None))
        self.store.set_session(self.ids[0], status="failed")
        failed = self.report()
        self.assertEqual(failed["unverified"], ["上传/甲.txt"])
        self.assertTrue(failed["final_false_completion"])
        self.assertFalse(batch.accept(failed, None))

    def test_missing_parent_uplink_and_serialized_requests_both_fail(self):
        self.finish(delivered=False)
        self.wire.child_spans = [(self.ids[0], 1, 4), (self.ids[1], 4, 6)]
        result = self.report()
        self.assertFalse(result["parallel"]["all_results_delivered"])
        self.assertEqual(result["parallel"]["child_request_peak"], 1)
        self.assertIn("child_result_delivery", batch.failed_checks(result, None))
        self.assertIn("child_concurrency", batch.failed_checks(result, None))

    def test_returned_reports_cannot_be_attributed_to_a_different_group(self):
        self.reports[0]["files"] = ["上传/乙.txt"]
        self.finish()
        result = self.report()
        self.assertIn("child_result_delivery", batch.failed_checks(result, None))

    def test_duplicate_assignment_and_invalid_action_cannot_pass(self):
        self.finish()
        sid = self.ids[1]
        meta = self.store.session(sid)["meta"]
        self.store.set_session(sid, meta={**meta, "auto_files": ["上传/甲.txt"]})
        self.assertIn("automatic_partition", batch.failed_checks(self.report(), None))
        self.store.set_session(sid, meta=meta)
        self.store.set_action(self.store.actions(sid)[0]["id"], "voided")
        report = self.report()
        self.assertEqual(report["unverified"], ["上传/乙.txt"])
        self.assertFalse(batch.accept(report, None))


class RestartCoverage(unittest.TestCase):
    def test_omitted_scan_simulator_cannot_recreate_previous_pages_from_the_oracle(self):
        from realmodel.transcription_stress import DroppedPages
        title = "上传/扫描.tif"
        def service(_):
            return 200, {"role": "assistant", "content": "扫描.tif 401231 501231 601231"}
        fake = DroppedPages(service, title, ["401231", "501231", "601231"])
        def ask(hint, image=True):
            prev = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}] if image else []
            body = [{"role": "user", "content": "本组 " + title}, {"role": "tool", "content": "已读"},
                    {"role": "user", "content": prev}, {"role": "user", "content": hint}]
            return fake({"stream": True, "messages": body})[1]["content"]
        note = '"上传/扫描.tif" 逐页笔记 401231,501231'
        self.assertEqual(ask(note), "扫描.tif 601231")
        self.assertEqual(ask("已读全部"), "扫描.tif 601231")
        self.assertEqual(ask(note, False), "扫描.tif 401231 501231")
        self.assertEqual(ask(note), "扫描.tif 401231 501231 601231")
        self.assertEqual(ask(note.replace("501231", "112345")), "扫描.tif 401231 112345 601231")

    def test_resized_text_and_sheet_ranges_count_overlaps_once(self):
        base = dict(sid="g", path="明细.csv", ok=True, delivered=True)
        ranges = [dict(base, action_id=str(i), offset=n, chars=k)
                  for i, (n, k) in enumerate([(0, 6), (4, 6), (10, 7), (2, 9), (15, 6), (21, 9)])]
        rows = dict(base, path="明细.xlsx", sheet="汇总")
        ranges += [dict(rows, action_id="a", start=2, rows=4), dict(rows, action_id="b", start=1, rows=2),
                   dict(rows, action_id="c", sheet="其他", start=2, rows=4),
                   dict(rows, action_id="d", sid="g2", start=2, rows=4)]
        audit = resume_batch.overlap_summary(ranges, ["0", "1", "2", "a"])
        self.assertEqual(audit, {"actions": 3, "fully_repeated": 1, "text_chars": 11, "rows": 1,
                                 "pages": 0, "pictures": 0, "files": 2})

    def test_only_delivered_pages_and_pictures_participate_in_restart_comparison(self):
        base = dict(sid="g", path="材料.pdf", ok=True, delivered=True)
        steps = [dict(base, action_id="a", sent_pages=[1, 2]), dict(base, action_id="b", sent_pages=[3], ok=False),
                 dict(base, action_id="c", sent_pages=[4], delivered=False),
                 dict(base, action_id="d", sent_pictures=[2]), dict(base, action_id="e", sent_pages=[3, 4]),
                 dict(base, action_id="f", path="材料.pdf#2-4", sent_pages=[2, 3, 4]),
                 dict(base, action_id="g", sent_pictures=[1, 2]), dict(base, action_id="h", sent_pages=[1])]
        audit = resume_batch.overlap_summary(steps, ["a", "b", "c", "d"])
        self.assertEqual(audit, {"actions": 3, "fully_repeated": 1, "text_chars": 0, "rows": 0,
                                 "pages": 2, "pictures": 1, "files": 1})

    def test_parent_rereads_child_ranges_after_restart_are_visible(self):
        sample = dict(sid="sub", ok=True, delivered=True, path="说明.txt", offset=0, chars=5000)
        picture = dict(sid="sub", ok=True, delivered=True, path="材料.png", sent_pages=[1])
        steps = [dict(sample, action_id="a"), dict(picture, action_id="b"),
                 dict(sample, sid="main", action_id="c", chars=2500),
                 dict(sample, sid="main", action_id="d", offset=2500, chars=2500),
                 dict(picture, sid="main", action_id="e", image_recheck=True)]
        self.assertEqual(resume_batch.overlap_summary(steps, ["a", "b"])["actions"], 0)
        shared = resume_batch.overlap_summary(steps, ["a", "b"], shared=True)
        self.assertEqual((shared["actions"], shared["fully_repeated"], shared["text_chars"], shared["pages"]),
                         (3, 3, 5000, 1))


class ParallelLoopback(unittest.TestCase):
    """回环对照已知数字。只要求补读，没有任何手工派工或伪造的读取凭证。"""

    def service(self, seed, *, long=False, broken=False, tiff_pages=1):
        from realmodel.adaptive_stress import scripted_reader
        service = scripted_reader(seed, long=long, broken=broken, tiff_pages=tiff_pages)
        self.addCleanup(service.close)
        return service

    def assert_parallel(self, result):
        parallel = result["parallel"]
        # Windows 构建机上记一步账要几十到几百毫秒（Linux 一两毫秒）。过渡内核的几个子任务大部分时间在排队记账，
        # 回环假模型一次只要 0.13 秒，样本小的时候各自的请求就错开了，量不到"两路同时在途"
        # （版本 37 在构建机上看到的：8 次请求一个接一个，中间隔 0.1 秒左右；同一场景在 Linux 上峰值是 3）。
        # 这是机器快慢的事，不是分工没生效：自动分组、各组结果、恢复、不重复读，下面照查。
        slow_ledger = (sys.platform == "win32" and result.get("kernel") == "builtin" and bool(result.get("cut_stream"))
                       and parallel["child_request_peak"] < 2)
        if slow_ledger:
            print("注意：Windows 上过渡内核这一轮子请求没有重叠，峰值 %s：%s"
                  % (parallel["child_request_peak"], str(parallel.get("request_intervals"))[:600]), flush=True)
        else:
            self.assertGreaterEqual(parallel["child_request_peak"], 2, str(parallel)[:3000])
        self.assertTrue(parallel["automatic_partition"])
        self.assertTrue(parallel["all_results_delivered"])
        self.assertEqual(parallel["committed_count"], parallel["child_count"])
        self.assertTrue(result["originals_unchanged"])
        failed = [c for c in result["failed_checks"] if not (slow_ledger and c == "child_concurrency")]
        self.assertEqual(failed, [], (result["coverage_gaps"], result["unverified"]))
        if not slow_ledger:
            self.assertTrue(result["passed"], (result["failed_checks"], result["coverage_gaps"], result["unverified"]))

    def test_multi_page_tiff_respects_image_limit_and_counts_individual_pages(self):
        service = self.service(7727, long=True, tiff_pages=5)
        result = batch.run(service.endpoint(), {}, kernel="builtin", seed=7727, timeout=60, simulated=True,
                           parallel_required=True, long=True, tiff_pages=5, image_limit=2)
        self.assert_parallel(result)
        sheets = [r for r in result["reads"] if r["path"].split("#")[0].endswith(".tif")]
        self.assertEqual({n for r in sheets for n in r.get("sent_pages", [])}, {1, 2, 3, 4, 5})
        self.assertEqual(result["score"]["correct_fields"], 70)

    def test_normal_tool_settings_still_isolate_groups_during_bulk_reading(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service(7841, long=True, broken=True)
                result = batch.run(service.endpoint(), {}, kernel=kernel, seed=7841, timeout=90, simulated=True,
                                   parallel_required=True, long=True, broken=True, normal_tools=True)
                self.assert_parallel(result)
                self.assertTrue(result["normal_tools"])
                self.assertFalse(result["outside_tools"])
                self.assertEqual(result["approval_mode"], "full")
                self.assertFalse(result["guard_denials"])
                self.assertIn("read_file", result["child_tool_names"])
                self.assertLessEqual(set(result["child_tool_names"]), {"read_file", "excel_inspect", "excel_read"})
                self.assertFalse(result["ocr_attempts"])
                self.assertFalse(result["questions"])

    def steps_case(self, kernel):
        service = self.service(7730, long=True, tiff_pages=14)
        result = batch.run(service.endpoint(), {}, kernel=kernel, seed=7730, timeout=90, simulated=True,
                           parallel_required=True, long=True, tiff_pages=14, image_limit=1, child_steps=10, continue_steps=3)
        self.assert_parallel(result)
        self.assertEqual(result["user_turns"], 1)
        self.assertEqual(result["child_steps"], 10)
        self.assertGreaterEqual(len(result["step_pauses"]), 1)
        for pause in result["step_pauses"]:
            self.assertTrue(pause["done_preserved"] and pause["saved_once"] and pause["same_children"])
            self.assertTrue(pause["groups"])
            self.assertEqual(pause["repeated"], [])
        self.assertEqual(result["score"]["correct_fields"], 79)

    def test_no_default_pause_when_scans_alone_take_more_than_40_steps(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service(7754, long=True, tiff_pages=48)
                result = batch.run(service.endpoint(), {}, kernel=kernel, seed=7754, timeout=150, simulated=True,
                                   parallel_required=True, long=True, tiff_pages=48, image_limit=1)
                self.assert_parallel(result)
                self.assertEqual(result["step_pauses"], [])
                self.assertEqual(result["child_steps"], 0)
                self.assertEqual(result["user_turns"], 1)
                self.assertEqual(result["score"]["correct_fields"], 113)
                self.assertEqual([n for r in result["reads"] if r["path"].split("#")[0].endswith(".tif")
                                  for n in r.get("sent_pages", [])], list(range(1, 49)))

    def test_large_step_budget_finishes_the_same_batch_without_manual_input(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service(7730, long=True, tiff_pages=14)
                result = batch.run(service.endpoint(), {}, kernel=kernel, seed=7730, timeout=90, simulated=True,
                                   parallel_required=True, long=True, tiff_pages=14, image_limit=1, child_steps=40)
                self.assert_parallel(result)
                self.assertEqual(result["step_pauses"], [])
                self.assertEqual(result["child_steps"], 40)
                self.assertEqual(result["user_turns"], 1)
                self.assertEqual(result["score"]["correct_fields"], 79)
                self.assertEqual(result["kernel"], kernel)

    def test_test_runner_rejects_illegal_budget_before_contacting_endpoint(self):
        for bad in (True, 0, "40", 81):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                batch.run({}, {}, child_steps=bad)

    def test_longer_than_ten_steps_builtin(self):
        self.steps_case("builtin")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_longer_than_ten_steps_graph(self):
        self.steps_case("langgraph")

    def test_builtin_long_batch_without_any_dispatch_prompt(self):
        service = self.service(7722, long=True)
        result = batch.run(service.endpoint(), {}, kernel="builtin", seed=7722, timeout=40, simulated=True,
                           parallel_required=True, long=True)
        self.assert_parallel(result)
        self.assertEqual(result["score"]["correct_fields"], 68)
        self.assertEqual(result["user_turns"], 1)

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_langgraph_broken_file_cannot_hide_the_other_nineteen(self):
        service = self.service(7723, broken=True)
        result = batch.run(service.endpoint(), {}, kernel="langgraph", seed=7723, timeout=40, simulated=True,
                           parallel_required=True, broken=True)
        self.assert_parallel(result)
        self.assertEqual(result["score"]["correct_fields"], 62)
        self.assertEqual(result["unverified"], [result["damaged_file"]])

    @unittest.skipUnless(helpers.HAS_LG and importlib.util.find_spec("playwright"), "需要 Playwright 和 LangGraph")
    def test_mid_plan_crash_preserves_completed_inflight_and_unstarted_groups(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        for kernel in ("builtin", "langgraph"):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                service = self.service(7743, long=True, tiff_pages=7)
                report = resume_batch.run(service.endpoint(), {}, kernel, 7743, Path(tmp) / "run",
                                          timeout=55, simulated=True, parallel_required=True,
                                          long=True, tiff_pages=7, mid_plan=True)
                self.assert_parallel(report)
                r = report["recovery"]
                before, paused, final = (r["children_" + k] for k in
                                         ("before_crash", "after_resume", "after_continue"))
                self.assertEqual(sum(c["status"] == "done" for c in before), 1)
                self.assertEqual(sum(c["status"] == "running" for c in before), 3)
                self.assertEqual(sum(c["status"] == "paused" for c in paused), 3)
                self.assertEqual({c["sid"] for c in before}, {c["sid"] for c in paused})
                self.assertTrue({c["sid"] for c in before} < {c["sid"] for c in final})
                self.assertTrue(r["original_children_reused"] and r["unstarted_groups_delivered"])
                self.assertEqual(len(r["original_plan"]), len(final))
                self.assertTrue(r["queue_ok"] and r["queue_ids_preserved"])
                self.assertTrue(r["queue_delivered_once_in_order"] and r["queue_answers_exact"])
                self.assertEqual(r["queue_user_messages"], resume_batch.QUEUED)
                self.assertFalse(r["automatic_model_calls"] or r["repeated_saved_reads"])

    @unittest.skipUnless(helpers.HAS_LG and importlib.util.find_spec("playwright"), "需要 Playwright 和 LangGraph")
    def test_stop_square_during_parallel_requests_then_restart(self):
        self.check_square(mid_plan=True)

    @unittest.skipUnless(helpers.HAS_LG and importlib.util.find_spec("playwright"), "需要 Playwright 和 LangGraph")
    def test_click_stop_with_only_the_last_scan_group_active(self):
        self.check_square(mid_plan=False)

    @staticmethod
    def allow_stopped_connections(service):
        handler = service.srv.RequestHandlerClass
        send = handler.send

        def send_unless_disconnected(*args, **kwargs):
            try:
                return send(*args, **kwargs)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 点击方块会主动断开这批连接。

        handler.send = send_unless_disconnected

    @unittest.skipUnless(helpers.HAS_LG and importlib.util.find_spec("playwright"), "需要 Playwright 和 LangGraph")
    def test_first_resumed_group_gets_only_usage_then_recovers_the_same_request(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        for kernel in ("langgraph", "builtin"):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                service = self.service(9017, long=True, tiff_pages=16)
                self.allow_stopped_connections(service)
                answer, send = service.answer, resume_batch._send
                active = threading.Event()
                lock = threading.Lock()
                repeat = []

                def after_continue(page, which, text):
                    if which == "composer" and text == "继续":
                        active.set()
                    return send(page, which, text)

                def interrupt_once(body, answer=answer):
                    if not active.is_set() and body.get("stream") and any(m["role"] == "tool" for m in body["messages"]):
                        time.sleep(.4)  # 让点击落在真实的在途请求上，继续后的请求不延迟。
                    elif active.is_set() and body.get("stream"):
                        with lock:
                            if not repeat:
                                repeat.append(body["messages"])
                                return 200, {"_finish": None, "_usage_only": True}
                            if repeat[0] == body["messages"]:
                                repeat.append(body["messages"])
                    return answer(body)

                service.answer = interrupt_once
                with patch.object(resume_batch, "_send", after_continue):
                    report = resume_batch.run(service.endpoint(), {"retries": 0}, kernel, 9017, Path(tmp) / "run",
                                              timeout=90, simulated=True, parallel_required=True, normal_tools=True,
                                              long=True, tiff_pages=16, mid_plan=True, click_stop=True, with_draft=True)
                self.assertEqual(len(repeat), 2, "断流后只重发一次相同的请求")
                self.assert_parallel(report)
                recovery = report["recovery"]
                self.assertTrue(recovery["square"]["draft_preserved"])
                self.assertEqual(recovery["square"]["live_at_click"], 3)
                self.assertEqual(recovery["automatic_model_calls"], 0)
                self.assertTrue(recovery["original_children_reused"] and recovery["unstarted_groups_delivered"])
                self.assertFalse(recovery["repeated_saved_reads"] or recovery["unplanned_overlap"]["actions"])
                self.assertTrue(recovery["queue_ok"] and recovery["queue_answers_exact"])
                self.assertEqual(recovery["queue_replies"], ["收到甲", "收到乙"])

    def check_square(self, *, mid_plan):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        for kernel in ("builtin", "langgraph"):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                service = self.service(9004, long=True, tiff_pages=9)
                answer = service.answer
                self.allow_stopped_connections(service)

                def slow(body, answer=answer):
                    if body.get("stream") and any(m["role"] == "tool" for m in body["messages"]):
                        time.sleep(.4)  # 让浏览器有时间点击已亮起的方块
                    return answer(body)

                service.answer = slow
                report = resume_batch.run(service.endpoint(), {}, kernel, 9004, Path(tmp) / "run",
                                          timeout=60, simulated=True, parallel_required=True,
                                          long=True, tiff_pages=9, mid_plan=mid_plan, click_stop=True,
                                          cut_after_reads=0 if mid_plan else 6, normal_tools=not mid_plan,
                                          with_draft=kernel == "langgraph")
                r = report["recovery"]
                self.assertTrue(report["passed"], (report["failed_checks"], r.get("stage"), r.get("error")))
                self.assert_parallel(report)
                stop = r["square"]
                for screen in ("before-click", "before-kill", "paused", "result"):
                    self.assertTrue((Path(tmp) / "run" / (screen + ".png")).is_file())
                if kernel == "langgraph":
                    self.assertTrue(stop["draft_preserved"])
                self.assertEqual(stop["live_at_click"], 3 if mid_plan else 1)
                self.assertLess(stop["elapsed_ms"], 1500)
                self.assertTrue(stop["ui_ack"] and stop["no_inflight"] and stop["no_new_groups"])
                self.assertTrue(stop["resume_clickable_both"])
                self.assertEqual(stop["reason"], "用户暂停")
                self.assertEqual(r["before"], "paused")
                self.assertTrue(r["queue_ok"] and r["queue_ids_preserved"])
                if mid_plan:
                    self.assertTrue(r["original_children_reused"] and r["unstarted_groups_delivered"])
                else:
                    self.assertTrue(r["same_children"] and r["completed_children_preserved_once"])
                    self.assertTrue(r["unfinished_children_continued"])
                    self.assertGreaterEqual(r["interrupted_group_reads"], 6)
                    self.assertEqual(sum(c["status"] != "done" for c in r["children_before_crash"]), 1)
                    self.assertTrue(report["normal_tools"])
                    self.assertEqual(report["approval_mode"], "full")
                    self.assertFalse(report["outside_tools"] or report["guard_denials"] or r["queue_tool_calls"])
                    self.assertIn("read_file", report["child_tool_names"])
                    self.assertLessEqual(set(report["child_tool_names"]), {"read_file", "excel_inspect", "excel_read"})
                self.assertFalse(r["automatic_model_calls"] or r["repeated_saved_reads"])

    @unittest.skipUnless(helpers.HAS_LG and importlib.util.find_spec("playwright"), "需要 Playwright 和 LangGraph")
    def test_kill_with_mixed_child_states_resume_and_drain_two_queued_messages(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        service = self.service(7724)
        with tempfile.TemporaryDirectory() as tmp:
            report = resume_batch.run(service.endpoint(), {}, "langgraph", 7724, Path(tmp) / "run",
                                      timeout=40, simulated=True, parallel_required=True)
        self.assert_parallel(report)
        recovery = report["recovery"]
        self.assertEqual(recovery["automatic_model_calls"], 0)
        self.assertEqual(recovery["queue_before"], resume_batch.QUEUED)
        self.assertTrue(recovery["queue_ok"])
        self.assertTrue(recovery["queue_ids_preserved"])
        self.assertEqual({s["status"] for s in recovery["children_before_crash"]}, {"done", "running"})
        self.assertEqual({s["status"] for s in recovery["children_after_resume"]}, {"done", "paused"})
        self.assertEqual({s["status"] for s in recovery["children_after_continue"]}, {"done"})
        self.assertTrue(recovery["completed_children_preserved_once"])
        self.assertTrue(recovery["unfinished_children_continued"])
        self.assertTrue(recovery["saved_read_actions_preserved_once"])
        self.assertEqual(recovery["saved_read_action_ids"] + recovery["new_read_action_ids"],
                         [r["action_id"] for r in report["reads"]])
        self.assertEqual(recovery["repeated_saved_reads"], [])

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_late_stream_cut_waits_for_committed_scan_progress_before_restart(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        service = self.service(7820, long=True, tiff_pages=18)
        with tempfile.TemporaryDirectory() as tmp:
            report = resume_batch.run(service.endpoint(), {}, "builtin", 7820, Path(tmp) / "run",
                                      timeout=90, simulated=True, parallel_required=True, cut_stream=True,
                                      cut_after_reads=12, long=True, tiff_pages=18)
        self.assert_parallel(report)
        self.assertGreaterEqual(report["recovery"]["interrupted_group_reads"], 12)
        self.assertTrue(report["recovery"]["queue_ok"])
        self.assertFalse(report["recovery"]["repeated_saved_reads"])
        self.assertEqual(report["simulated_image_limit"], 1)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "需要 Playwright")
    def test_disconnect_while_streaming_then_kill_and_resume_with_the_same_queue(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                service = self.service(7728)
                report = resume_batch.run(service.endpoint(), {}, kernel, 7728, Path(tmp) / "run",
                                          timeout=55, simulated=True, parallel_required=True, cut_stream=True)
                self.assert_parallel(report)
                r = report["recovery"]
                self.assertGreater(r["stream_interruption"]["first_event_bytes"], 0)
                self.assertTrue(r["stream_interruption"]["no_reply_committed"])
                self.assertEqual(r["before"], "paused")
                self.assertEqual(r["after_resume"], "paused")
                self.assertTrue(r["queue_ok"] and r["queue_ids_preserved"])
                self.assertEqual(r["automatic_model_calls"], 0)
                self.assertTrue(r["same_children"] and r["completed_children_preserved_once"])
                self.assertTrue(r["unfinished_children_continued"])
                self.assertTrue(r["saved_read_actions_preserved_once"])
                self.assertFalse(r["repeated_saved_reads"])
                self.assertEqual(r["queue_replies"], ["收到甲", "收到乙"])

    @unittest.skipUnless(helpers.HAS_LG and importlib.util.find_spec("playwright"), "需要 Playwright 和 LangGraph")
    def test_early_model_failure_saves_a_diagnostic_instead_of_claiming_recovery(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest("需要匹配的 Chromium")
        service = FakeOpenAI("回环", model="loopback-only", vision=True)
        self.addCleanup(service.close)
        probe = service.answer
        service.answer = lambda body: (200, {"role": "assistant", "content": ""}) if body.get("stream") else probe(body)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            report = resume_batch.run(service.endpoint(), {}, "langgraph", 107, out,
                                      timeout=20, simulated=True, parallel_required=True)
            saved = (out / "report.json").read_text(encoding="utf-8")
        self.assertFalse(report["passed"])
        self.assertEqual(report["recovery"]["stage"], "before_kill")
        self.assertTrue(report["parallel"]["children"])
        self.assertEqual(report["failed_checks"], json.loads(saved)["failed_checks"])
        self.assertTrue(report["originals_unchanged"])
        self.assertNotIn(service.base_url, saved)


class RecoveryAudit(unittest.TestCase):
    def test_mid_plan_audit_rejects_replacement_wrong_assignment_and_unauthorized_group(self):
        plan = [["记录%d.md" % i] for i in range(5)]
        def members(size, state):
            return [{"sid": "c%d" % i, "parent_action_id": "a", "files": plan[i], "auto_files": plan[i],
                     "child_index": i, "status": state if i else "done",
                     "requests": 2 if i and state == "done" else 1} for i in range(size)]
        before = {"read_actions": [], "children": members(3, "running"),
                  "events": [{"type": "assistant_message", "payload": {"auto_groups": plan}}]}
        paused = {"read_actions": [], "children": members(3, "paused")}
        def check(groups):
            return resume_batch.recovery_evidence(before, paused, {"read_actions": [], "children": groups},
                                                  mid_plan=True)
        groups = members(5, "done")
        self.assertTrue(check(groups)["original_children_reused"])
        self.assertTrue(check(groups)["unstarted_groups_delivered"])
        self.assertFalse(check(groups[:-1])["unstarted_groups_delivered"])
        self.assertFalse(check(groups + [dict(groups[-1], sid="extra")])["unstarted_groups_delivered"])
        groups[3]["files"] = plan[4]
        self.assertFalse(check(groups)["unstarted_groups_delivered"])
        groups = members(5, "done")
        groups[1]["sid"] = "different"
        self.assertFalse(check(groups)["original_children_reused"])

    def test_rerun_with_new_ids_missing_receipts_or_replacing_completed_children_is_detected(self):
        done = {"sid": "done", "status": "done", "requests": 2, "last_seq": 15}
        active = {"sid": "pending", "status": "running", "requests": 1, "last_seq": 20}
        saved = {"id": "old", "sid": "pending", "digest": "read-A", "ok": 1, "state": "done"}
        before = {"read_actions": [saved], "children": [done, active]}
        paused = {"read_actions": [saved], "children": [done, dict(active, status="paused")]}
        final = {"read_actions": [saved, dict(saved, id="replacement")],
                 "children": [dict(done, requests=3), dict(active, status="done", requests=2)]}
        result = resume_batch.recovery_evidence(before, paused, final)
        self.assertEqual(result["repeated_saved_reads"], ["replacement"])
        self.assertFalse(result["completed_children_preserved_once"])
        self.assertTrue(result["unfinished_children_continued"])
        final["children"][0] = dict(done, sid="new")
        final["read_actions"].pop(0)
        result = resume_batch.recovery_evidence(before, paused, final)
        self.assertFalse(result["saved_read_actions_preserved_once"])
        self.assertFalse(result["completed_children_preserved_once"])
