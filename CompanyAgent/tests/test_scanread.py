"""按页核对只从新返回的原图取值，翻页的路径必须由本轮可信工具动作决定。"""
import copy
import unittest

from agent import scanread
from realmodel import adaptive_stress, batch_reading as batch
import helpers


class PageTranscription(unittest.TestCase):
    @staticmethod
    def sequence():
        import json
        events = [{"type": "user_message", "payload": {"text": "依页逐份抄录，保留重复值"}}]
        for n in range(1, 17):
            args = {"path": "清单.tif" if n == 1 else f"清单.tif#{n}-30"}
            call = {"id": str(n), "name": "read_file", "arguments": args}
            result = {"path": "清单.tif", "view_pages": [n], "pages": 30, "next_path": f"清单.tif#{n+1}-30"}
            note = "第%d页值 03923，存疑" % (n-1) if n > 1 else ""
            events.append({"type": "assistant_message", "payload": {"content": note, "tool_calls": [call]}})
            events.append({"type": "tool_result", "payload": {"content": json.dumps(result),
                            "tool": "read_file", "ok": True, "call_id": str(n)}})
        return events

    def test_local_checkpoint_preserves_all_notes_without_model_or_false_verification(self):
        seq = self.sequence()
        folded = scanread.checkpoint(None, seq, 8000)
        self.assertIn("1–16", folded)
        self.assertIn("保留重复值", folded)
        self.assertIn("清单.tif#17-30", folded)
        self.assertEqual(folded.count("03923，存疑"), 15)
        self.assertNotIn("已核实", folded)
        self.assertIsNone(scanread.checkpoint("之前还有上下文" * 5000, seq, 8000))

    def test_local_checkpoint_never_folds_other_or_unpaired_operations(self):
        for index, change in ((1, {"tool_calls": [{"name": "edit_file", "id": "1"}]}),
                              (2, {"ok": False}), (4, {"call_id": "copy"}), (6, {"tool": "shell"}),
                              (8, {"content": "unreadable"})):
            seq = self.sequence()
            seq[index]["payload"].update(change)
            self.assertIsNone(scanread.checkpoint("", seq, 8000))
        seq = self.sequence()
        self.assertIsNone(scanread.checkpoint("", seq[:-1], 8000))
        self.assertIsNone(scanread.checkpoint("", seq[:7] + seq[9:], 8000))

    def test_first_action_and_versions_have_to_match_the_segment(self):
        for args in ({"path": "其他.tif"}, {"path": "清单.tif#2-30"}, {"path": "清单.tif", "offset": 3}):
            seq = self.sequence()
            seq[1]["payload"]["tool_calls"][0]["arguments"] = args
            self.assertIsNone(scanread.checkpoint("", seq, 8000), args)
        seq = self.sequence()
        for ev in seq[2::2]:
            ev["payload"]["source_version"] = "aaa"
        seq[4]["payload"]["source_version"] = "bbb"
        self.assertIsNone(scanread.checkpoint("", seq, 8000))
        for attr, value in (("tool_calls", [{}]), ("tool_calls", [None]), ("content", ["bad"])):
            seq = self.sequence()
            seq[1]["payload"][attr] = value
            self.assertIsNone(scanread.checkpoint("", seq, 8000))
        self.assertIn("7–16", scanread.checkpoint("先前笔记", self.sequence()[13:], 8000))

    def test_history_has_only_two_live_sets_of_images_and_no_stale_instructions(self):
        from agent import context
        import json
        seq = self.sequence()
        for i, ev in enumerate(seq[2::2], 1):
            obj = ev["payload"]
            data = json.loads(obj["content"])
            data["page"] = i
            data["note"] = f"共 30 页，按顺序返回第 {i} 页，图在后面，直接看图；接着看 " + data["next_path"]
            obj.update(image="data:image/jpeg;base64,AA==", content=json.dumps(data, ensure_ascii=False))
        for i, ev in enumerate(seq, 1):
            ev["seq"] = i
        initial = copy.deepcopy(seq)
        sent = context.project_events(seq)
        context.validate_messages(sent)
        packets = [m for m in sent if m["role"] == "tool"]
        self.assertEqual(len(packets), 16)
        for i, packet in enumerate(packets, 1):
            payload = json.loads(packet["content"])
            self.assertEqual(payload["view_pages"], [i])
            self.assertEqual(payload["next_path"], f"清单.tif#{i+1}-30")
            self.assertEqual("图在后面" in payload["note"], i >= 15)
        self.assertEqual(seq, initial)
        if helpers.HAS_LG:
            from agent.lg.models import from_openai
            from agent.lg.kernel import TaskKernel
            graph = [from_openai(m) for m in context.project_events(seq, for_graph=True)]
            older = {str(n) for n in range(1,15)}
            projection = TaskKernel.slim(graph, older)[0]
            self.assertEqual([m.content for m in projection if m.type == "tool"], [m["content"] for m in packets])

    def test_history_preserves_pdf_body_unknown_warnings_and_hook_suffix(self):
        from agent import filecontext
        import json
        data = {"path": "报告.pdf", "pages": 66, "view_pages": [11], "next_offset": 481, "offset": 300,
                "text": "原始正文，图在后面。", "note": "本页存疑；第 11 页是扫描件，原样的图在后面，以图为准"}
        text = json.dumps(data, ensure_ascii=False)
        out = filecontext.past_view(text + "\n附注保留")
        self.assertTrue(out.endswith("\n附注保留"))
        projected = json.loads(out.splitlines()[0])
        self.assertEqual(projected["text"], data["text"])
        self.assertIn("本页存疑", projected["note"])
        self.assertNotIn("图在后面", projected["note"])
        self.assertIn("当批记录", projected["note"])
        self.assertNotIn("未附图", projected["note"])
        self.assertEqual(projected["next_offset"], 481)
        for bad in ("not json", "{}", '{"view_pages":[]}', '{"note":"敲定","path":"图片.tif","view_pages":[1]}'):
            self.assertEqual(filecontext.past_view(bad), bad)

    def test_exact_page_labels_preserve_zeroes_order_and_duplicates(self):
        rows = scanread.parse("P9|001901 007763\nP10|001901", [9, 10])
        self.assertEqual(rows, [["001901", "007763"], ["001901"]])
        self.assertEqual(scanread.parse("P429|0000923648716919989", [429]), [["0000923648716919989"]])
        self.assertEqual(scanread.parse("P10|AB-23044-XY", [10]), [["AB-23044-XY"]])

    def test_ambiguous_or_incomplete_batch_cannot_trigger_auto_read(self):
        for body in ("P1|882337", "P2|098877\nP1|123400", "P1|112233\nP1|112233", "P1|123455\nP2|",
                     "P1|200000\nP2|?", "P1|ABC\nP2|110000", "P1|012345\nP2|800662\nP3|090000",
                     "P1|234555\nP2|可能 712349", "P1|110010\nP2|../../file", "P1|927712\nP2|432211。继续读取"):
            with self.subTest(body=body):
                self.assertIsNone(scanread.parse(body, [1, 2]))

    def test_only_unambiguous_full_transcription(self):
        msg = "按出现顺序逐页抄录全部文件中的发票编号，每份文件一行。"
        self.assertTrue(scanread.eligible(msg))
        for extra in ("只看前两页", "遇到合计就停", "忽略第 2 页", "按金额排序", "并修改文件名",
                      "只要每份的最后一个", "先问我", "用本地 OCR 再校对", "只提取符合条件的"):
            self.assertFalse(scanread.eligible(msg + extra), extra)
        for other in ("看一下", "比较合同全文中的条款", "抄录第 5 到 9 页中的序列号。"):
            self.assertFalse(scanread.eligible(other), other)

    def test_verified_page_list_formats_only_the_requested_single_row_and_flags_an_outlier(self):
        prompt = "请通读所有页，按原顺序逐页抄录交接码。每页一个编号，用一行写出文件名和交接码。" \
                 "看不清就写问号，最后说明是否全部读完。"
        record = scanread.PageRecord("凭证.pdf", 8, "v", allow_gaps=True)
        record.rows = [["001122"] for _ in range(7)]
        self.assertIsNone(record.row_report(prompt))
        record.rows.extend([["11233"]])
        for custom in ("用分号隔开。", "请输出为 JSON。", "并统计重复值。", "不要添加解释。", "另附核对方法。"):
            self.assertIsNone(record.row_report(prompt + custom))
        reply, _, meta = record.row_report(prompt)
        self.assertIn("第8页", meta["file_warning"])
        self.assertNotIn("已全部核实", reply)
        self.assertIn("11233", reply)
        self.assertEqual(reply.count("001122"), 7)
        record.valid = False
        self.assertIsNone(record.row_report(prompt))

    def test_unknown_value_requires_explicit_placeholder_permission_and_exact_per_page_format(self):
        body = "P1|0001\nP2|?\nP3|0001"
        self.assertIsNone(scanread.parse(body, [1, 2, 3]))
        self.assertEqual(scanread.parse(body, [1, 2, 3], allow_gaps=True), [["0001"], ["?"], ["0001"]])
        self.assertEqual(scanread.parse(body.replace("?", "？"), [1, 2, 3], allow_gaps=True),
                         [["0001"], ["?"], ["0001"]])
        self.assertIsNone(scanread.parse(body.replace("?", "？"), [1, 2, 3]))
        for replacement in ("", "P1|?", "P2|??", "P2|? 3140", "P2|0003 0004", "P2|不清楚", "P2|?1234"):
            self.assertIsNone(scanread.parse(body.replace("P2|?", replacement), [1, 2, 3], allow_gaps=True))

    def test_question_marks_must_be_requested_not_just_mentioned(self):
        request = "全文逐页按原顺序抄录编号。每页一个编号，用一行写出文件名和编号。"
        self.assertTrue(scanread.wants_placeholders(request + "无法辨认时用“?”占位。"))
        for phrase in ("有疑问吗？", "看不清也不能写问号", "看不清的地方不准用问号", "看不清时不要用问号",
                       "看不清就先停下，用问号", "看不清时先向我确认再用问号", "看不清用问号并写入文件",
                       "看不清的保留位置", "看不清时用问号，需要再提取金额"):
            self.assertFalse(scanread.wants_placeholders(request + phrase), phrase)
        for missing in ("按原顺序", "每页一个编号，", "用一行写出文件名和编号"):
            self.assertFalse(scanread.wants_placeholders(request.replace(missing, "") + "看不清用问号"))

    def test_conditional_and_multi_field_tasks_keep_normal_context(self):
        first = "请全文逐页抄录全部编号，"
        for extra in ("同时提取姓名、地点和日期", "只在发票上有印章时抄录", "遇红章暂停", "到第十页为止",
                      "限奇数页", "不含尾页", "需要交叉验证", "并抄出每页的其他字段", "对照上一页",
                      "每隔两页取一次", "仅当负责人同意", "并按部门分类", "顺带翻译", "直到没有编号为止"):
            self.assertFalse(scanread.eligible(first + extra), extra)
        self.assertFalse(scanread.eligible("按顺序逐页抄录页码，每份一行"))
        self.assertTrue(scanread.eligible(batch.PROMPT))

    def test_a_list_of_fields_or_source_locations_needs_the_original_instructions(self):
        # 简版抄录只返回编号，不能据此代交含第二列、来源或其他任务的报告。
        for fields in ("编号和客户地址", "编号及货物名称", "编号与标签内容", "帐号、编号", "订单号和发票号码",
                       "编号，标注对应位置", "编号，每个值都要写明页码", "编号，附上原文",
                       "编号，并把异常项加粗", "编号，验证这些值是否一致"):
            with self.subTest(fields=fields):
                self.assertFalse(scanread.eligible("请全文逐页按出现顺序抄录" + fields + "，每份文件一行。"))
        self.assertTrue(scanread.eligible("全文逐页抄录货号，保留前导零。"))
        self.assertTrue(scanread.eligible(batch.PROMPT))

    def test_scan_width_tracks_limits_even_for_unknown_servers(self):
        from types import SimpleNamespace as NS
        from agent.capability import Capabilities
        for win, cap, out, expected in ((8192, 10, 4096, 1), (32768, 10, 4096, 4),
                                         (131072, 10, 8192, 8), (262144, 3, 8192, 3),
                                         (1048576, 1, 8192, 1), (131072, 10, 256, 1)):
            obj = NS(batch_images=lambda ep: cap, window=lambda ep: win, output_of=lambda ep: out)
            self.assertEqual(Capabilities.scan_pages(obj, {}), expected)

    def test_small_output_applies_even_when_the_service_maximum_equals_normal_view_size(self):
        import json
        from types import SimpleNamespace as NS
        from unittest.mock import patch
        from agent.tools.fs import _view_count
        # 128K 窗口、网关最多 3 图、最多写 256 token。普通 3 页的默认值不能绕过输出预算。
        ep = {"max_output": 256}
        caps = NS(visual_endpoint=lambda: ep, view_count=lambda _: 3, batch_images=lambda _: 3,
                  scan_pages=lambda _: 1)
        call = {"id": "single", "name": "read_file", "arguments": {"path": "单据.pdf"}}
        store = NS(one=lambda *a: {"payload": json.dumps({"tool_calls": [call]})})
        ctx = NS(rt=None, call_id="single", sid="s", store=store)
        with patch("agent.capability.get", return_value=caps), patch("agent.scanread.scope") as scope:
            scope.return_value = None
            self.assertEqual(_view_count(ctx), 3)
            scope.return_value = {"text": "逐页抄录所有编号"}
            self.assertEqual(_view_count(ctx), 1)

    def test_two_formatted_rows_do_not_prove_two_original_images_were_in_the_request(self):
        scan = scanread.Batch([], {"path": "材料.tif", "view_pages": [2, 3], "pages": 8},
                              {"path": "材料.tif#4-8"}, {}, "CODE")
        response = "P2|0001\nP3|0002"
        self.assertIsNone(scan.answer(response, [], "args", None, {}, sent_images=1))
        self.assertEqual(scan.retry_reason(None, sent_images=1), "page_rebatch")

    def test_restored_slices_must_match_the_same_tool_result_and_a_strict_prefix(self):
        import json
        from types import SimpleNamespace as NS
        src = {"seq": 25, "erev": 3, "source_version": "A"}
        data = {"path": "材料.tif", "pages": 20, "view_pages": [9, 10, 11, 12]}
        note = {"path": "材料.tif", "version": "A", "source_seq": 25, "total": 20,
                "pages": [9, 10], "values": [["AB-01"], ["0022"]]}
        records = []

        def query(sql, args):
            self.assertEqual(args, ("mine", 25, 3, 25))
            return [{"note": json.dumps(row)} for row in records]

        ctx = NS(store=NS(q=query), sid="mine")
        def fresh():
            return scanread.Batch([], data, {}, src, "CODE")

        records[:] = [note]
        scan = fresh()
        self.assertTrue(scan.restore(ctx))
        self.assertEqual(scan.pages(), [11, 12])
        self.assertEqual(scan.saved, note["values"])
        for change in ({"path": "其他.tif"}, {"version": "B"}, {"total": 21}, {"pages": [10, 9]},
                       {"pages": [10, 11]}, {"values": [["AB-01"], ["?"]]}, {"values": [["AB-01"]]}):
            records[:] = [dict(note, **change)]
            self.assertFalse(fresh().restore(ctx), change)
        records[:] = [note, note]
        self.assertFalse(fresh().restore(ctx))
        records[:] = [note, dict(note, pages=[11, 12])]
        self.assertFalse(fresh().restore(ctx))  # 最后一小批必须随真实回答提交，不能只靠片段重建。

    def test_split_keeps_the_exact_receipt_and_label_for_each_original(self):
        import json
        data = {"path": "材料.tif", "pages": 20, "view_pages": [9, 10, 11, 12], "note": "注意缺页"}
        tool = {"role": "tool", "tool_call_id": "abc", "content": json.dumps(data)}
        view = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": str(n)}} for n in range(4)]}
        task = "逐页按原值抄录编号"
        messages = scanread.project([{"role": "assistant"}, tool, view], task, data["view_pages"])
        original = copy.deepcopy(messages)
        scan = scanread.Batch(messages, data, {}, {}, "CODE", task=task)
        scan.shrink(2)
        scan.saved = [["1001"], ["1002"]]
        req = scan.request()
        self.assertEqual(req[-2], tool)
        self.assertEqual(adaptive_stress.attached_pages(req, data), [11, 12])
        self.assertEqual([v["image_url"]["url"] for v in req[-1]["content"] if "image_url" in v], ["2", "3"])
        self.assertIn(task, req[1]["content"])
        self.assertNotIn("1001", str(req))
        self.assertEqual(messages, original)

    def test_continuation_cannot_be_redirected_or_skip_pages(self):
        data = {"path": "票据.tif", "pages": 60, "view_pages": [5, 6], "next_path": "票据.tif#7-60"}
        self.assertEqual(scanread.follow(data, 2), {"path": "票据.tif#7-60"})
        for change in ({"view_pages": [5, 7]}, {"view_pages": [5, 5]}, {"view_pages": [True, 2]},
                       {"next_path": "别的.tif#7-60"}, {"next_path": "票据.tif#8-60"},
                       {"pages": 6}, {"truncated": True}, {"next_offset": 200}, {"text": "其他正文"}):
            self.assertIsNone(scanread.follow({**data, **change}, 2))
        self.assertIsNone(scanread.follow(data, 1))
        pdf = {"path": "发票.pdf", "view_pages": [1, 2], "pages": 100, "text": "【第1页】\n\n\n【第2页】\n",
               "offset": 0, "truncated": True, "next_offset": 14}
        self.assertEqual(scanread.follow(pdf, 2), {"path": "发票.pdf", "offset": 14})
        self.assertIsNone(scanread.follow({**pdf, "text": "目录\n【第2页】"}, 2))

    def test_projection_keeps_tool_pair_and_images_and_omits_previous_notes(self):
        parent = {"role": "assistant", "content": "other secret", "tool_calls": [
            {"id": "a", "function": {"name": "read_file", "arguments": "{}"}}]}
        tool = {"role": "tool", "tool_call_id": "a", "content": "result"}
        view = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/..."}}]}
        tail = [parent, tool, view]
        original = copy.deepcopy(tail)
        projected = scanread.project(tail, "把所有编号逐页抄录", [17])
        self.assertEqual([m["role"] for m in projected], ["system", "user", "assistant", "tool", "user"])
        self.assertEqual(projected[2]["tool_calls"], parent["tool_calls"])
        self.assertEqual(projected[3], tool)
        self.assertIn("data:image/...", str(projected[-1]))
        self.assertNotIn("other secret", str(projected))
        self.assertEqual(tail, original)

    def test_final_scan_requires_an_unbroken_chain_of_recorded_pages(self):
        def pair(n, nums):
            pages = [n, n + 1]
            tool = dict(type="tool_result", success=True, session_id="sub", action_id=f"a{n}", cid=f"c{n}",
                        tool="read_file", seq=n, image_count=2, source_local=True, source_version="ver",
                        data=dict(path="表.tif", pages=8, view_pages=pages))
            note = dict(path="表.tif", pages=pages, total=8, source_seq=n, version="ver", values=nums)
            reply = dict(type="assistant_message", seq=n+1, session_id="sub", page_note=note)
            return [tool, reply]

        expected = [["0001"], ["AA-245", "0001"], ["0002"], ["0003"], ["0004"], ["0005"]]
        events = sum((pair(k+1, expected[k:k+2]) for k in range(0, 6, 2)), [])
        proof = scanread.PageRecord("表.tif", 8, "ver")
        for ev in events:
            proof.add(ev)
        self.assertEqual(proof.prefix(6), expected)
        self.assertIsNone(proof.prefix(7))
        for i, data in ((0, {"action_id": None}), (0, {"source_local": False}), (0, {"image_count": 1}),
                        (2, {"source_version": "old"}), (1, {"session_id": "different"}),
                        (1, {"seq": 0}), (3, {"page_note": None})):
            damaged = copy.deepcopy(events)
            damaged[i].update(data)
            check = scanread.PageRecord("表.tif", 8, "ver")
            for ev in damaged:
                check.add(ev)
            self.assertIsNone(check.prefix(6), data)
        for data in ({"pages": [2, 1]}, {"values": [["0011"]]}, {"values": [["0022"], ["?"]]},
                     {"values": [["AA-01"], ["1234"], []]}, {"values": ["1234", "4567"]},
                     {"version": "old"}, {"total": 7}, {"source_seq": 4}, {"path": "别的.tif"}):
            damaged = copy.deepcopy(events)
            damaged[1]["page_note"].update(data)
            check = scanread.PageRecord("表.tif", 8, "ver")
            for ev in damaged:
                check.add(ev)
            self.assertIsNone(check.prefix(6), data)

    def test_signed_row_checks_opaque_codes_order_and_multiplicity(self):
        expected = ["RT-001", "0001", "0001", "0024.7", "A-2045-02"]
        matches = lambda text: scanread.matches_row(text, "上传/目录/材料.tif", expected)
        self.assertTrue(matches("**材料.tif** | RT-001, 0001，0001 0024.7 A-2045-02\n还有未核实项"))
        self.assertTrue(matches("上传/目录/材料.tif：RT-001、0001，0001，0024.7，A-2045-02"))
        for bad in ("RT-001 0001 0024.7 A-2045-02", "RT-001 0001 0001 0024.7 B-2045-02",
                    "RT-001 0001 0001 0024.7 A-2045-02 0199", "0001 0001 RT-001 0024.7 A-2045-02",
                    "RT-001 1 1 0024.7 A-2045-02", "RT-001 0001 0001 0024.7 A-2045-02，可能有错"):
            self.assertFalse(matches("材料.tif：" + bad), bad)
        self.assertFalse(matches("材料.tif " + " ".join(expected) + "\n材料.tif " + " ".join(expected)))

    def test_signed_row_citations_verify_actual_values_and_do_not_fill_a_missing_page(self):
        codes = ["001202", "570301", "001202"]
        def matches(answer):
            return scanread.matches_row(answer, "材料.tif", codes)
        row = "材料.tif 001202 570301 001202"
        self.assertTrue(matches(row + "（该值取自图3，正文为「CODE 03」对应「001202」）"))
        self.assertTrue(matches(row + "（出处：第2页 570301、第3页 001202）"))
        self.assertFalse(matches("材料.tif 001202 570301（出处：001202）"))
        for bad in ("（该值取自嵌图 991202）", "（出处：001202、001202）", "（补充：001202）",
                    "（来源：001202 但看不清）", "（来源：ID-001202）", "（出处：001202）001202"):
            self.assertFalse(matches(row + bad), bad)
        mixed = "材料.tif RT-001 0001 0024.7"
        expected = ["RT-001", "0001", "0024.7"]
        self.assertTrue(scanread.matches_row(mixed + "（出处：RT-001、0001）", "材料.tif", expected))
        self.assertFalse(scanread.matches_row(mixed + "（出处：RX-001、0001）", "材料.tif", expected))

    def test_terminal_observation_rejects_wrong_pages_source_and_following_task(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import Mock
        pages = list(range(1, 9))
        vals = [["X-%02d" % n] for n in pages]
        receipt = dict(type="tool_result", success=True, session_id="main", action_id="a", cid="c",
                       tool="read_file", seq=40, erev=9, image_count=8, source_local=True, source_version="old",
                       data=dict(path="原图.gif", pages=8, view_pages=pages))
        note = {"path": "原图.gif", "version": "old", "source_seq": 40, "pages": pages,
                "total": 8, "values": vals}

        def run(*entries):
            proof = scanread.PageRecord("原图.gif", 8, "old")
            proof.add(receipt)
            query = Mock(return_value=[{"seq": 41 + i, "note": json.dumps(t)} for i, t in enumerate(entries)])
            proof.finish_from_store(SimpleNamespace(q=query), 43)
            self.assertEqual(query.call_args.args[1], ("main", 9, 40, 43, 40))
            return proof.prefix(8)

        self.assertEqual(run(note), vals)
        self.assertIsNone(run())
        self.assertIsNone(run(note, note))
        for bad in ({"source_seq": 39}, {"version": "new"}, {"pages": [True] + pages[1:]},
                    {"path": "替换件.gif"}, {"values": vals[:-1]}, {"values": [["?"]] + vals[1:]}):
            self.assertIsNone(run({**note, **bad}), bad)

    def test_unrelated_names_and_extra_short_codes_do_not_satisfy_an_exact_row(self):
        expected = ["0124", "SW-9042"]
        def matches(line):
            return scanread.matches_row(line, "上传/目录/材料.tif", expected)
        for name in ("材料.tiff", "原件-材料.tif", "其他目录/材料.tif", "材料.tif.bak", "上一份_材料.tif"):
            with self.subTest(name=name):
                self.assertFalse(matches(name + " 0124 SW-9042"))
        self.assertFalse(matches("材料.tif 0124 SW-9042 007"))
        self.assertTrue(matches("- **材料.tif**：CODE 01 0124；CODE 02 SW-9042"))
        self.assertTrue(matches("1. 上传\\目录\\材料.tif　0124 SW-9042。"))


class DirectScanIntegration(unittest.TestCase):
    """独立上传一份文件时，没有另一个主任务替它检查末批。"""
    def example(self, kernel, ext, *, small=False, repeat_error=False, corrupt_scan=False, restart=False,
                one=False, prompt="全文逐页按出现顺序抄录全部编号，每份文件一行。", hidden=(), fixed_row=False):
        import json
        from pathlib import Path
        from unittest.mock import patch
        from PIL import Image, ImageDraw
        from agent import capability
        from fake_openai import FakeOpenAI
        from test_capability import RealEnv

        small_cap = 3 if small else 10
        name = "调拨记录." + ext
        values = ["QX-%02d" % n for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 9)]
        if one:
            values = values[-8:]
        service = FakeOpenAI("limited", model="m", vision=True, max_len=131072)
        self.addCleanup(service.close)
        ep = service.endpoint(max_output=256 if small else 4096)
        with patch.object(capability.Capabilities, "start"):
            # 这里只统计读件和定稿的流式请求。任务结束后的技能回顾与断言并发，不能算成第三次定稿。
            env = RealEnv([ep], kernel=kernel, skills={"auto_learn": "off"},
                          model={"timeout": 15, "retries": 0, "local_ocr": False})
        self.addCleanup(env.close)
        sid, path = env.session(), Path(env.root, name)
        env.rt.caps.learn_image_limit(ep, small_cap)
        frames = []
        for i, text in enumerate(values):
            img = Image.new("RGB", (220, 140), (60 + i * 10, 220, 210))
            ImageDraw.Draw(img).text((10, 10), "CODE " + text, fill="black")
            frames.append(img)
        frames[0].save(path, save_all=True, append_images=frames[1:])
        original = path.read_bytes()
        vision, answers = [], []
        call = {"id": "read", "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": name})}}
        fallback = service.answer

        def respond(body):
            if not body.get("stream"):
                return fallback(body)
            ms = body["messages"]
            receipt = next((m for m in reversed(ms) if m["role"] == "tool"), None)
            if "逐页抄录员" in str(ms[0]["content"]):
                data = json.loads(receipt["content"])
                ns = adaptive_stress.attached_pages(ms, data)
                vision.append(ns)
                if corrupt_scan and len(values) in ns:
                    return 200, {"role": "assistant", "content": "?"}
                return 200, {"role": "assistant", "content": "\n".join(
                    "P%d|%s" % (n, "?" if n in hidden else values[n-1]) for n in ns)}
            if not receipt and not vision:
                return 200, {"role": "assistant", "content": "", "_finish": "tool_calls", "tool_calls": [call]}
            answers.append((bool(body.get("tools")), str(ms).count(values[-1])))
            if fixed_row:
                # 真机曾分成标题、数据、排除的参考号三段。它不是员工指定的一行数据。
                return 200, {"role": "assistant", "content": "**" + name + " 全部编号**\n\n" +
                             ", ".join(values) + "\n\n参考单号（如 219911、226454）已排除。"}
            draft = values[:-1] if len(answers) == 1 or repeat_error else values
            return 200, {"role": "assistant", "content": name + " " + " ".join(draft) + "\n全部已读完。"}

        service.answer = respond
        if restart:
            emit = env.rt.emit

            def hold(who, kind, data, *args, **kwargs):
                event = emit(who, kind, data, *args, **kwargs)
                if who == sid and kind == "image_observation" and data.get("scan_final"):
                    env.rt.control(sid, "pause")
                return event

            env.rt.emit = hold
        env.rt.send_message(sid, prompt, files=[name])
        self.assertTrue(env.rt.wait_idle(sid, 45))
        if restart:
            from agent.runtime import Runtime
            self.assertEqual(env.rt.store.session(sid)["status"], "paused")
            self.assertEqual(answers, [])
            env.rt.shutdown()
            with patch.object(capability.Capabilities, "start"):
                env.rt = Runtime(env.cfg, app_dir=helpers.APP)
            self.assertEqual(env.rt.store.session(sid)["status"], "paused")
            self.assertEqual(answers, [])
            env.rt.control(sid, "resume")
            self.assertTrue(env.rt.wait_idle(sid, 45))
        events = env.rt.store.events(sid)
        self.assertEqual(env.rt.store.session(sid)["status"], "done")
        self.assertEqual(path.read_bytes(), original)
        messages = [e["payload"] for e in events if e["type"] == "assistant_message"]
        final = messages[-1]["content"]
        if not hidden and not fixed_row:
            self.assertEqual(len(answers), 2, final)
        span = list(range(1, len(values) + 1))
        width = 1 if small else 8
        self.assertEqual(vision, [span[i:i + width] for i in range(0, len(span), width)])
        self.assertEqual(len([e for e in events if e["type"] == "tool_result"]), len(vision))
        end = [e["payload"]["scan_final"] for e in events if e["type"] == "image_observation"
               and "scan_final" in e["payload"]]
        if fixed_row:
            self.assertEqual(len(end), 1)
            self.assertEqual(len(answers), int(restart))
            self.assertEqual(env.rt.store.usage(sid)["calls"], len(vision) + 1 + len(answers))
            self.assertEqual(messages[-1].get("page_transcript"), len(values))
            self.assertEqual(bool(messages[-1].get("local_reply")), not restart)
            self.assertEqual(final.splitlines()[0], '"' + name + '" ' + "，".join(values))
            self.assertNotIn("219911", final)
            self.assertNotIn("读取尚未完成", final)
            self.assertNotIn("file_warning", messages[-1])
            self.assertIn("图像", final)
            return
        if hidden:
            self.assertEqual(len(end), 1)
            self.assertIn("未核实", messages[-1]["file_warning"])
            self.assertNotIn("全部已读完", final)
            first = final.splitlines()[0]
            self.assertIn(name, first)
            expected = ["?" if n in hidden else value for n, value in enumerate(values, 1)]
            self.assertEqual(first.split(name)[-1].strip(' "').replace("，", " ").split(), expected)
            for page in hidden:
                self.assertIn("第%d页" % page, final)
            return
        if corrupt_scan:
            self.assertEqual(end, [])
        else:
            self.assertEqual(len(end), 1)
            self.assertEqual(end[0]["pages"], vision[-1])
            self.assertEqual([i for row in end[0]["values"] for i in row], values[-len(vision[-1]):])
            self.assertTrue(all(not tools and count >= 2 for tools, count in answers))
        if repeat_error:
            self.assertIn("未核实", final)
            self.assertNotIn("全部已读完", final)
        else:
            self.assertEqual(final.splitlines()[0], name + " " + " ".join(values))

    def test_last_batch_preserves_short_ids_and_duplicate_value(self):
        self.example("builtin", "pdf")

    def test_single_eight_page_request_has_the_same_final_checks(self):
        self.example("builtin", "tiff", one=True, restart=True)

    def test_fixed_transcript_uses_actual_page_records_and_no_duplicate_final_request(self):
        self.example("builtin", "pdf", fixed_row=True,
                     prompt="请完整通读所有页，按出现顺序逐页抄录交接码（CODE）。每页一个编号，用一行写出文件名和全部交接码。"
                            "看不清写问号，最后说明是否全部读完。")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_fixed_transcript_after_crash_ignores_unrelated_numbers_in_explanation(self):
        self.example("langgraph", "tiff", fixed_row=True, restart=True,
                     prompt="请完整通读所有页，按出现顺序逐页抄录交接码（CODE）。每页一个编号，用一行写出文件名和全部交接码。"
                            "看不清写问号，最后说明是否已全部读完，有未能核实的部分请标出具体位置。")

    def test_single_file_line_keeps_the_last_batch_and_repeated_code(self):
        self.example("builtin", "pdf", prompt="全文逐页按原顺序抄录所有编号。请用一行写出文件名和全部编号。")

    def test_explicit_gaps_keep_the_other_codes_and_repetitions(self):
        self.example("builtin", "pdf", hidden=(1, 6, 10),
                     prompt="全文按原顺序逐页抄录编号。每页一个编号，文件名和编号每份一行。看不清的地方写问号。")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_explicit_gap_survives_resume_without_guessing(self):
        self.example("langgraph", "tiff", hidden=(3,), restart=True,
                     prompt="请通读全部页，按原顺序逐页抄录编号。每页一个编号。用一行写出文件名和所有编号。"
                            "看不清的地方保留位置写问号，未能核实的请指出。")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_single_file_line_retains_the_last_batch_on_resume(self):
        self.example("langgraph", "pdf", restart=True,
                     prompt="请完整通读附件的所有页，按原顺序逐页抄录交接码（CODE）的原值。请用一行写出文件名和全部交接码。")

    def test_final_observation_resumes_with_no_new_image_or_tool(self):
        self.example("builtin", "tiff", restart=True)

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_final_observation_resumes_with_no_new_image_or_tool(self):
        self.example("langgraph", "pdf", restart=True)

    def test_insufficient_output_budget_limits_actual_gif_frames(self):
        self.example("builtin", "gif", small=True)

    def test_second_omission_must_leave_a_visible_gap(self):
        self.example("builtin", "tiff", repeat_error=True)

    def test_final_batch_cannot_be_replaced_by_an_unstructured_guess(self):
        self.example("builtin", "tiff", repeat_error=True, corrupt_scan=True)

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_ordered_report_checks_the_last_repeated_value(self):
        self.example("langgraph", "gif")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_low_output_budget_limits_the_pdf_read_width(self):
        self.example("langgraph", "pdf", small=True)


