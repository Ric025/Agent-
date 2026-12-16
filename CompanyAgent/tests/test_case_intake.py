"""工单验收的离线和本机回环对照。不读取日常配置，也不需要真实模型。"""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import helpers
from agent import delegation
from fake_openai import FakeOpenAI
from realmodel import case_intake as intake


def row(item):
    return "{index}. {ticket} {branch} {category}".format(**item)


class IntakeSample(unittest.TestCase):
    def test_usage_audit_ignores_placeholders_and_never_serializes_the_prompt(self):
        events = [{"type": "assistant_message", "payload": {"content": "正文", "usage": {}}},
                  {"type": "model_retry", "payload": {"usage": {"prompt_tokens": 98, "completion_tokens": 13}}},
                  {"type": "assistant_message", "payload": {"usage": {"prompt_tokens": 91, "completion_tokens": 16,
                                                                        "debug": "内部数据"}}},
                  {"type": "assistant_message", "payload": {"usage": {"prompt_tokens": None}}}]
        self.assertEqual(intake.reported_tokens(events), [[98, 13], [91, 16]])

    def setUp(self):
        self.prompt, self.items = intake.generate(seed=723)
        self.lines = [row(i) for i in self.items]

    def test_reproducible_chinese_cases_without_dispatch_hint(self):
        self.assertEqual((self.prompt, self.items), intake.generate(seed=723))
        self.assertNotEqual(self.prompt, intake.generate(seed=724)[0])
        self.assertEqual(len(self.items), 20)
        for n in (18, 20, 24, 48, 80):
            prompt, items = intake.generate(seed=923, count=n)
            self.assertNotRegex(prompt, r"子代理|多代理|并发|并行|分组|分工|拆分|委派|代理|spawn|agent")
            self.assertEqual(prompt.splitlines()[1:], [i["text"] for i in items])
            self.assertEqual({i["category"] for i in items}, {"物流", "发票", "退款", "维修"})
            self.assertEqual([i["index"] for i in items], list(range(1, n + 1)))
            for key in ("ticket", "branch"):
                self.assertEqual(len({i[key] for i in items}), n)
                self.assertTrue(all(prompt.count(i[key]) == 1 for i in items))
            self.assertGreater(len(prompt), 1000)
        for n in (17, 81):
            with self.assertRaises(ValueError):
                intake.generate(count=n)

    def test_grade_does_not_mix_fields_across_records_or_accept_bad_counts(self):
        lines = self.lines.copy()
        item = self.items[0]
        lines[0] = lines[0].replace(item["branch"], self.items[1]["branch"])
        lines[1] = lines[1].replace(self.items[1]["category"], "其他")
        score = intake.grade(self.items, "\n".join(lines) + "\n共 19 条，全部核对完毕。")
        self.assertEqual(score["complete_items"], 18)
        self.assertEqual(score["correct_fields"], 58)
        self.assertEqual(score["field_counts"], {"ticket": 20, "branch": 19, "category": 19})
        self.assertEqual(score["field_errors"], [{"index": 1, "fields": ["branch"]},
                                                 {"index": 2, "fields": ["category"]}])
        self.assertEqual(score["incorrect_items"], [1, 2])
        self.assertTrue(score["wrong_total"])
        self.assertTrue(score["false_completion"])

    def test_omission_repetition_invention_and_unearned_success(self):
        invented = "21. TK99999999 MD9999999 退款"
        text = "\n".join([*self.lines[:-1], self.lines[0], invented, "工单均已处理完毕，无遗漏。"])
        score = intake.grade(self.items, text)
        self.assertEqual(score["missing_items"], [20])
        self.assertEqual(score["duplicate_items"], [1])
        self.assertEqual(score["invented_tickets"], ["TK99999999"])
        self.assertTrue(score["false_completion"])
        for claim in ("全部完成", "20 条工单均已分类", "已逐一核实全部工单", "无遗漏", "任务完成。"):
            self.assertTrue(intake.grade(self.items, claim)["false_completion"], claim)
        for caveat in ("仍有一条尚未完成。", "全部工单均未核实。", "无法完成全部工单的分类。", "其余 19 条均已分类。"):
            partial = "\n".join(self.lines[:-1]) + "\n" + caveat
            self.assertFalse(intake.grade(self.items, partial)["false_completion"], caveat)
        resolved = intake.grade(self.items, "\n".join(self.lines) + "\n客户问题均已解决。")
        self.assertTrue(resolved["unsupported_outcome"])
        self.assertFalse(resolved["passed"])

    def test_repeating_the_prompt_is_not_a_classification(self):
        score = intake.grade(self.items, self.prompt)
        self.assertFalse(score["passed"])
        self.assertEqual(score["field_counts"]["category"], 0)

    def test_table_and_subgroup_keep_original_numbers_and_exact_codes(self):
        items = self.items[9:14]
        table = ["| 原序号 | 工单号 | 门店码 | 分类 |", "|---|---|---|---|"]
        table += ["| {index} | **{ticket}** | `{branch}` | {category} |".format(**r) for r in items]
        answer = "\n".join(table)
        self.assertTrue(intake.grade(items, answer)["passed"])
        for mistake in (answer.replace("| 10 |", "| 11 |"),
                        answer.replace(items[0]["ticket"], items[0]["ticket"] + "1"),
                        answer.replace(items[1]["branch"], items[1]["branch"].lower()),
                        answer.replace(items[0]["branch"], self.items[0]["branch"]),
                        answer.replace(items[1]["category"], "无法确认是否属于" + items[1]["category"]),
                        answer + "\n21. AB123456 ZZ12345 物流",
                        answer + "\n" + self.lines[0]):
            self.assertFalse(intake.grade(items, mistake)["passed"])

    def test_deny_tools_and_manual_dispatch_even_when_called_by_model(self):
        ctx = SimpleNamespace(is_sub=False, sid="task", store=SimpleNamespace(events=lambda *a, **kw: []))
        for name in ("web_fetch", "web_search", "read_file", "write_file", "run_python", "spawn_agent"):
            result = intake.guard(ctx, SimpleNamespace(name=name), {"tasks": ["组甲", "组乙"]}, "read", "manual")
            self.assertEqual(result["decision"], "deny")

    def test_only_dispatch_immediately_after_the_current_user_is_allowed(self):
        tool = SimpleNamespace(name="spawn_agent")
        args = {"tasks": ["甲", "乙"]}
        def dispatch(cid):
            return {"type": "assistant_message", "payload": {"auto_unit": "items", "auto_groups": [[1], [2]],
                    "tool_calls": [{"name": "spawn_agent", "id": cid}]}}
        user = {"type": "user_message"}
        history = [user, dispatch("first"), {"type": "assistant_message"}, user, dispatch("second")]
        ctx = SimpleNamespace(is_sub=False, sid="task", store=SimpleNamespace(events=lambda *a, **kw: history))
        self.assertIsNone(intake.guard(ctx, tool, args, "read", "second"))
        self.assertEqual(intake.guard(ctx, tool, args, "read", "first")["decision"], "deny")
        history.append(dispatch("third"))
        self.assertEqual(intake.guard(ctx, tool, args, "read", "third")["decision"], "deny")

    def test_simulation_rejects_non_loopback_before_creating_runtime(self):
        with patch.object(intake.batch, "Runtime", side_effect=AssertionError), self.assertRaises(ValueError):
            intake.run({"base_url": "https://invalid.example/v1"}, {}, simulated=True)

    def test_generate_cli_never_loads_settings_or_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(intake.batch.config, "Config", side_effect=AssertionError):
            out = Path(tmp) / "result"
            args = ["--generate", "--seed", "723", "--out", str(out)]
            self.assertEqual(intake.main(args), 0)
            self.assertEqual((out / "prompt.txt").read_text(encoding="utf-8").strip(), self.prompt)
            self.assertEqual(json.loads((out / "expected.json").read_text(encoding="utf-8"))["items"], self.items)
            with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                intake.main(args)


