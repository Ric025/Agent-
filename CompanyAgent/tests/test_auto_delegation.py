"""不向模型提示并行。故意让它只报完成，用账本检验主任务是否真正分工、读完和复用。"""
import json
import threading
import time
import unittest

from helpers import Case, HAS_LG, LG_SKIP, wait_until
from agent.llm import MockLLM
from test_subagents import tc, text_of


REQUEST = "逐份阅读这批材料的全文，按文件列出主要内容和无法核实的部分。"
FILES = ["交接%02d.txt" % i for i in range(1, 7)]
CASES = ["%d. 来电-工号%d。客户说更新设备后，导出月报偶尔为空，界面没有错误提示。刷新页面后可继续查询，需要确认应当再提供哪些资料。" % (i, 8100 + i)
         for i in range(1, 7)]
INTAKE = "请分别分析下面的客户工单，按原序号逐条归纳现象、分类和还缺的信息。"


def messages_text(messages):
    return "\n".join(text_of(m.get("content")) for m in messages if m.get("role") == "user")


def children(e, sid):
    return [e.rt.store.session(r["id"]) for r in e.rt.store.q(
        "SELECT id FROM sessions WHERE parent_id=? ORDER BY json_extract(meta, '$.child_index')", (sid,))]


def assigned(messages):
    text = messages_text(messages)
    return [f for f in FILES if f in text] if "本组" in text else []


class Examine:
    def __init__(self, delay=.12, fail=False):
        self.lock = threading.Lock()
        self.counts = []
        self.now = self.peak = 0
        self.delay = delay
        self.tools = []
        self.fail = fail

    def __call__(self, messages, tools):
        files = assigned(messages)
        if not files:
            return {"content": "已全部读完。"}
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
            self.tools.append({t["function"]["name"] for t in tools or []})
            self.counts.append(files)
        try:
            time.sleep(self.delay)
            if self.fail and FILES[0] in files:
                return {"error": "本地测试引入断线"}
            return {"content": "核对完毕 " + " ".join(files)}
        finally:
            with self.lock:
                self.now -= 1


