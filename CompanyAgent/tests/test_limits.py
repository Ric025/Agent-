"""不再做 40 步就暂停（版本 33）：步数、时间、浏览器动作的上限默认都是"不限"。

起因：读一份长文件，read_file 一次给 5000 字，读 40 次正好撞上原来的上限，停下来要用户点继续。
Hermes、OpenClaw、Codex 默认都不按步数停。卡在同一个动作上转圈、连续失败的保护不变。"""
from __future__ import annotations
import json, unittest
from helpers import ApiCase, Case, HAS_LG, LG_SKIP
from agent import config as config_mod, context


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def long_read(pages):
    """假模型的剧本：把一份长文件一段一段读完（每一步的参数都不一样，不是原地转圈），最后答一句。"""
    return [tc(("read_file", {"path": "长文件.txt", "offset": i * 5000})) for i in range(pages)] + [{"content": "读完了"}]


class Defaults(unittest.TestCase):
    def test_no_limit_by_default(self):
        b = config_mod.DEFAULTS["budgets"]
        self.assertEqual((b["max_steps"], b["max_minutes"]), (0, 0))
        self.assertEqual(config_mod.DEFAULTS["browser"]["max_actions"], 0)
        self.assertEqual(b["max_failures"], 4)                               # 连续失败照样停
        self.assertEqual(b["sub_agent_steps"], 0)

    def test_old_default_upgrades_once_and_custom_limits_survive(self):
        for old, expected in [(10, 0), (3, 3), (40, 40), (0, 0)]:
            value = {"settings_version": 34, "budgets": {"sub_agent_steps": old}}
            migrated = config_mod.carry_over(value)
            self.assertEqual(migrated["budgets"]["sub_agent_steps"], expected)
            self.assertEqual(value["budgets"]["sub_agent_steps"], old)
        migrated["budgets"]["sub_agent_steps"] = 10
        self.assertEqual(config_mod.carry_over(migrated)["budgets"]["sub_agent_steps"], 10)

    def test_limit_of(self):
        for v in (0, None, "", "乱写", -5, "0", False, [], {}):
            self.assertEqual(context.limit_of(v), 0, repr(v))
        self.assertEqual(context.limit_of(40), 40)
        self.assertEqual(context.limit_of("100"), 100)
        self.assertEqual(context.limit_of(0.5), 0.5)

    def test_step_limit(self):
        self.assertEqual(context.step_limit(0, False), 0)                    # 不限：深入研究也不限
        self.assertEqual(context.step_limit(0, True), 0)
        self.assertEqual(context.step_limit(None, True), 0)
        self.assertEqual(context.step_limit(40, False), 40)                  # 自己设了数：照原来的规矩
        self.assertEqual(context.step_limit(40, True), 60)
        self.assertEqual(context.step_limit(100, True), 100)


class Settings(ApiCase):
    """设置页能改这几个上限；0 是不限。"""

    def test_desktop_and_reconnect_settings_accept_only_documented_fields_and_types(self):
        for item in (None, 1, {}, {"enabled": "false"}, {"enabled": 1}, {"enabled": True, "driver": "abc"}):
            self.assertEqual(self.req("POST", "/api/settings", {"desktop": item})[0], 400)
        for value in (-1, True, None, 2.5, "0", 86401):
            self.assertEqual(self.req("POST", "/api/settings", {"budgets": {"reconnect_seconds": value}})[0], 400)
        self.assertEqual(self.e.cfg.get("budgets", "reconnect_seconds"), 1800)      # 版本 39：2 分钟 → 30 分钟
        for switch, value in [(False, 0), (True, 86400)]:
            self.assertEqual(self.req("POST", "/api/settings", {"desktop": {"enabled": switch},
                                                                 "budgets": {"reconnect_seconds": value}})[0], 200)
            self.assertIs(self.e.cfg.get("desktop", "enabled"), switch)
            self.assertEqual(self.e.cfg.get("budgets", "reconnect_seconds"), value)

    def test_read_strategy_and_tool_parallel_limits_are_independent(self):
        for strategy, width in (("groups", 1), ("adaptive", 6)):
            patch = {"subagents": {"strategy": strategy}, "tools": {"max_parallel": width}}
            self.assertEqual(self.req("POST", "/api/settings", patch)[0], 200)
            config = self.req("GET", "/api/settings")[1]["config"]
            self.assertEqual(config["subagents"]["strategy"], strategy)
            self.assertEqual(config["tools"]["max_parallel"], width)
            self.assertEqual(config["subagents"]["max_parallel"], 3)
        for invalid in (True, 0, 11, 3.5, "5", None):
            self.assertEqual(self.req("POST", "/api/settings", {"tools": {"max_parallel": invalid}})[0], 400)
            self.assertEqual(self.req("POST", "/api/settings", {"subagents": {"strategy": invalid}})[0], 400)

    def test_delegation_controls_persist_and_invalid_numbers_do_not_override_them(self):
        st, _ = self.req("POST", "/api/settings", {"subagents": {"auto_split": False, "max_parallel": 2}})
        self.assertEqual(st, 200)
        self.assertEqual(self.req("GET", "/api/settings")[1]["config"]["subagents"],
                         {"auto_split": False, "max_parallel": 2, "max_tasks": 8})
        for value in ({"auto_split": "on"}, [], {"max_parallel": True}, {"max_parallel": 0},
                      {"max_parallel": 17}, {"max_tasks": 33}, {"max_tasks": 1.5}, {"unexpected": False}):
            self.assertEqual(self.req("POST", "/api/settings", {"subagents": value})[0], 400)
        self.assertEqual(self.e.rt.sub_limits()["max_parallel"], 2)
        self.assertEqual(self.req("POST", "/api/settings", {"budgets": {"sub_agent_steps": 40}})[0], 200)
        for bad in (True, False, -1, None, "0", 2.5, 1000001):
            self.assertEqual(self.req("POST", "/api/settings", {"budgets": {"sub_agent_steps": bad}})[0], 400)
        self.assertEqual(self.e.cfg.get("budgets", "sub_agent_steps"), 40)
        self.assertEqual(self.req("POST", "/api/settings", {"budgets": {"sub_agent_steps": 0}})[0], 200)
        self.assertEqual(self.e.cfg.get("budgets", "sub_agent_steps"), 0)

    def test_save_and_validate(self):
        self.req("POST", "/api/settings", {"budgets": {"max_steps": 100}})
        self.assertEqual(self.e.cfg.get("budgets", "max_steps"), 100)
        self.assertEqual(self.e.cfg.get("budgets", "max_failures"), 4)       # 别的项不受影响
        self.req("POST", "/api/settings", {"budgets": {"max_steps": 0, "max_minutes": 120}})
        self.assertEqual((self.e.cfg.get("budgets", "max_steps"), self.e.cfg.get("budgets", "max_minutes")), (0, 120))
        self.req("POST", "/api/settings", {"browser": {"max_actions": 40}})
        self.assertEqual(self.e.cfg.get("browser", "max_actions"), 40)
        for bad in ({"budgets": {"max_steps": -1}}, {"budgets": {"max_steps": "很多"}}, {"budgets": {"max_minutes": True}},
                    {"budgets": []}, {"browser": {"max_actions": -5}}, {"browser": {"max_actions": 1.5}}):
            st, _ = self.req("POST", "/api/settings", bad)
            self.assertEqual(st, 400, bad)
        conf = self.req("GET", "/api/settings")[1]["config"]
        self.assertEqual(conf["budgets"]["max_steps"], 0)