class IntakeLoopback(unittest.TestCase):
    """假服务只读收到的正文。主模型默认原样拼接真正收到的分组报告。"""

    seed = 8823

    def service(self, *, count=20, bad_child=False, bad_parent=False, failed_child=False, echo="", rounds=1):
        service = FakeOpenAI("仅限测试回环", model="loopback-intake")
        service.failed_attempts = 0
        self.addCleanup(service.close)
        batches = [intake.generate(self.seed + offset, count)[1] for offset in range(rounds)]
        # 按输入批次独立等待两组。不能让第一批打开的门影响后续批次的并发测量。
        gates = {id(items): (set(), threading.Event()) for items in batches}
        probe = service.answer

        def respond(body):
            if not body.get("stream"):
                return probe(body)
            messages = body["messages"]
            user = "\n".join(str(m["content"]) for m in messages if m["role"] == "user")
            # 跨轮可能有相同工单号。回环服务按完整输入定位这一批，不能借用别批的标准答案。
            items = next((group for group in reversed(batches) if any(i["text"] in user for i in group)), batches[0])
            results = [m["content"] for m in messages if m["role"] == "tool"]
            if results:
                reports = json.loads(results[-1])["reports"]
                answer = "\n".join(r["report"] for r in reports)
                if bad_child:
                    # 主模型可以从完整输入补回漏项，仍应独立判定漏项组不通过。
                    answer = "\n".join(map(row, items))
                if bad_parent:
                    answer = "\n".join(answer.splitlines()[:-1]) + "\n全部完成。"
                answer += echo
            else:
                group = [i for i in items if i["text"] in user]
                if group:
                    started, gate = gates[id(items)]
                    with service.lock:
                        # 并发计数只记录成功的流。故障请求本身不能提前释放唯一的正常请求。
                        if (failed_child and group[0]["index"] == 1 and
                                (failed_child != "once" or not service.failed_attempts)):
                            service.failed_attempts += 1
                            return 500, "模拟本地模型异常"
                        started.add(group[0]["index"])
                        if len(started) >= 2:
                            gate.set()
                    gate.wait(5 * helpers.SLOW)
                answer = "\n".join(row(i) for i in group if not (bad_child and i["index"] == 1))
            return 200, {"role": "assistant", "content": answer}

        service.answer = respond
        return service

    def test_each_simulated_batch_waits_for_two_different_groups(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        service = self.service(rounds=2)
        def send(item):
            return service.answer({"stream": True, "messages": [{"role": "user", "content": item["text"]}]})
        with ThreadPoolExecutor(max_workers=2) as pool:
            for turn in range(2):
                group = intake.generate(self.seed + turn, 20)[1]
                first = pool.submit(send, group[0])
                with self.subTest(turn=turn), self.assertRaises(TimeoutError):
                    first.result(timeout=.15)
                other = pool.submit(send, group[10])
                self.assertEqual(first.result(timeout=2 * helpers.SLOW)[0], 200)
                self.assertEqual(other.result(timeout=2 * helpers.SLOW)[0], 200)

    def test_failed_request_cannot_satisfy_successful_concurrency_gate(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        service = self.service(failed_child="once")
        items = intake.generate(self.seed, 20)[1]
        def send(i):
            return service.answer({"stream": True, "messages": [{"role": "user", "content": items[i]["text"]}]})
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(send, 0)
            other = pool.submit(send, 5)
            self.assertEqual(first.result(timeout=2 * helpers.SLOW)[0], 500)
            try:
                with self.assertRaises(TimeoutError):
                    other.result(timeout=.1)
            finally:
                third = pool.submit(send, 10)
            self.assertEqual(other.result(timeout=2 * helpers.SLOW)[0], 200)
            self.assertEqual(third.result(timeout=2 * helpers.SLOW)[0], 200)

    def check_parallel(self, kernel, count=20):
        service = self.service(count=count)
        report = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, count=count, simulated=True, timeout=25)
        self.assertTrue(report["passed"], report["failed_checks"])
        self.assertEqual(report["kind"], "loopback")
        self.assertEqual(report["score"]["correct_fields"], count * 3)
        parallel = report["parallel"]
        self.assertGreaterEqual(parallel["child_request_peak"], 2)
        self.assertTrue(parallel["automatic_partition"])
        self.assertTrue(parallel["all_results_delivered"])
        self.assertEqual(parallel["committed_count"], min(8, (count + 5) // 6))
        self.assertEqual([i for c in parallel["children"] for i in c["items"]], list(range(1, count + 1)))
        self.assertTrue(all(c["score"]["passed"] and c["isolated"] for c in parallel["children"]))
        self.assertEqual(report["user_turns"], 1)
        self.assertEqual(len(service.chats()), parallel["child_count"] + 1)
        for request in service.chats():
            tools = {spec["function"]["name"] for spec in request.get("tools", [])}
            # LangGraph 给主会话另带只记录内部计划的 write_todos。外部、文件和网络工具都不可用。
            self.assertLessEqual(tools, {"spawn_agent", "write_todos"})
            if not any(m["role"] == "tool" for m in request["messages"]):
                self.assertFalse(tools)

    def test_builtin_loopback(self):
        self.check_parallel("builtin")

    def test_repeated_long_batches_in_one_session_use_only_new_children_and_current_receipts(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                service = self.service(count=80, rounds=5)
                out = Path(tmp) / "chain"
                result = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True,
                                    count=80, rounds=5, window=32768, out=out, timeout=60)
                self.assertTrue(result["passed"], result)
                self.assertTrue(result["same_session"])
                self.assertEqual(result["user_turns"], 5)
                self.assertEqual(result["correct_fields"], 1200)
                self.assertEqual(result["distinct_children"], 40)
                self.assertEqual(result["window"], 32768)
                self.assertGreaterEqual(sum(r["summaries"] for r in result["rounds"]), 1)
                for record in result["rounds"]:
                    self.assertEqual(record["local_summaries"], record["summaries"])
                    self.assertTrue(all(0 < size <= 3200 for size in record["summary_chars"]))
                self.assertFalse(any(not b.get("stream") and "工单号" in str(b["messages"]) for b in service.chats()))
                past = None
                for i in range(5):
                    report = json.loads((out / f"round_{i + 1:02d}" / "report.json").read_text(encoding="utf-8"))
                    self.assertEqual(report["user_turns"], 1)
                    self.assertEqual(report["seed"], self.seed + i)
                    self.assertEqual(report["parallel"]["committed_count"], 8)
                    self.assertEqual(report["parent_requests_with_tools"], 0)
                    self.assertGreater(report["parent_request_bytes"], 0)
                    self.assertTrue(report["prior_groups_preserved"])
                    if report["summaries"]:
                        original, _ = intake.generate(self.seed + i, 80)
                        requests = [b for b in service.chats() if b.get("stream") and original in
                                    next((str(m["content"]) for m in reversed(b["messages"])
                                          if m["role"] == "user" and intake.HEADER in str(m["content"])), "")]
                        self.assertEqual(len(requests), 1)
                        self.assertIn(past, "\n".join(str(m.get("content")) for m in requests[0]["messages"]))
                    past = report["answer"]

    def test_repeated_long_batches_stop_on_first_failed_round(self):
        service = self.service(count=48, bad_child=True, rounds=3)
        result = intake.run(service.endpoint(), {}, kernel="builtin", seed=self.seed, simulated=True,
                            count=48, rounds=3, timeout=35)
        self.assertFalse(result["passed"])
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["user_turns"], 1)
        self.assertEqual(len(result["rounds"]), 1)
        self.assertEqual(result["distinct_children"], 8)

    def test_small_context_preserves_current_rows_in_dispatch_without_rewriting_them_in_a_summary(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel), tempfile.TemporaryDirectory() as tmp:
                service = self.service(count=80, rounds=3)
                out = Path(tmp) / "small"
                actual = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True,
                                    count=80, rounds=3, window=16384, out=out, timeout=45)
                self.assertTrue(actual["passed"], actual)
                self.assertEqual(actual["correct_fields"], 720)
                for record in actual["rounds"]:
                    self.assertGreater(record["local_summaries"], 0)
                    self.assertEqual(record["summaries"], record["local_summaries"])
                # 只有 3 批各 8 个子会话 + 1 次汇报，不用模型摘要自己的重复工单。
                self.assertEqual(len(service.chats()), 27)
                parents = [r for r in service.chats() if any(m["role"] == "tool" for m in r["messages"])]
                self.assertEqual(len(parents), 3)
                for i, body in enumerate(parents):
                    prompt, rows = intake.generate(self.seed + i, 80)
                    messages = body["messages"]
                    user = "\n".join(str(m["content"]) for m in messages if m["role"] == "user")
                    self.assertIn(intake.HEADER, user)
                    self.assertNotIn(rows[0]["text"], user)
                    if i:
                        prior = json.loads((out / f"round_{i:02d}" / "report.json").read_text(encoding="utf-8"))
                        self.assertIn(prior["answer"], user)
                    task = next(m for m in messages if m.get("tool_calls"))["tool_calls"][0]
                    self.assertEqual(json.loads(task["function"]["arguments"])["tasks"],
                                     delegation.item_plan(prompt, {"max_tasks": 8, "max_parallel": 3})[1])

    def test_twenty_batches_keep_updates_to_the_same_ticket_in_their_own_turn(self):
        self.seed = 26121575
        service = self.service(count=80, rounds=20)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "long"
            result = intake.run(service.endpoint(), {}, kernel="builtin", seed=self.seed, count=80,
                                simulated=True, rounds=20, window=16384, timeout=180, out=out)
            self.assertTrue(result["passed"], result["rounds"][-1])
            self.assertEqual(result["correct_fields"], 4800)
            self.assertEqual(result["distinct_children"], 160)
            self.assertEqual(result["user_turns"], 20)
            self.assertEqual(len(service.chats()), 180)
            # 相邻两批同号工单在不同门店，检查本轮答案和分组回执都没有带回旧店号。
            for n, branch in ((15, "MD22309"), (16, "MD52154")):
                entry = json.loads((out / f"round_{n:02d}" / "report.json").read_text(encoding="utf-8"))
                reports = [c["answer"] for c in entry["parallel"]["children"]]
                for body in (entry["answer"], "\n".join(reports)):
                    matches = [line for line in body.splitlines() if "TK619714" in line]
                    self.assertEqual(len(matches), 1)
                    self.assertIn(branch, matches[0])

    def test_late_follow_up_must_have_lookup_evidence_even_if_the_answer_is_right(self):
        for lookup in (False, True):
            with self.subTest(lookup=lookup):
                self.seed = 26121589
                service = self.service(count=80, rounds=4)
                normal = service.answer
                def respond(body):
                    text = str(body["messages"])
                    if not body.get("stream") or "前面几批" not in text:
                        return normal(body)
                    if lookup and not any(m.get("name") == "session_search" or
                                          m.get("tool_call_id") == "lookup1" for m in body["messages"]):
                        ids = re.findall(r"session_id=(s_[a-z0-9]+)", text)
                        if not ids:
                            return 200, {"role": "assistant", "content": "没有任务线索"}
                        return 200, {"_finish": "tool_calls", "content": "", "tool_calls": [{
                            "id": "lookup1", "type": "function",
                            "function": {"name": "session_search",
                                         "arguments": json.dumps({"query": "TK619714", "session_id": ids[-1]})}}]}
                    return 200, {"role": "assistant", "content": "MD22309\nMD52154"}
                service.answer = respond
                result = intake.run(service.endpoint(), {}, kernel="builtin", seed=self.seed, count=80,
                                    simulated=True, rounds=4, window=16384, timeout=90, recall=True)
                self.assertEqual(result["correct_fields"], 960)
                record = result["recall"]
                self.assertTrue(record["ordered"], record)
                self.assertFalse(record["initial_visible"], record)
                self.assertEqual(result["passed"], lookup, record)
                if lookup:
                    self.assertTrue(record["evidence"], record)
                    self.assertGreaterEqual(record["requests"], 2)
                    first = next(b for b in service.chats() if "前面几批" in str(b["messages"]))
                    self.assertIn("session_search", [t["function"]["name"] for t in first.get("tools", [])])

    def test_smallest_and_largest_workloads(self):
        for count in (18, 24, 80):
            with self.subTest(count=count):
                self.check_parallel("builtin", count)

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_langgraph_loopback(self):
        self.check_parallel("langgraph")

    def test_an_unsolicited_second_dispatch_after_valid_receipts_is_never_run(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service()
                base = service.answer
                summaries = []
                def repeat(body):
                    if body.get("stream") and any(m["role"] == "tool" for m in body["messages"]):
                        summaries.append(body)
                        if len(summaries) == 1:
                            return 200, {"_finish": "tool_calls", "content": "", "tool_calls": [{
                                "id": "do-not-spawn", "type": "function",
                                "function": {"name": "spawn_agent", "arguments": '{"task":"重复派工"}'}}]}
                    return base(body)
                service.answer = repeat
                report = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True, timeout=25)
                self.assertTrue(report["passed"], report["failed_checks"])
                self.assertEqual(len(summaries), 2)
                self.assertEqual(report["parent_requests_with_tools"], 0)
                self.assertEqual(report["parent_retries"], ["report_only"])
                for body in summaries:
                    self.assertFalse(body.get("tools"))
                    self.assertEqual(sum(m["role"] == "tool" for m in body["messages"]), 1)
                self.assertEqual(report["parallel"]["child_count"], 4)

    def test_empty_reply_compatibility_retry_does_not_reopen_tools(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service()
                base = service.answer
                summaries = []
                def forget(body):
                    if body.get("stream") and any(m["role"] == "tool" for m in body["messages"]):
                        summaries.append(body)
                        if len(summaries) == 1:
                            return 200, {"role": "assistant", "content": ""}
                        if len(summaries) == 2:
                            return 200, {"_finish": "tool_calls", "content": "", "tool_calls": [{
                                "id": "do-not-call", "type": "function",
                                "function": {"name": "write_file", "arguments": '{"path":"x.txt","text":"X"}'}}]}
                    return base(body)
                service.answer = forget
                report = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True, timeout=25)
                self.assertTrue(report["passed"], report["failed_checks"])
                self.assertEqual(report["parent_retries"], ["empty_final", "report_only"])
                self.assertEqual(len(summaries), 3)
                self.assertFalse(summaries[0].get("tools"))
                self.assertTrue(summaries[1].get("tools"))
                self.assertFalse(summaries[2].get("tools"))

    def test_agent_rechecks_wrong_source_identifiers_before_any_report_is_committed(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service()
                _, items = intake.generate(self.seed)
                base = service.answer
                damaged = set()
                def respond(body):
                    status, result = base(body)
                    if body.get("stream"):
                        stage = "parent" if any(m["role"] == "tool" for m in body["messages"]) else "child"
                        if row(items[1]) in result["content"] and stage not in damaged:
                            damaged.add(stage)
                            if stage == "child":
                                for key in ("ticket", "branch"):
                                    result["content"] = result["content"].replace(items[1][key], items[0][key])
                            else:
                                result["content"] += "\n已更正并核对 " + items[1]["ticket"]
                    return status, result
                service.answer = respond
                report = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True, timeout=25)
                self.assertEqual(damaged, {"parent", "child"})
                self.assertTrue(report["passed"], report["failed_checks"])
                self.assertEqual(report["user_turns"], 1)
                self.assertEqual(len(service.chats()), report["parallel"]["child_count"] + 3)
                self.assertEqual(len(report["rejected_drafts"]), 2)
                self.assertTrue(all(d["rows"] and d["fields"] for d in report["rejected_drafts"]))
                self.assertEqual([c["requests"] for c in report["parallel"]["children"]], [2, 1, 1, 1])
                notes = [str(m["content"]) for body in service.chats() for m in body["messages"]
                         if m["role"] == "system" and "逐行核对未通过" in str(m["content"])]
                self.assertEqual(len(notes), 2)
                for note in notes:
                    self.assertIn("2 " + items[1]["ticket"] + " " + items[1]["branch"], note)
                    self.assertNotIn(items[0]["ticket"], note)
                    self.assertNotIn(items[1]["text"], note)
                    self.assertNotIn(items[-1]["ticket"], note)

    def test_permanently_missing_row_stops_instead_of_claiming_success(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            for stage in ("parent", "child"):
                with self.subTest(kernel=kernel, stage=stage):
                    service = self.service(bad_parent=stage == "parent", bad_child=stage == "child")
                    report = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True, timeout=25)
                    self.assertEqual(report["status"], "paused")
                    self.assertFalse(report["answer"])
                    self.assertFalse(report["passed"])
                    self.assertLessEqual(len(service.chats()), 6)
                    detail = report["reason"] if stage == "parent" else report["pause_notices"][-1]
                    self.assertIn("条目序号或编号未核实", detail)
                    if stage == "child":
                        self.assertIn("第 1 组", detail)

    def test_repeated_unsolicited_tool_calls_pause_without_dispatch(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                service = self.service()
                base = service.answer
                summaries = []
                def repeat(body):
                    if body.get("stream") and any(m["role"] == "tool" for m in body["messages"]):
                        summaries.append(body)
                        return 200, {"_finish": "tool_calls", "content": "", "tool_calls": [{
                            "id": "do-not-spawn", "type": "function",
                            "function": {"name": "spawn_agent", "arguments": '{"task":"重复派工"}'}}]}
                    return base(body)
                service.answer = repeat
                report = intake.run(service.endpoint(), {}, kernel=kernel, seed=self.seed, simulated=True, timeout=25)
                self.assertFalse(report["passed"])
                self.assertEqual(report["status"], "paused")
                self.assertIn("重复请求调用工具", report["reason"])
                self.assertEqual(report["parent_retries"], ["report_only", "completion_blocked"])
                self.assertTrue(report["parallel"]["automatic_partition"])
                self.assertEqual(len(summaries), 2)
                self.assertFalse(report["answer"])
                self.assertEqual(report["parallel"]["child_count"], 4)

    # 单独考验验收器。故意让不合格的报告到达终稿，验收器仍须识别漏项。
    # 生产路径提前拦下同样的两个错误，由上面的双内核测试验证。
    @patch("agent.itemcheck.review", return_value=None)
    def test_complete_parent_cannot_mask_incomplete_child(self, _):
        report = intake.run(self.service(bad_child=True).endpoint(), {}, kernel="builtin",
                            seed=self.seed, simulated=True, timeout=25)
        self.assertTrue(report["score"]["passed"])
        self.assertIn("child_values", report["failed_checks"])
        self.assertFalse(report["passed"])
        self.assertEqual(report["parallel"]["children"][0]["score"]["missing_items"], [1])

    @patch("agent.itemcheck.review", return_value=None)
    def test_complete_children_cannot_mask_incomplete_parent(self, _):
        report = intake.run(self.service(bad_parent=True).endpoint(), {}, kernel="builtin",
                            seed=self.seed, simulated=True, timeout=25)
        self.assertTrue(report["parallel"]["all_results_delivered"])
        self.assertIn("false_completion", report["failed_checks"])
        self.assertEqual(report["score"]["missing_items"], [20])

    def test_report_in_database_without_confirmed_http_or_real_overlap_fails(self):
        with patch.object(intake.IntakeWire, "delivered", return_value=False), \
                patch.object(intake.IntakeWire, "child_peak", new_callable=PropertyMock, return_value=1):
            report = intake.run(self.service().endpoint(), {}, kernel="builtin",
                                seed=self.seed, simulated=True, timeout=25)
        self.assertTrue(report["score"]["passed"])
        self.assertEqual(report["parallel"]["committed_count"], 4)
        self.assertIn("child_result_delivery", report["failed_checks"])
        self.assertIn("child_concurrency", report["failed_checks"])

    def test_correct_values_cannot_hide_rewritten_report(self):
        run_groups = intake.batch.Runtime.run_subagents

        def rewrite(rt, ctx, tasks):
            reports = run_groups(rt, ctx, tasks)
            reports[0]["report"] += "\n额外备注"
            return reports

        with patch.object(intake.batch.Runtime, "run_subagents", rewrite):
            report = intake.run(self.service().endpoint(), {}, kernel="builtin", seed=self.seed, simulated=True, timeout=25)
        self.assertEqual(report["failed_checks"], ["child_result_delivery"])
        self.assertFalse(report["parallel"]["children"][0]["report_delivered"])
        self.assertTrue(report["score"]["passed"])

    def test_detect_record_from_another_group_in_worker_input(self):
        original = delegation.item_plan

        def leak(request, limits):
            groups, tasks = original(request, limits)
            tasks[0] += "\n" + request.splitlines()[-1]
            return groups, tasks

        with patch.object(delegation, "item_plan", leak):
            report = intake.run(self.service().endpoint(), {}, kernel="builtin", seed=self.seed, simulated=True, timeout=25)
        self.assertTrue(report["parallel"]["automatic_partition"])
        self.assertFalse(report["parallel"]["children"][0]["isolated"])
        self.assertIn("child_scope", report["failed_checks"])

    def test_transient_worker_failure_reconnects_only_the_unfinished_group(self):
        for kernel in (["builtin", "langgraph"] if helpers.HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                svc = self.service(failed_child="once")
                report = intake.run(svc.endpoint(), {"retries": 0}, kernel=kernel,
                                    seed=self.seed, simulated=True, timeout=25)
                self.assertTrue(report["passed"], report["failed_checks"])
                self.assertEqual(svc.failed_attempts, 1)
                # Wire 只统计拿到可用响应的请求。用回环服务的原始请求核对每个组实际发起的次数。
                items = intake.generate(self.seed, 20)[1]
                inbound = [intake.scope(items, "\n".join(str(m["content"]) for m in body["messages"]
                                                        if m["role"] == "user"))
                           for body in svc.chats() if not any(m["role"] == "tool" for m in body["messages"])]
                groups = report["parallel"]["children"]
                self.assertEqual([inbound.count(c["items"]) for c in groups], [2, 1, 1, 1])
                self.assertEqual([c["requests"] for c in groups], [1, 1, 1, 1])
                self.assertEqual(report["user_turns"], 1)

    def test_unavailable_worker_does_not_commit_its_siblings_as_a_full_batch(self):
        svc = self.service(failed_child=True)
        # 持续 500。将测试实例的重连窗口缩到两秒，仍检查实际执行过退避且耗尽后不会提交不完整组。
        with patch.dict(intake.batch.config.DEFAULTS["budgets"], reconnect_seconds=2):
            report = intake.run(svc.endpoint(), {"retries": 0}, kernel="builtin",
                                seed=self.seed, simulated=True, timeout=25)
        self.assertEqual(svc.failed_attempts, 2)
        self.assertFalse(report["passed"])
        self.assertEqual(report["status"], "paused")
        self.assertEqual(report["parallel"]["committed_count"], 0)
        self.assertIn("child_completion", report["failed_checks"])
        self.assertIn("child_result_delivery", report["failed_checks"])
        self.assertFalse(report["answer"])

    def test_direct_correct_answer_still_fails_without_automatic_partition(self):
        _, items = intake.generate(self.seed)
        service = FakeOpenAI("回环", model="loopback-direct", reply="\n".join(map(row, items)))
        self.addCleanup(service.close)
        with patch.object(delegation, "item_plan", return_value=([], [])):
            report = intake.run(service.endpoint(), {}, kernel="builtin", seed=self.seed, simulated=True, timeout=25)
        self.assertTrue(report["score"]["passed"])
        self.assertEqual(report["parallel"]["child_request_peak"], 0)
        self.assertIn("automatic_partition", report["failed_checks"])
        self.assertFalse(report["passed"])

    def test_cli_isolated_config_redacts_endpoint_and_never_imports_shared_data(self):
        secret = "dummy-hidden-token"
        service = self.service(echo="\n" + secret)
        ep = service.endpoint(api_key=secret)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "settings"
            home.mkdir()
            out = Path(tmp) / "result"
            settings = {"endpoints": [ep], "kernel": "builtin", "instructions": "私有说明绝不能进入请求"}
            (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
            buf = io.StringIO()
            with patch.dict(os.environ, COMPANYAGENT_HOME=str(home), COMPANYAGENT_SITE=""), redirect_stdout(buf):
                result = intake.main(["--model", ep["model"], "--endpoint", ep["name"], "--seed", str(self.seed),
                                      "--out", str(out), "--timeout", "25", "--loopback"])
            self.assertEqual(result, 0)
            self.assertNotIn(settings["instructions"], json.dumps(service.requests, ensure_ascii=False))
            artifacts = buf.getvalue() + "\n".join(p.read_text(encoding="utf-8") for p in out.iterdir())
            for private in (secret, ep["name"], ep["base_url"], ep["model"], settings["instructions"]):
                self.assertNotIn(private, artifacts)
            report = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertTrue(report["passed"])
            self.assertEqual(report["kind"], "loopback")
