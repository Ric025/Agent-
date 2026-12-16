"""逐条清单只核可证明的原序号和指定编号，不从风险较高的自由文本推测业务结论。"""
import unittest

from helpers import Case
from agent import itemcheck


class Rows(unittest.TestCase):
    header = "逐条分析以下记录。每条单独一行，列出原序号、编号和部门码，保留原值。只列结果。"
    rows = ["7. 编号 AB12345，部门码 00561。其他数值 123456 元。",
            "8. 编号 AB67890，部门码 00561。其他数值 123456 元。"]
    valid = "7 AB12345 00561 需要跟进\n8 AB67890 00561 已反馈"

    def check(self, answer, header=None):
        return itemcheck.mismatch(header or self.header, self.rows, [7, 8], answer)

    def test_unambiguous_flats_and_tables(self):
        self.assertFalse(self.check(self.valid))
        self.assertFalse(self.check("| 序号 | 编号 | 部门码 | 备注 |\n|:--|--|--|--|\n"
                                    "| 7 | AB12345 | 00561 | 跟进 |\n| 8 | AB67890 | 00561 | 已反馈 |"))
        self.assertFalse(self.check("- **7.** AB12345 00561 跟进\n（8） AB67890 00561 已反馈"))
        self.assertFalse(self.check("7. 已安排\n8. 正常", "每条一行，按原序号说明处理情况，不输出其他字段。"))

    def test_missing_duplicate_swapped_foreign_and_unexpected_rows_fail(self):
        for bad in ("已全部完成。", self.valid.splitlines()[0], self.valid + "\n" + self.valid.splitlines()[0],
                    self.valid.replace("AB67890", "AB12345"), self.valid.replace("00561", "561"),
                    self.valid.replace("7 AB12345", "7 AB12345 AB67890"),
                    self.valid + "\n9 TK100000 00561 处理", self.valid + "\n重复说明 AB12345",
                    self.valid + "\n重复说明 AB99999", self.valid.replace("7 AB12345", "7 AB12345 AB34567"),
                    self.valid.replace("AB67890", "AB678901"), self.valid.replace("8 AB", "7 AB")):
            with self.subTest(bad=bad):
                self.assertTrue(self.check(bad))

    def test_other_goals_and_ambiguous_or_redacted_inputs_are_not_forced_to_copy(self):
        for prompt in ("按原序号写个简要统计", "每条一行，只要分类", "每条一行，原序号、编号脱敏后显示",
                       "每条一行，列原序号和编号，但只列严重的项", "每条一行，原序号和编号都要隐藏",
                       "每条一行，原序号和编号，编号只保留末四位", "每条一行，原序号和编号，只给第一项"):
            self.assertFalse(self.check("摘要", prompt))
        self.assertFalse(itemcheck.mismatch(self.header, self.rows, [7, 9], "摘要"))


class CompletedLists(Case):
    def previous(self, change=None, *, pause_before_delivery=False):
        from realmodel.case_intake import generate
        from test_subagents import text_of
        prompt, records = generate(4901)
        output = ["{index}. {ticket} {branch} {category}".format(**r) for r in records]

        def answer(messages, tools):
            if pause_before_delivery and any(m["role"] == "tool" for m in messages):
                return {"error": "在所有子任务交回后暂停"}
            users = [text_of(m["content"]) for m in messages if m["role"] == "user"]
            return {"content": "\n".join(row for row, r in zip(output, records) if r["text"] in users[0])}

        env = self.env([answer] * 12, mode="full")
        sid = env.new_session()
        env.rt.submit(sid, prompt)
        self.assertTrue(env.rt.wait_idle(sid, 20))
        if pause_before_delivery:
            self.assertEqual(env.status(sid), "paused")
            return env, sid
        self.assertEqual(env.status(sid), "done")
        self.assertEqual(len(env.results(sid)), 1)
        original, _ = generate(4902)
        latest = env.rt.emit(sid, "user_message", {"text": change(original) if change else original})
        return env, sid, output, latest

    def test_rollup_contains_latest_complete_answer_and_stops_at_the_correct_boundary(self):
        env, sid, rows, latest = self.previous()
        seq, summary = itemcheck.history_summary(env.rt, sid)
        self.assertEqual(seq, latest["seq"])
        self.assertEqual(summary["upto_seq"], env.events(sid, ("assistant_message",))[-1]["seq"])
        self.assertTrue(summary["text"].endswith("\n".join(rows)))
        self.assertEqual(summary["item_batches"], 1)
        self.assertNotIn("工单号 TK", summary["text"])
        self.assertEqual(len(env.events(sid, ("user_message",))), 2)
        self.assertIn("工单号 TK", env.events(sid, ("user_message",))[0]["payload"]["text"])

    def test_different_request_manual_summary_or_steering_uses_normal_context(self):
        for change in (lambda s: s.replace("提取工单号", "现在只提取工单号"),
                       lambda s: s.replace("只列结果", "给出详细说明"),
                       lambda s: s.replace("只列结果", "编号脱敏，只列结果")):
            e, sid, _, _ = self.previous(change)
            self.assertIsNone(itemcheck.history_summary(e.rt, sid))
        for typ, data in [("summary", {"text": "用户手动整理", "manual": True}),
                          ("todo", {"items": [{"text": "等待回报", "status": "doing"}]}),
                          ("steer", {"text": "更正之前要求"}), ("question", {"text": "等同事"})]:
            e, sid, _, _ = self.previous()
            e.rt.emit(sid, typ, data)
            self.assertIsNone(itemcheck.history_summary(e.rt, sid))

    def test_previously_invalidated_group_is_not_rollable(self):
        e, sid, _, _ = self.previous()
        key = next(c["id"] for c in e.rt.store.sessions(kind="sub") if c["parent_id"] == sid)
        e.rt.set_status(key, "paused")
        self.assertIsNone(itemcheck.history_summary(e.rt, sid))

    def test_active_compaction_requires_the_complete_copy_and_all_original_receipts(self):
        for variant in ("changed", "truncated", "missing", "steer", "new_request"):
            with self.subTest(variant=variant):
                e, sid = self.previous(pause_before_delivery=True)
                store = e.rt.store
                keep, summary = itemcheck.history_summary(e.rt, sid)
                self.assertEqual(keep, e.events(sid, ("assistant_message",))[0]["seq"])
                self.assertEqual(summary["upto_seq"], e.events(sid, ("user_message",))[0]["seq"])
                self.assertEqual(summary["item_batches"], 0)
                if variant == "changed":
                    store.x("UPDATE events SET payload=json_set(payload,'$.tool_calls[0].arguments.tasks[0]',?) "
                            "WHERE seq=?", ("只有开头，没有原条目", keep))
                elif variant == "truncated":
                    store.x("UPDATE events SET payload=json_set(payload,'$.truncated',1) "
                            "WHERE session_id=? AND type='tool_result'", (sid,))
                elif variant == "missing":
                    child = next(s for s in store.sessions(kind="sub") if s["parent_id"] == sid)
                    e.rt.set_status(child["id"], "paused")
                elif variant == "steer":
                    e.rt.emit(sid, "steer", {"text": "另有要求"})
                else:
                    e.rt.emit(sid, "summary", summary)
                    # 没有真正的主报告，下一轮不能算作已经交付。
                    e.rt.emit(sid, "user_message", e.events(sid, ("user_message",))[0]["payload"])
                self.assertIsNone(itemcheck.history_summary(e.rt, sid))