class Mixin:
    def make(self, script, **cfg):
        raise NotImplementedError

    def prepare(self, e, pages):
        e.write("长文件.txt", "".join("第 %d 段。%s\n" % (i, "内容" * 2490) for i in range(pages)))

    def test_long_file_reads_to_the_end(self):
        pages = 70                                                           # 比原来的 40 步多得多
        e = self.make(long_read(pages))
        self.prepare(e, pages)
        sid = e.start("把长文件.txt 从头读到尾")
        self.assertTrue(e.rt.wait_idle(sid, 120))
        s = e.rt.store.session(sid)
        self.assertEqual(s["status"], "done", s["meta"])
        # 中间整理了十几次上下文（整理也是问一次模型，假模型的剧本被它用掉几条），所以读的次数比 70 少，但远超过 40
        self.assertGreater(len(e.results(sid)), 50)
        self.assertGreater(len(e.events(sid, ("summary",))), 3)
        last = json.loads(e.results(sid)[-1]["content"])
        self.assertFalse(last["truncated"])                                  # 最后一次读到了文件末尾
        self.assertFalse([n for n in e.events(sid, ("notice",)) if "先停下来" in json.dumps(n["payload"], ensure_ascii=False)])

    def test_can_still_set_a_limit(self):
        e = self.make(long_read(20), budgets={"max_steps": 5})
        self.prepare(e, 20)
        sid = e.start("把长文件.txt 从头读到尾")
        self.assertTrue(e.rt.wait_idle(sid, 60))
        s = e.rt.store.session(sid)
        self.assertEqual((s["status"], s["meta"]["reason"]), ("paused", "步数用尽"))
        self.assertEqual(len(e.results(sid)), 5)

    def test_child_past_40_steps_finishes_without_a_resume(self):
        calls = [tc(("read_file", {"path": "交接/%03d.txt" % n})) for n in range(64)]
        e = self.make([tc(("spawn_agent", {"task": "逐个核查交接编号"})), *calls,
                       {"content": "交接单共 64 张"}, {"content": "64 张已核实"}], mode="full",
                      model={"context_window": 131072})
        for n in range(64):
            e.write("交接/%03d.txt" % n, "编号 %05d" % n)
        sid = e.start("查交接单")
        self.assertTrue(e.rt.wait_idle(sid, 120))
        child, = e.rt.store.q("SELECT id,status FROM sessions WHERE parent_id=?", (sid,))
        self.assertEqual((child["status"], e.status(sid)), ("done", "done"))
        self.assertEqual(len(e.results(child["id"])), 64)
        self.assertTrue(all(x["ok"] for x in e.results(child["id"])))
        self.assertIn("64 张", e.results(sid)[0]["content"])
        self.assertEqual(len(e.events(sid, ("user_message",))), 1)

    def test_spinning_in_place_still_stops(self):
        # 同一个调用翻来覆去做：不靠步数上限，靠"原地转圈"的检测停下来
        e = self.make([tc(("read_file", {"path": "长文件.txt", "offset": 0}))] * 30 + [{"content": "完"}])
        self.prepare(e, 2)
        sid = e.start("读")
        self.assertTrue(e.rt.wait_idle(sid, 60))
        self.assertLess(len(e.results(sid)), 30)


class BuiltinKernel(Mixin, Case):
    def make(self, script, **cfg):
        return self.env(script, **cfg)


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LangGraphKernel(Mixin, Case):
    def make(self, script, **cfg):
        return self.lg_env(script, **cfg)


if __name__ == "__main__":
    unittest.main()