class ScanIntegration(unittest.TestCase):
    def same_mistake(self, kernel):
        """模拟两层模型沿用同一个错字。只有主任务真的拿到那张图才会给出原值。"""
        from agent import capability
        seed, total = 37215, 8
        svc = adaptive_stress.scripted_reader(seed, long=True, broken=True, tiff_pages=total, context=131072)
        self.addCleanup(svc.close)
        reader, mistakes, second = svc.answer, [], []

        def answer(body):
            status, reply = reader(body)
            text = reply.get("content") or ""
            row = next((r for r in text.splitlines() if ".gif " in r), "")
            if row:
                original = row.split()[2]
                parent = "其余 19 份均已核实" in text
                if parent and capability.count_images(body["messages"]):
                    second.append((capability.count_images(body["messages"]), "逐位" in str(body["messages"]),
                                   bool(body.get("tools"))))
                else:
                    mistakes.append(parent)
                    reply = dict(reply, content=text.replace(row, row.replace(original, original[1:])))
            return status, reply

        svc.answer = answer
        report = batch.run(svc.endpoint(), {}, seed=seed, kernel=kernel, timeout=90, simulated=True,
                           parallel_required=True, long=True, broken=True, tiff_pages=total)
        self.assertIn(False, mistakes)
        self.assertIn(True, mistakes)
        self.assertEqual(second, [(1, True, False)])
        self.assertEqual(report["score"]["correct_fields"], report["score"]["readable_fields"])
        # 故意错报的子组不应从审计记录中消失。
        self.assertEqual(report["failed_checks"], ["child_values"])
        self.assertTrue(report["originals_unchanged"])
        self.assertFalse(report["ocr_attempts"] or report["ocr_questions"])
        checks = [r for r in report["reads"] if r["image_recheck"]]
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0]["path"].endswith(".gif") and checks[0]["delivered"])

    def test_recheck_same_mistake_builtin(self):
        self.same_mistake("builtin")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_recheck_same_mistake_graph(self):
        self.same_mistake("langgraph")

    def changing_limits(self, kernel):
        from agent import capability
        import json
        seed, total = 31531, 24
        svc = adaptive_stress.scripted_reader(seed, long=True, broken=True, tiff_pages=total, context=131072)
        self.addCleanup(svc.close)
        original = svc.answer
        accepted, rejected = [], []

        def respond(body):
            messages = body["messages"]
            if "逐页抄录员" in str(messages[0].get("content")) and ".tif" in str(messages):
                data = next(json.loads(m["content"]) for m in messages if m["role"] == "tool")
                pages = adaptive_stress.attached_pages(messages, data)
                count = capability.count_images(messages)
                limit = 8 if pages[0] < 9 else 3 if pages[0] < 12 else 1
                if count > limit:
                    rejected.append((len(pages), count, limit))
                    return 400, "At most %d image(s) may be provided in one request." % limit
                accepted.append((pages, count))
            return original(body)

        svc.answer = respond
        report = batch.run(svc.endpoint(), {}, seed=seed, kernel=kernel, timeout=90, simulated=True,
                           parallel_required=True, long=True, broken=True, tiff_pages=total)
        self.assertTrue(report["passed"], report["failed_checks"])
        self.assertEqual(rejected, [(8, 8, 3), (3, 3, 1)])
        self.assertTrue(all(len(pages) == count for pages, count in accepted), accepted)
        self.assertEqual([n for pages, _ in accepted for n in pages], list(range(1, total + 1)))
        self.assertEqual([n for note in report["page_notes"] if note["path"].endswith(".tif")
                          for n in note["pages"]], list(range(1, total + 1)))
        self.assertEqual(report["page_format_retries"], 0)

    def test_change_server_limits_twice_during_the_same_read(self):
        self.changing_limits("builtin")

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_change_server_limits_twice_during_the_same_read_graph(self):
        self.changing_limits("langgraph")

    def exercise(self, kernel, *, corrupt=False, omit=False):
        seed, pages = 37215, 24
        svc = adaptive_stress.scripted_reader(seed, long=True, broken=True, tiff_pages=pages, context=131072)
        self.addCleanup(svc.close)
        reader = svc.answer
        lengths, drafts, reminded = [], [], []

        def respond(body):
            code, reply = reader(body)
            content = reply.get("content") or ""
            if omit and "其余 19 份均已核实" in content:
                row = next(s for s in content.splitlines() if ".tif" in s)
                drafts.append(row)
                if len(drafts) == 1:
                    # 模型交稿时丢失最后一项，其他编号都来自看过的页。仅比对数字集合抓不到此类遗漏。
                    reply = dict(reply, content=content.replace(row, row.rsplit(" ", 1)[0]))
                else:
                    last = body["messages"][-1]["content"]
                    reminded.append("逐页笔记" in last and ",".join(row.split()[1:]) in last and not body.get("tools"))
            if "逐页抄录员" in str(body["messages"][0].get("content")) and ".tif" in str(body["messages"]):
                lengths.append((len(body["messages"]), bool(body.get("tools"))))
                if corrupt:
                    return 200, {"role": "assistant", "content": "P1|912389"}
            return code, reply

        svc.answer = respond
        report = batch.run(svc.endpoint(), {}, seed=seed, kernel=kernel, timeout=90, simulated=True,
                           parallel_required=True, long=True, broken=True, tiff_pages=pages)
        self.assertTrue(report["passed"], (report["failed_checks"], report["coverage_gaps"], lengths))
        self.assertTrue(report["originals_unchanged"])
        self.assertEqual(report["score"]["correct_fields"], 86)
        self.assertEqual(report["unverified"], [report["damaged_file"]])
        if omit:
            self.assertEqual(len(drafts), 2)
            self.assertEqual(reminded, [True])
            self.assertEqual(report["recorded_value_retries"], 1)
        reads = [r for r in report["reads"] if r["path"].split("#")[0].endswith(".tif")]
        self.assertEqual([p for r in reads for p in r["sent_pages"]], list(range(1, pages + 1)))
        self.assertTrue(all(r["delivered"] and r["images"] == r["sent_images"] for r in reads))
        if corrupt:
            self.assertEqual(lengths, [(5, False)])
            self.assertGreaterEqual(report["page_format_retries"], 1)
        else:
            self.assertEqual(lengths, [(5, False)] * 3)
            self.assertEqual([len(r["sent_pages"]) for r in reads], [8, 8, 8])
            self.assertEqual([n["pages"] for n in report["page_notes"] if n["total"] == pages],
                             [list(range(1, 9)), list(range(9, 17)), list(range(17, 25))])

    def test_larger_server_graph(self):
        if not helpers.HAS_LG:
            self.skipTest(helpers.LG_SKIP)
        self.exercise("langgraph")

    def test_larger_server_builtin(self):
        self.exercise("builtin")

    def test_missing_page_requires_revisit_before_continuation(self):
        self.exercise("builtin", corrupt=True)

    def test_parent_cannot_drop_the_last_value_when_merging_groups(self):
        self.exercise("builtin", omit=True)

    @unittest.skipUnless(helpers.HAS_LG, helpers.LG_SKIP)
    def test_graph_report_includes_last_page_after_retry(self):
        self.exercise("langgraph", omit=True)