class Auto(Case):
    lg = False

    def make(self, brain, *, mode="full", **kw):
        # 这些用例专测分组后的独立范围、重试和回执。默认自适应路径另由 test_adaptive_read 覆盖。
        kw["subagents"] = {"strategy": "groups", **kw.get("subagents", {})}
        e = (self.lg_env if self.lg else self.env)([brain] * 60, mode=mode, **kw)
        for i, fn in enumerate(FILES):
            e.write(fn, "本批交接内容%d" % i)
        return e

    def start_files(self, e, prompt=REQUEST, files=None, wait=True):
        sid = e.new_session()
        e.rt.submit(sid, prompt, files=FILES if files is None else files)
        if wait:
            self.assertTrue(e.rt.wait_idle(sid, 30))
        return sid

    def test_auto_group_order_checks_use_employee_request_not_delegation_instructions(self):
        prompt = "逐份核对这批文件的全文，每份文件单独一行，写文件名，按出现顺序抄录所有序列号原值。"
        values = {f: ["7089%02d" % i, "3021%02d" % i] for i, f in enumerate(FILES)}
        def correct(files):
            return "\n".join(f + "：" + "、".join(values[f]) for f in files)
        def brain(messages, tools):
            files = assigned(messages)
            if FILES[0] in files and "只抄" not in str(messages[0]):
                return {"content": "\n".join(f + "：序列号 01、序列号 02" for f in files) + "\n已全部读完。"}
            return {"content": correct(files or FILES)}
        e = self.make(brain)
        for f, (first, last) in values.items():
            e.write(f, f"序列号 01,{first}\n序列号 02,{last}\n")
        sid = self.start_files(e, prompt=prompt)
        subs = children(e, sid)
        self.assertEqual(len(subs), 3)
        for sub in subs:
            files = sub["meta"]["auto_files"]
            retries = [ev["payload"]["reason"] for ev in e.events(sub["id"], ("model_retry",))]
            self.assertEqual(retries, ["file_values"] if FILES[0] in files else [])
            replies = [ev["payload"]["content"] for ev in e.events(sub["id"], ("assistant_message",))
                       if not ev["payload"].get("tool_calls")]
            self.assertEqual(replies, [correct(files)])
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(e.events(sid, ("model_retry",)), [])

    def test_auto_without_model_hint_uses_three_real_readonly_sessions(self):
        brain = Examine()
        e = self.make(brain)
        sid = self.start_files(e)
        subs = children(e, sid)
        self.assertEqual(len(subs), 3)
        self.assertEqual(brain.peak, 3)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([a["tool"] for a in e.rt.store.actions(sid)], ["spawn_agent"])
        self.assertEqual(len(brain.tools), 3)
        for tools in brain.tools:
            self.assertIn("read_file", tools)
            self.assertEqual(tools, {"read_file"})  # 没有工作簿，不能用 Excel 工具读 TXT 或 TSV。
        self.assertCountEqual(sum(brain.counts, []), FILES)
        for index, sub in enumerate(subs):
            self.assertEqual(sub["status"], "done")
            self.assertEqual(sub["meta"]["child_index"], index)
            group = sub["meta"]["auto_files"]
            self.assertEqual(group, e.events(sub["id"], ("user_message",))[0]["payload"]["files"])
            self.assertCountEqual(group, [a["args"]["path"] for a in e.rt.store.actions(sub["id"])])
            self.assertFalse(any(not r["ok"] for r in e.results(sub["id"])))
        self.assertNotIn("file_coverage", str(e.events(sid, ("notice",))))
        self.assertEqual(len(e.mock.calls), 4)   # 每组核对一次，主模型汇总一次
        proposal = e.events(sid, ("assistant_message",))[0]["payload"]
        self.assertEqual(proposal["auto_parallel"], 3)
        progress = e.events(sid, ("tool_progress",))
        self.assertIn("已完成 3/3 组", progress[-1]["payload"]["text"])

    def test_inaccurate_summary_retries_from_received_values_without_rescanning_or_crossing_scope(self):
        from unittest.mock import patch
        from agent import delegation
        guidance, received = delegation.guidance, []
        prompt = "核对这批附件全文。按出现顺序抄录所有序列号的原值，每份文件一行，写完整文件名。"
        values = {f: ("0800%02d" % i, "0500%02d" % i) for i, f in enumerate(FILES)}

        def after_compression(ctx):
            hint, ready = guidance(ctx)
            if ready and ctx.is_sub:
                ctx.store.add_event(ctx.sid, "summary", {"text": "以前只读到一个序列号 999999。",
                                                        "upto_seq": ctx.store.last_seq()})
            return hint, ready

        def answer(messages, tools):
            scope = assigned(messages)
            if scope:
                last = text_of(messages[-1].get("content"))
                received.append((tuple(scope), last, bool(tools)))
                if FILES[0] in scope and sum(g == tuple(scope) for g, _, _ in received) == 1:
                    return {"content": "\n".join(f + " " + values[f][0] for f in scope) + "\n已全部读完。"}
            return {"content": "\n".join(f + " " + ",".join(values[f]) for f in scope or FILES)}

        e = self.make(answer)
        for f in FILES:
            e.write(f, "序列号 01,%s\n序列号 02,%s\n" % values[f])
        with patch.object(delegation, "guidance", after_compression):
            sid = self.start_files(e, prompt=prompt)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(received), 4)
        for group, note, offered_tools in received:
            self.assertIn("本组抄录记录", note)
            self.assertFalse(offered_tools)
            self.assertNotIn("999999", note)
            for path in FILES:
                self.assertEqual(",".join(values[path]) in note, path in group)
        subs = children(e, sid)
        self.assertEqual(sum(len(e.results(c["id"])) for c in subs), 6)
        for sub in subs:
            messages = e.events(sub["id"], ("user_message",))
            self.assertEqual(len(messages), 1)
            self.assertNotIn("本组抄录记录", str(messages))
            self.assertNotIn("file_warning", e.events(sub["id"], ("assistant_message",))[-1]["payload"])

    def test_single_attachment_can_recover_dropped_values_without_reading_again(self):
        path, seen = "跨页明细.txt", []

        def answer(messages, tools):
            seen.append((text_of(messages[-1].get("content")), bool(tools)))
            if len(seen) == 1:
                return tc(("read_file", {"path": path}))
            if len(seen) == 2:
                e.rt.store.add_event(sid, "summary", {"text": "以前只剩 999999。",
                                                      "upto_seq": e.rt.store.last_seq()})
                return {"content": path + " 012345\n已全部读完。"}
            return {"content": path + " 012345,057890,012345"}

        e = self.make(answer)
        e.write(path, "编号 01,012345\n编号 02,057890\n编号 03,012345\n")
        sid = e.new_session()
        e.rt.submit(sid, "逐份核对全文。每份文件一行写出文件名，按出现顺序抄录全部编号原值。", files=[path])
        self.assertTrue(e.rt.wait_idle(sid, 10))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(seen), 3)
        self.assertFalse(seen[2][1])
        self.assertIn("正文原值 012345,057890,012345", seen[2][0])
        self.assertNotIn("999999", seen[2][0])
        self.assertEqual(len(e.results(sid)), 1)
        self.assertFalse(children(e, sid))
        self.assertNotIn("057890", str(e.events(sid, ("model_retry", "user_message"))))
        self.assertNotIn("file_warning", e.events(sid, ("assistant_message",))[-1]["payload"])

    def test_long_independent_pasted_cases_use_isolated_no_tool_workers(self):
        observed = []
        busy = threading.Barrier(3, timeout=5)
        def reporter(messages, tools):
            text = messages_text(messages)
            indexes = [i for i, row in enumerate(CASES, 1) if row in text]
            if len(indexes) < len(CASES):
                observed.append((indexes, tools))
                busy.wait()
                return {"content": "分析结果 " + " ".join(str(i) for i in indexes)}
            return {"content": "按原序号汇总"}
        e = self.make(reporter)
        e.rt.store.set_tool_setting("read_file", "deny")
        sid = self.start_files(e, "\n".join([INTAKE, *CASES]), files=[])
        subs = children(e, sid)
        self.assertEqual(len(subs), 3)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(sorted(i for ids, _ in observed for i in ids), list(range(1, 7)))
        self.assertTrue(all(len(ids) == 2 and not tools for ids, tools in observed))
        self.assertTrue(all(not e.rt.store.actions(sub["id"]) and not sub["meta"].get("auto_files") for sub in subs))
        proposal = e.events(sid, ("assistant_message",))[0]["payload"]
        self.assertEqual(proposal["auto_unit"], "items")
        reports = json.loads(e.results(sid)[0]["content"])["reports"]
        self.assertEqual([sub["meta"]["auto_items"] for sub in subs], [r["items"] for r in reports])
        self.assertEqual([r["items"] for r in reports], [[1, 2], [3, 4], [5, 6]])
        self.assertEqual(len(e.mock.calls), 4)

    def test_no_automatic_dispatch_of_dependent_actions_and_ambiguous_lists(self):
        e = self.make(Examine())
        for header, rows in (
                ("处理这些事项，完成第一步再按顺序做下一步。", CASES),
                (INTAKE + "将结果发给每位客户。", CASES),
                (INTAKE + "不要分组。", CASES),
                (INTAKE + "先看附件再做。", CASES),
                (INTAKE, [*CASES, "最后请我确认后再处理。"]),
                (INTAKE, CASES[1:]), (INTAKE, CASES[:2]),
                (INTAKE, [*CASES[:4], CASES[1]]),
                (INTAKE, ["1. 添加", "2. 打印", "3. 确定"])):
            sid = self.start_files(e, "\n".join([header, *rows]), files=[])
            self.assertFalse(children(e, sid), header)

    def test_child_claim_before_end_cannot_bypass_scope_verification(self):
        brain = Examine(delay=0)
        e = self.make(brain, budgets={"tool_result_chars": 6000})
        e.write(FILES[0], "甲" * 10800)
        sid = self.start_files(e)
        subs = children(e, sid)
        target = next(s for s in subs if FILES[0] in s["meta"]["auto_files"])
        events = e.events(target["id"], ("model_retry", "assistant_message"))
        self.assertTrue(any(r["payload"].get("file_continuation")
                            or r["payload"].get("reason") == "incomplete_read" for r in events))
        results = [json.loads(r["content"]) for r in e.results(target["id"]) if r["ok"]]
        content = "".join(row["text"] for row in results if row["path"] == FILES[0])
        final = [r["payload"]["content"] for r in e.events(sid, ("assistant_message",))
                 if not r["payload"].get("tool_calls")]
        if len(content) < 10800:
            self.assertNotIn("已全部读完", str(final))
            self.assertIn("file_coverage", str(e.events(sid, ("notice",))))
        else:
            self.assertEqual(content, "甲" * 10800)

    def test_verified_transcription_does_not_invite_repeated_reading(self):
        observed = []
        def reporter(messages, tools):
            files = assigned(messages)
            observed.append((bool(files), len(tools or []), text_of(messages[0]["content"])))
            return {"content": "\n".join(f + " 123456" for f in (files or FILES))}
        e = self.make(reporter)
        for f in FILES:
            e.write(f, "编号 123456")
        sid = self.start_files(e, "逐份核对全文，抄录每个编号原值。每份文件单独一行，含文件名。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(observed), 4)
        self.assertTrue(all(not count for is_sub, count, system in observed))
        self.assertTrue(all("直接" in system for is_sub, count, system in observed))
        self.assertEqual(len(e.rt.store.actions(sid)), 1)

    def test_conflicting_number_rechecks_only_the_original_image_in_the_parent(self):
        from pathlib import Path
        from test_doctext import png
        photo = "票据.png"
        files = [*FILES, photo]
        observed = []

        def brain(messages, tools):
            text = messages_text(messages)
            names = [f for f in files if f in text] if "本组" in text else []
            if not names:
                observed.append("image_url" in str(messages))
            number = "112345" if not names and len(observed) == 1 else "12345"
            return {"content": "\n".join(f + " 编号 " + (number if f == photo else "432190")
                                         for f in names or files)}

        e = self.make(brain, model={"caps": {"vision": True}})
        Path(e.root, photo).write_bytes(png())
        for f in FILES:
            e.write(f, "编号 432190")
        sid = self.start_files(e, "逐份核对全文，每份文件一行，列出文件名，按出现顺序抄录全部编号。", files)
        actions = e.rt.store.actions(sid)
        self.assertEqual([a["tool"] for a in actions], ["spawn_agent", "read_file"])
        self.assertEqual(actions[-1]["args"]["path"], photo)
        self.assertEqual(observed, [False, True])
        answers = [m["payload"] for m in e.events(sid, ("assistant_message",))]
        self.assertEqual(answers[-2].get("image_recheck"), photo)
        self.assertIn(photo + " 编号 12345", answers[-1]["content"])
        self.assertNotIn("112345", answers[-1]["content"])
        self.assertEqual(e.status(sid), "done")

    def test_parent_receives_all_groups_when_their_combined_report_exceeds_a_single_read(self):
        def detailed(messages, tools):
            files = assigned(messages)
            if files:
                return {"content": "核对结果\n" + "材料中有明确依据。" * 260 + "\n" + " ".join(files)}
            return {"content": "已全部读完。"}
        e = self.make(detailed, budgets={"tool_result_chars": 0})
        sid = self.start_files(e)
        result = e.results(sid)[0]
        self.assertFalse(result.get("truncated"))
        reports = json.loads(result["content"])["reports"]
        self.assertEqual(len(reports), 3)
        self.assertGreater(len(result["content"]), 6000)
        for report in reports:
            self.assertTrue(report["report"].endswith(" ".join(report["files"])))
        self.assertIn(result["content"], "\n".join(text_of(m.get("content")) for m in e.mock.calls[-1]))
        self.assertNotIn("file_coverage", str(e.events(sid, ("notice",))))

    def test_image_sets_separate_from_multipage_sources_when_space_allows(self):
        from agent import delegation
        files = ["A.pdf", "B.pdf", "C.docx", "D.pptx", "E.jpg", "F.webp", "G.png", "H.gif", "I.tif"]
        e = self.make(Examine())
        for f in files:
            e.write(f, "这里只需要文件属性")
        groups = delegation.partition(e.root, files + FILES, REQUEST, e.rt.sub_limits())
        self.assertCountEqual(sum(groups, []), files + FILES)
        for idx, f in enumerate(files[:4]):
            group = next(g for g in groups if f in g)
            self.assertEqual(set(group) & set(files), {f})

    def test_large_tiff_scan_gets_its_own_group_while_short_images_share(self):
        from agent import delegation
        from pathlib import Path
        e = self.make(Examine())
        others = ["分表.xlsx", "报告.docx", "资料.pptx", "整本.pdf"]
        small = ["签字.tif", "记录.jpg", "图示.png", "发票.webp", "截图.gif"]
        texts = ["记录.txt", "工单.md", "进出.tsv", "名册.csv"]
        scan = "备查件.TIFF"
        paths = others + small + texts + [scan] + FILES
        for name in others + small + texts:
            e.write(name, ("清单" * 5100) if name in texts else "只用文件属性")
        with (Path(e.root) / scan).open("wb") as f:
            f.truncate(3_050_000)
        plan = delegation.partition(e.root, paths, REQUEST, e.rt.sub_limits())
        self.assertEqual(len(plan), 8)
        self.assertIn([scan], plan)
        self.assertCountEqual(sum(plan, []), paths)
        self.assertTrue(any(len(set(g).intersection(small)) >= 2 for g in plan))
        self.assertTrue(all(g == sorted(g, key=paths.index) for g in plan))
        small_limit = dict(e.rt.sub_limits(), max_tasks=2)
        fallback = delegation.partition(e.root, paths, REQUEST, small_limit)
        self.assertEqual(len(fallback), 2)
        self.assertCountEqual(sum(fallback, []), paths)
        self.assertTrue(all(fallback))

    def test_empty_final_without_tool_schema_retries_once_with_the_same_read_receipts(self):
        def picky(messages, tools):
            files = assigned(messages)
            if not tools:
                return {"content": ""}
            return {"content": "\n".join(f + " 654321" for f in files or FILES)}
        e = self.make(picky)
        for f in FILES:
            e.write(f, "编号 654321")
        sid = self.start_files(e, "逐份核对全文，按文件名每份一行抄录编号原值。")
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(e.mock.calls), 8)
        self.assertEqual(sum(len(e.results(c["id"])) for c in children(e, sid)), 6)
        self.assertEqual(len(e.results(sid)), 1)
        self.assertIn("654321", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def test_parent_respects_requested_summary_format_after_parallel_read(self):
        e = self.make(Examine(delay=0))
        sid = self.start_files(e, "请通读全部附件，汇总成一段话。")
        self.assertEqual(len(children(e, sid)), 3)
        prompt = "\n".join(text_of(m.get("content")) for m in e.mock.calls[-1])
        self.assertIn("汇总成一段话", prompt)
        self.assertNotIn("一份一行", prompt)
        self.assertNotIn("一份文件一行", prompt)

    def test_local_model_needs_an_explicit_end_after_tool_history(self):
        def picky(messages, tools):
            selected = assigned(messages)
            if "请直接交回" not in text_of(messages[-1]["content"]):
                return tc(("read_file", {"path": (selected or FILES)[0]})) if tools else {"content": ""}
            return {"content": "\n".join(f + " 543210" for f in selected or FILES)}
        e = self.make(picky, budgets={"sub_agent_steps": 3, "max_steps": 4})
        for f in FILES:
            e.write(f, "编号 543210")
        sid = self.start_files(e, "逐份核对全文，每份文件单独一行带文件名抄录编号原值。")
        self.assertEqual(e.status(sid), "done")
        for c in [sid] + [r["id"] for r in children(e, sid)]:
            self.assertEqual(len(e.events(c, ("user_message",))), 1)
        self.assertEqual(len(e.mock.calls), 4)
        self.assertEqual(sum(len(e.results(c["id"])) for c in children(e, sid)), 6)

    def test_no_ocr_and_protect_originals_still_allows_file_groups(self):
        e = self.make(Examine(delay=0))
        sid = self.start_files(e, "逐份核对全文，不要动原文件，不要用 OCR。")
        self.assertEqual(len(children(e, sid)), 3)
        self.assertFalse(e.events(sid, ("question", "approval_requested")))

    def test_two_long_independent_documents_are_distributed(self):
        e = self.make(Examine(delay=0))
        for f in FILES[:2]:
            e.write(f, "原文" * 11500)
        sid = self.start_files(e, files=FILES[:2])
        self.assertEqual(len(children(e, sid)), 2)

    def test_pausing_interrupts_all_child_requests(self):
        started = threading.Barrier(4, timeout=12)
        def delay(messages, tools):
            if assigned(messages):
                started.wait()
                return {"delay": 8, "content": "迟到的摘要"}
            return {"content": "都读完了。"}
        e = self.make(delay)
        sid = self.start_files(e, wait=False)
        started.wait()
        e.rt.control(sid, "pause")
        self.assertTrue(e.rt.wait_idle(sid, 3), "仍有未收到取消信号的分支")
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual([s["status"] for s in children(e, sid)], ["paused"] * 3)
        self.assertNotIn("迟到", str(e.events(sid, ("assistant_message",))))

    def test_respects_lower_concurrency_and_group_limit(self):
        brain = Examine()
        e = self.make(brain, mode="auto", subagents={"max_parallel": 2, "max_tasks": 2})
        sid = self.start_files(e)
        self.assertEqual(brain.peak, 2)
        self.assertEqual(len(children(e, sid)), 2)
        self.assertCountEqual(sum(brain.counts, []), FILES)

    def test_repeated_unreadable_image_does_not_block_other_text(self):
        # 每组各有一个损坏的图片和一份长文本。模型只想反复打开图片。
        bad = ["坏图%d.bmp" % i for i in range(3)]
        def insist(messages, tools):
            text = messages_text(messages)
            failed = [p for p in bad if p in text]
            if tools and "本组" in text and len(failed) == 1:
                return tc(("read_file", {"path": failed[0]}))
            return {"content": "已读正文。以下文件读取失败，未核实：" + "、".join(failed)}
        e = self.make(insist)
        for path in bad:
            e.write(path, "损坏")
        for path in FILES[:3]:
            e.write(path, "长文内容" * 2350 + "末尾凭证")
        sid = self.start_files(e, files=FILES[:3] + bad)
        subs = children(e, sid)
        self.assertEqual(len(subs), 3)
        self.assertEqual(e.status(sid), "done")
        for sub in subs:
            results = e.results(sub["id"])
            self.assertTrue(any("末尾凭证" in r["content"] for r in results if r["ok"]))
            self.assertLessEqual(sum(not r["ok"] for r in results), 2)
            self.assertFalse(e.events(sub["id"], ("loop_guard",)))
        self.assertIn("未核实", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def test_no_replacement_of_changed_text_when_model_keeps_retrying_image(self):
        bad = ["失效%d.bmp" % i for i in range(3)]
        def insist(messages, tools):
            text = messages_text(messages)
            failed = [p for p in bad if p in text]
            if tools and "本组" in text and len(failed) == 1:
                for name in assigned(messages):
                    e.write(name, "替换后的新版本" * 1300)
                return tc(("read_file", {"path": failed[0]}))
            return {"content": "未核实。"}
        e = self.make(insist)
        for path in bad:
            e.write(path, "损坏")
        for path in FILES[:3]:
            e.write(path, "原版资料" * 2350)
        sid = self.start_files(e, files=FILES[:3] + bad)
        self.assertEqual(e.status(sid), "paused")
        subs = children(e, sid)
        self.assertTrue(any(e.events(s["id"], ("loop_guard",)) for s in subs))
        for s in subs:
            self.assertFalse(any(ev["payload"].get("resumed_text") for ev in e.events(s["id"], ("assistant_message",))))
            self.assertNotIn("替换后的新版本", str(e.results(s["id"])))

    def test_failed_file_is_communicated_not_rediscovered_as_unattempted(self):
        bad = "损坏.docx"
        tools_on_bad = []
        def say(messages, tools):
            text = messages_text(messages)
            if bad in text or "本组" not in text:
                tools_on_bad.append(len(tools or []))
                return {"content": "损坏.docx 无法核对，其余已读。"}
            return {"content": "已核对该组。"}
        e = self.make(say)
        e.write(bad, "不是文档")
        sid = self.start_files(e, "逐份核对全文，抄录编号原值", files=FILES + [bad])
        self.assertEqual(e.status(sid), "done")
        self.assertIn("读取失败", str(e.events(sid, ("notice",))))
        self.assertNotIn("未见读取记录", str(e.events(sid, ("notice",))))
        self.assertEqual(tools_on_bad, [0, 0])
        self.assertEqual(len(e.rt.store.actions(sid)), 1)

    def test_no_auto_for_a_sample_restriction_side_effects_or_small_workload(self):
        e = self.make(Examine())
        for prompt, files in [
            ("帮我核对这 3 份材料", FILES), ("请逐份分析这些文件中的前 2 份", FILES),
            ("逐份检查其中第六份材料", FILES), ("请先看这些文件的第一页", FILES),
            ("独立分析所有材料，等确认后再动手", FILES),
            ("只看前两份，其他先不动", FILES), ("不要用子代理，逐份读完。", FILES),
            ("先等我确认，再逐份读全文", FILES), ("请逐份发送这些材料，读完后删除文件", FILES),
            ("不要读取第六份，只读完其余的全文", FILES), ("这是怎么生成的？", FILES),
            (REQUEST, FILES[:2]), (REQUEST, FILES + ["../不在目录.txt"]),
            ("按顺序逐份核对全文，下一份依赖上一份结论", FILES),
        ]:
            with self.subTest(prompt=prompt, files=files):
                sid = self.start_files(e, prompt=prompt, files=files)
                self.assertFalse(children(e, sid))

    def test_daily_counted_requests_without_special_words_can_split(self):
        from agent import toolsets
        e = self.make(Examine(delay=.03))
        for prompt in ("帮我核对这 6 份材料", "帮我分头读取这些材料", "请分析六份文件", "请逐份对照这些资料",
                       "请完整阅读每一份文件", "请核对这六份资料，逐一分析每份材料"):
            sid = self.start_files(e, prompt)
            self.assertEqual(len(children(e, sid)), 3, prompt)
        self.assertIn("auto", dict(toolsets.signals("帮我核对这 20 份材料")))

    def test_after_receiving_the_files_only_the_parent_can_propose_delivery(self):
        from pathlib import Path
        from docx import Document
        from openpyxl import load_workbook

        prompt = ("请逐份核对这6份交接材料的全文，按文件名和出现顺序抄录原值，每份文件一行。"
                  "另存两份新文件，一份 Word 叫“交接单.docx”，另一份 Excel 叫“复核表.xlsx”。"
                  "完成后报告这两个文件是否生成。")
        rows = [[name, f"00{i}301"] for i, name in enumerate(FILES)]
        for strategy, approve in (("groups", True), ("adaptive", False)):
            with self.subTest(strategy=strategy):
                child_writes, parent_calls = [], []

                def brain(messages, tools):
                    names = assigned(messages)
                    offered = {t["function"]["name"] for t in tools or []}
                    if names:
                        child_writes.extend(sorted(offered & {"write_docx", "write_xlsx"}))
                        return {"content": "\n".join(" ".join(r) for r in rows if r[0] in names)}
                    parent_calls.append(offered)
                    if len(parent_calls) == 1:
                        return tc(("write_docx", {"path": "交接单.docx",
                                                  "markdown": "\n\n".join(" ".join(r) for r in rows)}),
                                  ("write_xlsx", {"path": "复核表.xlsx",
                                                  "sheets": [{"name": "汇总", "rows": [["文件名", "编号"], *rows]}]}))
                    return {"content": "已保存交接单.docx 和复核表.xlsx。" if approve
                            else "已保存交接单.docx。复核表.xlsx 被拒绝，未生成。"}

                e = self.make(brain, mode="auto", subagents={"strategy": strategy})
                for name, code in rows:
                    e.write(name, "CODE 01 " + code)
                source = {name: Path(e.root, name).read_bytes() for name in FILES}
                e.rt.store.set_tool_setting("write_xlsx", "ask")
                sid = self.start_files(e, prompt, wait=False)
                self.assertTrue(wait_until(lambda: e.rt.store.actions(sid, "awaiting"), 10), parent_calls)
                self.assertEqual(len(children(e, sid)), 3 if strategy == "groups" else 0)
                self.assertFalse(child_writes)
                self.assertTrue({"write_xlsx", "write_docx"} <= parent_calls[0])
                action, = e.rt.store.actions(sid, "awaiting")
                self.assertEqual(action["tool"], "write_xlsx")
                self.assertFalse(Path(e.root, "复核表.xlsx").exists())
                e.rt.decide(action["id"], approve)
                self.assertTrue(e.rt.wait_idle(sid, 12))
                self.assertEqual(e.status(sid), "done")
                self.assertEqual(len(parent_calls), 2)
                self.assertEqual(source, {name: Path(e.root, name).read_bytes() for name in FILES})
                doc = Document(Path(e.root, "交接单.docx"))
                self.assertEqual([p.text for p in doc.paragraphs if p.text], [" ".join(r) for r in rows])
                path = Path(e.root, "复核表.xlsx")
                self.assertEqual(path.exists(), approve)
                if approve:
                    book = load_workbook(path, read_only=True)
                    try:
                        self.assertEqual([list(r) for r in book.active.values][1:], rows)
                    finally:
                        book.close()
                else:
                    self.assertIn("被拒绝", e.events(sid, ("assistant_message",))[-1]["payload"]["content"])

    def test_output_count_is_not_the_number_of_attachments(self):
        from agent import delegation
        e = self.make(Examine())
        begin = "请逐份核对这6份交接材料的全文。"
        outputs = ("在当前目录另存两份新文件，一份 Word 叫“交接单.docx”，"
                   "另一份 Excel 叫“复核表.xlsx”。")
        end = "完成后简短报告这两个文件是否生成。"

        def split(request):
            return delegation.partition(e.root, FILES, request, e.rt.sub_limits())

        for request in (begin + outputs + end,
                        begin + outputs.replace("两份新文件", "两个文件") + end,
                        begin + outputs + "最后说明这两个文件的名称及是否生成。",
                        begin + outputs.replace("叫", "名为") + end,
                        begin + outputs.replace("叫“", "").replace("”", "") + end):
            self.assertCountEqual(sum(split(request), []), FILES, request)
        for request in (begin.replace("6份", "5份") + outputs + end,
                        begin + "只读第一个文件。" + outputs + end,
                        begin + "先问我再看。" + outputs + end,
                        begin + "等我确认后，再写。" + outputs + end,
                        begin + outputs + "另查两个文件。" + end,
                        begin + "完成后报告这两个文件是否生成。",
                        begin + outputs + "再核对这两个文件是否生成。",
                        begin + outputs.replace("两份", "三份") + end,
                        begin + outputs + end.replace("两个", "三个"),
                        begin + "不要读第一个。" + outputs + end,
                        begin + outputs + "最后改写原件。"):
            self.assertFalse(split(request), request)

    def test_small_receipt_pair_stays_local_but_heavier_materials_dispatch(self):
        from agent import delegation
        e = self.make(Examine())
        files = ["票据A.pdf", "票据B.pdf"]
        for f in files:
            e.write(f, "小票")
        def groups(request):
            return delegation.partition(e.root, files, request, e.rt.sub_limits())
        self.assertFalse(groups("请汇总这两份票据的金额"))
        self.assertEqual(len(groups("请并行汇总这两份票据的金额")), 2)
        e.write(files[1], "大型单据\n" * 70000)
        self.assertEqual(len(groups("请汇总这两份票据的金额")), 2)

    def test_many_long_text_and_multipage_documents_get_different_queues(self):
        from agent import delegation
        e = self.make(Examine())
        books = ["整本.pdf", "各表.xlsx", "报告.docx", "摘要.pptx"]
        pics = [f"签收图{i}.png" for i in range(6)]
        large = ["车间.md", "记录.txt", "出库.tsv", "入库.csv"]
        paths = books + pics + large + FILES
        for f in books + pics + large:
            e.write(f, "明细" * 8000 if f in large else "只看文件属性")
        groups = delegation.partition(e.root, paths, "核对这 20 份材料", e.rt.sub_limits())
        self.assertEqual(len(groups), 8)
        self.assertCountEqual(sum(groups, []), paths)
        for group in groups:
            self.assertLessEqual(len(set(group).intersection(large)), 1)
            if set(group).intersection(books):
                self.assertFalse(set(group).intersection(large + pics))
        self.assertTrue(delegation.partition(e.root, paths, "帮我核对这二十份材料", e.rt.sub_limits()))
        self.assertFalse(delegation.partition(e.root, paths, "帮我核对这十九份材料", e.rt.sub_limits()))

    def test_no_auto_if_setting_approval_or_disabled(self):
        for config, policy, mode in [
            ({"auto_split": False}, None, "full"), ({"max_parallel": 1}, None, "full"),
            ({}, ("read_file", "ask"), "full"), ({}, ("spawn_agent", "deny"), "full"),
            ({}, ("spawn_agent", "ask"), "full"), ({}, None, "manual"),
        ]:
            with self.subTest(config=config, policy=policy, mode=mode):
                e = self.make(Examine(), subagents=config, mode=mode)
                if policy:
                    e.rt.store.set_tool_setting(*policy)
                sid = self.start_files(e)
                self.assertFalse(children(e, sid))
                self.assertFalse(e.rt.store.actions(sid))

    def test_automatic_child_may_not_read_any_other_path(self):
        def try_extra(messages, tools):
            if assigned(messages) and "未分配" not in str(messages) and "范围外" not in str(messages):
                if not any(m["role"] == "tool" and "授权范围" in str(m) for m in messages):
                    return tc(("read_file", {"path": "额外.txt"}))
            return {"content": "已全部读完。"}
        e = self.make(try_extra)
        e.write("额外.txt", "未分配的私有内容")
        sid = self.start_files(e)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(len(children(e, sid)), 3)
        self.assertNotIn("未分配的私有内容", str(e.mock.calls))
        for s in children(e, sid):
            self.assertTrue(any(not r["ok"] for r in e.results(s["id"])))

    def test_resume_only_unfinished_and_keep_two_queue_items(self):
        brain = Examine(fail=True)
        e = self.make(brain)
        sid = self.start_files(e, wait=False)
        self.assertTrue(wait_until(lambda: brain.peak == 3 or e.status(sid) in ("done", "paused"), 12))
        self.assertEqual(brain.peak, 3)
        e.rt.submit(sid, "消息甲")
        e.rt.submit(sid, "消息乙")
        self.assertTrue(e.rt.wait_idle(sid, 25))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(e.rt.mq.count(sid), 2)
        before = children(e, sid)
        self.assertEqual(sorted(c["status"] for c in before), ["done", "done", "paused"])
        self.assertFalse([a for a in e.events(sid, ("assistant_message",)) if not a["payload"]["tool_calls"]])
        done = {s["id"]: e.events(s["id"]) for s in before if s["status"] == "done"}
        restarting = Examine()
        def after(messages, tools):
            if assigned(messages):
                return restarting(messages, tools)
            last_user = [text_of(m.get("content")) for m in messages if m["role"] == "user"][-1]
            return {"content": "收到" + last_user[-1] if "消息" in last_user else "已全部读完。"}
        e.restart(mock=MockLLM([after] * 12))
        self.assertEqual(e.status(sid), "paused")
        self.assertEqual(len(e.mock.calls), 0)
        e.rt.control(sid, "resume")
        self.assertTrue(wait_until(lambda: e.status(sid) == "done" and not e.rt.mq.count(sid), 25))
        self.assertTrue(e.rt.wait_idle(sid))
        subs = children(e, sid)
        self.assertEqual([s["id"] for s in subs], [s["id"] for s in before])
        self.assertEqual(len(restarting.counts), 1)
        self.assertIn(FILES[0], restarting.counts[0])
        for key, events in done.items():
            self.assertEqual(e.events(key), events)
        self.assertEqual(sum(len(e.results(s["id"])) for s in subs), len(FILES))
        self.assertEqual([m["payload"]["content"] for m in e.events(sid, ("assistant_message",))
                          if not m["payload"]["tool_calls"]], ["已全部读完。", "收到甲", "收到乙"])
        self.assertEqual(len(e.rt.store.actions(sid)), 1)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGAuto(Auto):
    lg = True
