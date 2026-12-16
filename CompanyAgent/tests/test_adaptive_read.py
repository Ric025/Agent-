"""默认策略不让小批附件付出多轮派工开销。分组和直接读均只从本轮附件取路径。"""
import json
import unittest
from helpers import Case, HAS_LG, LG_SKIP
from test_auto_delegation import FILES, children, REQUEST


class Adaptive(Case):
    lg = False

    def make(self, **cfg):
        requests = self.requests = []

        def record(messages, tools):
            data = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            requests.append(data)
            return {"content": "\n".join(d["path"] + " " + d["text"] for d in data if "path" in d)
                    or "没有内容"}

        e = (self.lg_env if self.lg else self.env)([record]*48, **cfg)
        for i, name in enumerate(FILES):
            e.write(name, "交接编号 %d" % (811000 + i))
        return e

    def submit(self, e, text=REQUEST, files=FILES):
        sid = e.new_session()
        e.rt.submit(sid, text, files=files)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        return sid

    def test_pdf_followup_offers_physical_pages_without_assuming_they_were_read(self):
        import os
        from test_doctext import tc
        from test_kb import make_pdf
        path = "清单 甲.pdf"
        e = (self.lg_env if self.lg else self.env)([{"content": "先等具体问题。"}], mode="full",
                                                   model={"local_ocr": False})
        make_pdf(os.path.join(e.root, path), [["Row %02d " % i + "text " * 100] for i in range(1, 33)])
        sid = self.submit(e, "先等一下。", [path])
        e.mock.script.extend([tc(("read_file", {"path": path, "offset": 5100})), {"content": "需要再核对。"}])
        e.rt.send_message(sid, "刚才那份材料，再列出第 7、18 和 29 页的金额。")
        self.assertTrue(e.rt.wait_idle(sid, 12))
        result = e.results(sid)[-1]
        data = json.loads(result["content"])
        self.assertEqual(data["offset"], 5100)
        self.assertEqual(data.get("page_lookup"), [path+"#7", path+"#18", path+"#29"])
        self.assertIn("尚未", data["note"])
        self.assertNotIn("Row 29", data["text"])
        self.assertNotIn("view_pages", data)
        self.assertFalse(result.get("images"))
        self.assertNotIn("page", data)

    def test_followed_pdf_page_links_still_require_individual_permission(self):
        import os
        from pathlib import Path
        from helpers import wait_until
        from test_doctext import tc
        from test_kb import make_pdf
        name = "材料.pdf"
        seen = []

        def follow(messages, _tools):
            record = json.loads([m["content"] for m in messages if m["role"] == "tool"][-1])
            seen.append(record.get("page_lookup"))
            return tc(("read_file", {"path": seen[-1]}))

        e = (self.lg_env if self.lg else self.env)([{"content": "好的。"}], mode="manual",
                                                   model={"local_ocr": False})
        src = Path(e.root, name)
        make_pdf(os.fspath(src), [["PrivateTag%02d " % i + "line " * 100] for i in range(1, 41)])
        original = src.read_bytes()
        sid = self.submit(e, "先等具体问题，暂不读。", [name])
        e.mock.script.extend([tc(("read_file", {"path": name, "max_chars": 350})), follow,
                              {"content": "只获得两页，另一页未获批准。"}])
        e.rt.send_message(sid, "核对刚才材料第 18、21、38 页的编号。")

        def pending():
            return e.rt.store.actions(sid, "awaiting")

        for page in (0, 18, 21, 38):
            self.assertTrue(wait_until(pending, 7), seen)
            req = pending()[0]
            self.assertEqual(req["args"]["path"], f"{name}#{page}" if page else name)
            e.rt.decide(req["id"], page != 21)
        self.assertTrue(e.rt.wait_idle(sid, 12))
        self.assertEqual(seen, [[name+"#18", name+"#21", name+"#38"]])
        self.assertEqual(len(e.results(sid)), 4)
        self.assertEqual([q.get("code") for q in e.results(sid) if not q["ok"]], ["approval_rejected"])
        self.assertNotIn("PrivateTag21", str(e.mock.calls))
        self.assertIn("PrivateTag18", str(e.mock.calls))
        self.assertIn("PrivateTag38", str(e.mock.calls))
        self.assertEqual(original, src.read_bytes())

    def test_pdf_followup_needs_one_unambiguous_previous_input(self):
        from types import SimpleNamespace
        from agent import reading
        e = self.make()
        store, name = e.rt.store, "清单.pdf"
        for before, after, expected in [
                ({"files": [name]}, {}, True),
                ({"files": [name, "乙.pdf"]}, {}, False),
                ({"files": ["乙.pdf"]}, {}, False),
                ({"files": "旧格式"}, {}, False),
                ({"files": [name]}, {"files": ["乙.pdf"]}, False),
                ({"files": [name]}, {"images": ["图"]}, False),
                ({"files": [name]}, {"skill": "模板"}, False),
                ({"files": [name]}, {"hook_context": "补充条件"}, False)]:
            sid = e.new_session()
            ctx = SimpleNamespace(store=store, sid=sid, is_sub=False)
            store.add_event(sid, "user_message", {"text": "看材料", **before})
            store.add_event(sid, "user_message", {"text": "请看第 9 页", **after})
            self.assertEqual(reading.pdf_followup_paths(ctx, name, 20), [name+"#9"] if expected else [])
            ctx.is_sub = True
            self.assertFalse(reading.pdf_followup_paths(ctx, name, 20))
            ctx.is_sub = False
            store.add_event(sid, "steer", {"text": "改看其他文件"})
            self.assertFalse(reading.pdf_followup_paths(ctx, name, 20))

    def test_pdf_page_lookup_skips_ambiguous_and_unrequested_material(self):
        from agent import reading
        path = "例会.pdf"
        fn = reading.page_lookup_paths
        for text in ("从头到尾逐页读完全文并查第 3、5 页", "跳过第 4、9 页", "不要看第1页",
                     "从第3页到第6页", "核对第 2、41 页", "核对第 2、2 页", "第 1 至 4 页",
                     "不要重新读取，回答第 3、5 页", "把第4页发给其他人", "第 001 页", "附录", "第 12 行"):
            self.assertFalse(fn(text, path, 40), text)
        for text in ("不得读第 8 页", "不能再看第 2 页的编号", "我没允许重新查第 2 页",
                     "看另一份文档的第 6 页", "看别的.pdf第 4 页", "请先征得同意再查第 5 页",
                     "发件人说不要核对第 10 页", "只看正文第 4 页", "只核对第 2 页到 8 页"):
            self.assertFalse(fn(text, path, 40), text)
        for other in ("清单.pdf#8", "另一份.docx", "k"*300+".pdf", "../甲.pdf", "/tmp/甲.pdf", None):
            self.assertFalse(fn("再核对第 3、6 页", other, 40))
        self.assertEqual(fn("请重新核对第9页和第2页的备注。", path, 40), [path+"#9", path+"#2"])
        self.assertEqual(fn("只看第 11 页。", path, 40), [path+"#11"])
        self.assertEqual(fn("请查第 1、12、30 页。每行写“第几页 编号”，不能推算。", path, 40),
                         [path+"#1", path+"#12", path+"#30"])

    def test_small_batch_direct_one_model_request_with_ordered_evidence(self):
        e = self.make()
        sid = self.submit(e)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual([d["path"] for d in self.requests[0]], FILES)
        self.assertFalse(children(e, sid))
        self.assertEqual(e.status(sid), "done")
        self.assertEqual([p["tool"] for p in e.results(sid)], ["read_file"]*6)
        self.assertEqual(e.events(sid, ("assistant_message",))[0]["payload"]["read_route"], "batch")

    def transcription(self, edit=None, *, strategy="adaptive", mode="auto"):
        from test_auto_delegation import assigned
        request = ("逐份核对材料全文，按文件列出所有编号（CODE），保留原值和顺序。"
                   "每份一行，先写完整文件名和后缀。未读完请说明。")
        values = {name: ["00%04d" % i, "003456", "003456", "001122"] for i, name in enumerate(FILES, 11)}

        def numbered(v):
            return "\n".join("CODE %02d %s" % (i, n) for i, n in enumerate(v, 1))

        def record(messages, tools):
            scope = assigned(messages)
            if scope:
                return {"content": "\n".join(p + " " + "、".join(values[p]) for p in scope)}
            if strategy == "adaptive":
                self.assertEqual(messages[-1]["role"], "user")
                self.assertIn("工作表和页码", messages[-1]["content"])
            rows = []
            for name in FILES:
                data = list(values[name])
                if edit and name == FILES[2]:
                    data = edit(data)
                rows.append("**" + name + "**\n" + numbered(data))
            return {"content": "全部读完，无缺口。\n\n" + "\n\n".join(rows)}

        e = (self.lg_env if self.lg else self.env)([record]*24, mode=mode, subagents={"strategy": strategy})
        for name in FILES:
            e.write(name, numbered(values[name]))
        sid = self.submit(e, request)
        self.assertEqual(e.status(sid), "done")
        self.assertEqual(bool(children(e, sid)), strategy == "groups")
        turns = [sid] + [row["id"] for row in children(e, sid)]
        self.assertEqual(sum(bool(r["ok"] and r["tool"] == "read_file")
                             for session in turns for r in e.results(session)), len(FILES))
        self.assertFalse(any(t in e.types(sid) for t in ("approval_requested", "model_retry", "question")))
        return e.events(sid, ("assistant_message",))[-1]["payload"], values

    def test_row_request_keeps_original_repeated_values_without_more_reads(self):
        for mode in ("auto", "full"):
            with self.subTest(mode=mode):
                answer, values = self.transcription(mode=mode)
                self.assertNotIn("file_warning", answer)
                for name in FILES:
                    expected = " ".join("CODE %02d %s" % (i, n) for i, n in enumerate(values[name], 1))
                    self.assertIn("**" + name + "** " + expected, answer["content"])

    def test_auto_permission_warns_on_missed_repeated_or_transposed_fields_without_retry(self):
        for strategy in ("adaptive", "groups"):
            for why, edit in (("skipped", lambda v: v[:2] + v[3:]),
                              ("duplicated", lambda v: [v[-1]] + v[1:]),
                              ("reordered", lambda v: v[::-1])):
                with self.subTest(strategy=strategy, why=why):
                    answer, _ = self.transcription(edit, strategy=strategy)
                    self.assertIn(FILES[2], answer.get("file_warning", ""))
                    self.assertIn("未核实", answer["content"])
                    self.assertNotIn("无缺口", answer["content"])

    def test_transcription_keeps_pdf_separate_from_other_inputs_if_space_permits(self):
        from agent import delegation
        e = self.make()
        pdf = "影印件.PDF"
        e.write(pdf, "此步只能看文件属性")
        names = [*FILES, pdf, "补交件.json", "补交件.md", "补交件.xml", "补交件.xlsx", "补交件.docx"]
        for name in names[len(FILES)+1:]:
            e.write(name, "内容")
        request = "请逐份核对所有材料全文和原图，按顺序抄录编号原值，每份一行，包含文件名。"
        groups = delegation.partition(e.root, names, request, e.rt.sub_limits())
        self.assertIn([pdf], groups)
        self.assertCountEqual(sum(groups, []), names)
        self.assertEqual(len(sum(groups, [])), len(set(names)))
        for i in range(40):
            more = f"件{i}.txt"
            e.write(more, "输入")
            names.append(more)
        groups = delegation.partition(e.root, names, request, dict(e.rt.sub_limits(), max_tasks=3))
        self.assertCountEqual(sum(groups, []), names)
        self.assertTrue(all(0 < len(g) <= 20 for g in groups))

    def test_multi_column_office_rows_require_all_cells_to_be_explicit_fields(self):
        from agent import visualnotes
        for ext, row in [(".xlsx", "【工作表 行政】\nCODE 01 004400\tCODE 02 005500\n\n【工作表 培训】\nCODE 03 005500"),
                         (".docx", "| CODE 01 004400 | CODE 02 005500 |\n| --- | --- |\n\n〔页脚〕CODE 03 005500")]:
            name = "清单" + ext

            def values(text):
                ordered = {}
                chunks = [(0, text[:16]), (16, text[16:])]
                list(visualnotes._ordered_values(chunks, {"code"}, name, ordered))
                return ordered

            self.assertEqual(values(row), {name: ["004400", "005500", "005500"]})
            for other in ("无效", "日期 004400", "存疑 CODE 01 004400", "004400", "作废"):
                self.assertEqual(values(row.replace("CODE 01 004400", other)), {})

    def test_only_joins_consecutive_requested_labels_without_ambiguous_content(self):
        from agent import visualnotes
        task = {"files": json.dumps(FILES), "text": "核对全文，按顺序抄录每个编号原值，每份一行，写完整文件名。"}
        body = "\n\n".join(name + "\n编号 01 001122\n编号 02 001122" for name in FILES)
        self.assertEqual(visualnotes.join_file_rows(task, body, {}), body.replace("\n编号", " 编号"))
        for v in ("编号 01 001122", "编号 03 001122", "金额 02 001122", "编号 02 001122？", "存疑", "001122"):
            bad = body.replace("编号 02 001122", v)
            self.assertEqual(visualnotes.join_file_rows(task, bad, {}), bad)

    def test_numbered_headings_with_bullets_only_join_known_files_and_exact_fields(self):
        from agent import visualnotes
        task = {"files": json.dumps(FILES), "text": "核对全文，按顺序抄录每个编号原值，每份一行，写完整文件名。"}
        answer = "\n\n".join(f"{i}. **{name}**\n  - 编号 01 001122\n  - 编号 02 001122"
                             for i, name in enumerate(FILES, 1))
        self.assertEqual(visualnotes.join_file_rows(task, answer, {}), answer.replace("\n  - ", " - "))
        for bad in ("- 编号 03 001122", "- 存疑 编号 02 001122", "- 编号 02 001122？", "另一份 编号 02 001122"):
            changed = answer.replace("- 编号 02 001122", bad)
            self.assertEqual(visualnotes.join_file_rows(task, changed, {}), changed)

    def test_indexed_sheet_and_page_lines_retain_names_duplicates_and_serial_order(self):
        from agent import visualnotes
        task = {"files": json.dumps(["表.xlsx", "扫描.pdf"]),
                "text": "逐份核对全文，按原顺序抄录所有交接码（CODE）原值，每份一行，写完整文件名。"}
        for first, second in [("行政表", "培训表"), ("工作表「行政」", "工作表「培训」")]:
            for br in ["\n", "、"]:
                book = [f"{first}：CODE 01 001122、CODE 02 001122", f"{second}：CODE 03 009988"]
                pdf = ["第1页：CODE 01 003344", "第2页：CODE 02 005566"]
                answer = "**表.xlsx**\n" + "\n".join(book) + "\n\n**扫描.pdf**\n" + br.join(pdf)
                joined = visualnotes.join_file_rows(task, answer, {})
                self.assertEqual(joined, "**表.xlsx** " + " ".join(book) + "\n\n**扫描.pdf** "
                                 + br.replace("\n", " ").join(pdf))
                self.assertEqual(visualnotes._row_numbers(joined, "表.xlsx"), ["001122", "001122", "009988"])
                self.assertEqual(visualnotes._row_numbers(joined, "扫描.pdf"), ["003344", "005566"])
                for old, new, heading in [
                        ("行政", "存疑", "表.xlsx"), ("培训", "作废", "表.xlsx"),
                        ("行政", "区域123456", "表.xlsx"), ("03", "04", "表.xlsx"),
                        ("CODE 03", "单号 03", "表.xlsx"), ("CODE 03", "CODE 01", "表.xlsx"),
                        ("培训", "培训？", "表.xlsx"), ("第1页", "第1页存疑", "扫描.pdf"),
                        ("第2页", "第1页", "扫描.pdf"), ("第2页", "另一表", "扫描.pdf"),
                        ("005566", "005566 可能错误", "扫描.pdf"), ("003344", "003344？", "扫描.pdf")]:
                    with self.subTest(old=old, new=new):
                        changed = answer.replace(old, new)
                        self.assertIn("**" + heading + "**\n", visualnotes.join_file_rows(task, changed, {}))

    def test_current_context_headroom_and_recent_partial_read_influence_batching(self):
        from unittest.mock import patch
        for cause in ("context","same_version","replacement"):
            with self.subTest(cause=cause):
                e = self.make()
                sid = e.new_session()
                if cause != "context":
                    e.write(FILES[0], "QA-1234 "*32)
                    from test_subagents import tc
                    e.mock.script.insert(0, tc(("read_file", {"path":FILES[0], "max_chars":200})))
                e.rt.submit(sid, "准备核对")
                self.assertTrue(e.rt.wait_idle(sid, 12))
                if cause != "context":
                    self.assertIn("next_offset", e.results(sid)[0]["content"])
                if cause == "replacement":
                    e.write(FILES[0], "另一份新短件")
                with patch.object(e.rt, "context_usage", return_value={
                        "limit":24000, "used":23998 if cause=="context" else 2000}):
                    e.rt.submit(sid, REQUEST, files=FILES)
                    self.assertTrue(e.rt.wait_idle(sid, 14))
                self.assertEqual(bool(children(e, sid)), cause!="replacement")

    def test_large_or_explicit_keeps_scoped_groups(self):
        for label in ("large", "explicit", "strategy", "complex", "many"):
            with self.subTest(label=label):
                e = self.make(subagents={"strategy": "groups" if label == "strategy" else "adaptive"})
                names, prompt = list(FILES), REQUEST
                if label == "large":
                    e.write(FILES[1], "一" * 2600)
                if label == "many":
                    for i in range(6, 20):
                        names.append(f"续页{i}.txt")
                        e.write(names[-1], "内容")
                if label == "explicit":
                    prompt = "请多个子代理分头逐份阅读这些交接记录。"
                if label == "complex":
                    prompt = "逐份深入分析全部材料，独立审计风险并提出建议。"
                sid = self.submit(e, prompt, names)
                subs = children(e, sid)
                self.assertGreater(len(subs), 1)
                self.assertCountEqual([f for child in subs for f in child["meta"]["auto_files"]], names)

    def test_no_automatic_dispatch_if_employee_limits_scope_or_disables_auto(self):
        for text, kwargs in [(REQUEST, {"subagents": {"auto_split": False}}),
                             ("请先只看第一份材料，剩余的等我确认。", {}),
                             ("逐份核对编号，确认后删除其他材料", {}),
                             (REQUEST, {"mode": "manual"}), (REQUEST, {"tools": {"max_parallel": 1}})]:
            with self.subTest(text=text, kwargs=kwargs):
                e = self.make(**kwargs)
                sid = self.submit(e, text)
                self.assertFalse(any(p["tool"] == "read_file" for p in e.results(sid)))
                if not kwargs.get("tools"):
                    self.assertFalse(children(e, sid))

    def test_never_credits_short_partial_read_of_compressed_document(self):
        try:
            from docx import Document
        except ImportError:
            self.skipTest("python-docx 不可用")
        import os
        names = [*FILES[:-1], "压缩长文.docx"]
        e = self.make()
        d = Document()
        d.add_paragraph("内容重复 " * 4200 + "末尾编号 913545")
        d.save(os.path.join(e.root, names[-1]))
        sid = self.submit(e, "逐份核对所有材料全文，读不到的地方说明。", names)
        from agent.traceview import project
        info = project(e.rt.store, sid)
        self.assertFalse(children(e, sid))
        self.assertTrue(any(f["gap"] for f in info["files"]), info["files"])
        self.assertNotIn("913545", str(self.requests))


@unittest.skipUnless(HAS_LG, LG_SKIP)
class GraphAdaptive(Adaptive):
    lg = True
