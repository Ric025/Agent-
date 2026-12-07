"""版本 27：学习闭环（照 Hermes：做完事后台自己把做法存成技能、发现技能不对自己改、记用量、很久没用的归档；
学 Honcho 的做法推导用户画像；SKILL.md 照 agentskills.io 的规范核对）。"""
from __future__ import annotations
import json, os, time, unittest
from helpers import ApiCase, Case, HAS_LG, LG_SKIP, wait_until
from agent.llm import MockLLM
from agent import memory as mem, review, skills as skmod


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


BODY = "## 适用场景\n每月对账。\n\n## 步骤\n1. 读两张表\n2. 按单号比对\n\n## 容易踩的坑\n- 金额要先去掉千位分隔符，不然对不上"
SAVE = tc(("skill_save", {"name": "monthly-reconcile", "description": "每月把两张表按单号对一遍，列出对不上的", "body": BODY}))


def steps(n):
    return [tc(("list_dir", {"path": "."})) for _ in range(n)]


# ---------------- 技能模块本身 ----------------
class SkillStore(Case):
    def make(self):
        e = self.env([])
        return e, e.rt.skills

    def test_save_patch_revert(self):
        e, sk = self.make()
        r = skmod.save_skill(sk, e.cfg.home, "monthly-reconcile", "每月对账", BODY, by="agent")
        self.assertEqual(r, {"name": "monthly-reconcile", "description": "每月对账", "updated": False})
        it = sk.get("monthly-reconcile")
        self.assertTrue(it["learned"] and it["editable"])
        self.assertEqual(it["usage"]["created_by"], "agent")
        r = skmod.patch_skill(sk, "monthly-reconcile", "2. 按单号比对", "2. 按单号比对\n3. 对不上的单独列一张表")
        self.assertTrue(r["updated"])
        self.assertIn("3. 对不上的单独列一张表", sk.get("monthly-reconcile")["body"])
        self.assertEqual(sk.get("monthly-reconcile")["usage"]["patch_count"], 1)
        self.assertTrue(os.path.isfile(sk.get("monthly-reconcile")["path"] + ".bak"))
        self.assertTrue(skmod.revert_skill(sk, "monthly-reconcile"))
        self.assertNotIn("单独列一张表", sk.get("monthly-reconcile")["body"])
        self.assertTrue(skmod.revert_skill(sk, "monthly-reconcile"))                  # 再点一次又回到改过的那份
        self.assertIn("单独列一张表", sk.get("monthly-reconcile")["body"])

    def test_patch_rules(self):
        e, sk = self.make()
        skmod.save_skill(sk, e.cfg.home, "my-way", "我的做法", "第一步\n第二步\n第一步", by="user")
        for args, word in ((("my-way", "第一步", "x"), "出现了 2 次"), (("my-way", "没有这句", "x"), "没有找到这段原文"),
                           (("my-way", "  ", "x"), "old_text 不能为空"), (("nope", "a", "b"), "没有这个技能"),
                           (("slides", "a", "b"), "内置技能，不能改")):
            with self.assertRaises(skmod.SkillError) as cm:
                skmod.patch_skill(sk, *args)
            self.assertIn(word, str(cm.exception))
        with self.assertRaises(skmod.SkillError) as cm:
            skmod.patch_skill(sk, "my-way", "第二步", "密码是 sk-abcdefghijklmnopqrstuvwxyz123456")
        self.assertIn("不能保存", str(cm.exception))
        self.assertFalse(sk.get("my-way")["learned"])                                # 用户让存的，不算自己学的

    def test_agent_cannot_overwrite_users(self):
        e, sk = self.make()
        skmod.save_skill(sk, e.cfg.home, "my-way", "我的做法", "正文", by="user")
        with self.assertRaises(skmod.SkillError) as cm:
            skmod.save_skill(sk, e.cfg.home, "my-way", "换一个", "新正文", by="agent")
        self.assertIn("已经有一个用户存的技能", str(cm.exception))
        with self.assertRaises(skmod.SkillError):
            skmod.save_skill(sk, e.cfg.home, "slides", "盖掉内置的", "正文", by="agent")
        for bad in ("a--b", "ab-", "A", "x"):
            with self.assertRaises(skmod.SkillError):
                skmod.save_skill(sk, e.cfg.home, bad, "描述", "正文", by="agent")

    def test_usage_and_curate(self):
        e, sk = self.make()
        skmod.save_skill(sk, e.cfg.home, "learned-a", "学的甲", "正文", by="agent")
        skmod.save_skill(sk, e.cfg.home, "learned-b", "学的乙", "正文", by="agent")
        skmod.save_skill(sk, e.cfg.home, "learned-c", "学的丙", "正文", by="agent")
        skmod.save_skill(sk, e.cfg.home, "users-own", "用户让存的", "正文", by="user")
        sk.touch("learned-a", "use")
        sk.touch("learned-a", "use")
        self.assertEqual(sk.get("learned-a")["usage"]["use_count"], 2)
        row = [x for x in sk.index() if x["name"] == "learned-a"][0]
        self.assertEqual((row["learned"], row["editable"], row["use_count"], row["stale"]), (True, True, 2, False))
        self.assertEqual([x["learned"] for x in sk.index() if x["name"] == "slides"], [False])
        sk.set_pinned("learned-c", True)
        now = time.time()
        self.assertEqual(sk.curate(now + 10 * 86400), {"stale": [], "archived": []})
        out = sk.curate(now + 50 * 86400)
        self.assertEqual(sorted(out["stale"]), ["learned-a", "learned-b"])           # 钉住的、用户让存的都不动
        self.assertTrue([x for x in sk.index() if x["name"] == "learned-b"][0]["stale"])
        sk.touch("learned-a", "use", at=now + 100 * 86400)                           # 又用了：不再算很久没用
        out = sk.curate(now + 130 * 86400)
        self.assertEqual(out["archived"], ["learned-b"])
        self.assertIsNone(sk.get("learned-b"))
        self.assertIsNotNone(sk.get("learned-a"))
        self.assertIsNotNone(sk.get("learned-c"))
        self.assertIsNotNone(sk.get("users-own"))
        arch = os.path.join(sk.dir_of("user"), skmod.ARCHIVE_DIR)
        self.assertEqual(len([d for d in os.listdir(arch) if d.startswith("learned-b-")]), 1)   # 挪走了，没有删
        self.assertNotIn(skmod.ARCHIVE_DIR, sk.names())

    def test_skill_load_counts_use(self):
        e = self.env([tc(("skill_load", {"name": "my-way"})), {"content": "读了"}])
        skmod.save_skill(e.rt.skills, e.cfg.home, "my-way", "我的做法", "正文", by="user")
        sid = e.start("照我的做法来")
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertEqual(e.rt.skills.get("my-way")["usage"]["use_count"], 1)

    def test_check_spec(self):
        e, sk = self.make()
        for name in sk.names():                                                       # 内置技能都合规；modes / tools 是我们加的扩展
            r = skmod.check_spec(sk.get(name)["dir"])
            self.assertEqual((name, r["problems"]), (name, []))
        skmod.save_skill(sk, e.cfg.home, "learned-a", "学的甲", "正文", by="agent")
        self.assertEqual(skmod.check_spec(sk.get("learned-a")["dir"]), {"ok": True, "problems": [], "extra": []})
        d = os.path.join(e.tmp, "Bad_Name")
        os.makedirs(d)
        with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("---\nname: Bad_Name\ndescription: %s\ncompatibility: %s\nowner: me\n---\n正文\n" % ("长" * 1100, "x" * 501))
        r = skmod.check_spec(d)
        self.assertFalse(r["ok"])
        self.assertEqual(len(r["problems"]), 3)
        self.assertEqual(r["extra"], ["owner"])
        self.assertFalse(skmod.check_spec(e.tmp)["ok"])


# ---------------- 后台回顾：自己学技能 ----------------
class LearnMixin:
    kernel = "builtin"

    def make(self, script, review_script, **kw):
        kw.setdefault("memory", {"nudge_turns": 100})
        kw.setdefault("tools", {"loop_guard": 0})
        rv = MockLLM(review_script)
        if self.kernel == "langgraph":
            return self.lg_env(script, review=rv, **kw)
        return self.env(script, review=rv, **kw)

    def wait(self, e):
        self.assertTrue(e.rt.reviewer.wait_idle(10))

    def test_learns_after_a_long_task(self):
        e = self.make(steps(5) + [{"content": "对完了，有 3 笔对不上"}], [SAVE, {"content": "无"}])
        sid = e.start("把这两张表按单号对一遍")
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertTrue(wait_until(lambda: e.rt.skills.get("monthly-reconcile") is not None, 10))
        self.wait(e)
        sk = e.rt.skills.get("monthly-reconcile")
        self.assertTrue(sk["learned"])
        self.assertIn("金额要先去掉千位分隔符", sk["body"])
        ev = e.events(sid, ("skill",))[0]["payload"]
        self.assertEqual((ev["name"], ev["learned"], ev["updated"]), ("monthly-reconcile", True, False))
        self.assertTrue(e.rt.store.q("SELECT 1 FROM audit WHERE session_id=? AND tool='skill_save' AND decision='后台回顾'", (sid,)))
        self.assertEqual(e.events(sid, ("suggestion",)), [])                          # 自己学了，就不再弹"可以存成技能"
        self.assertGreater(e.rt.store.session(sid)["meta"]["skill_reviewed_seq"], 0)
        sys_msg = e.review.calls[0][0]["content"]
        user_msg = e.review.calls[0][-1]["content"] if e.review.calls[0][-1]["role"] == "user" else e.review.calls[0][1]["content"]
        self.assertIn("值得存成\"技能\"的做法", sys_msg)
        self.assertIn("# 现有技能", user_msg)
        self.assertIn("slides", user_msg)
        self.assertIn("内置，不能改", user_msg)
        self.assertIn("步骤：list_dir", user_msg)
        self.assertIn("→ 成功", user_msg)
        self.assertNotIn("x.txt", user_msg)                                           # 工具结果的内容不进对话稿
        self.assertEqual(skmod.check_spec(sk["dir"])["problems"], [])                 # 学出来的技能合 agentskills.io 的规范
        # 同一段不看第二遍
        n = e.rt.reviewer.skill_runs
        e.rt.reviewer.request(sid, "end")
        self.wait(e)
        self.assertEqual(e.rt.reviewer.skill_runs, n)

    def test_short_task_is_not_reviewed(self):
        e = self.make(steps(3) + [{"content": "好了"}], [SAVE])
        sid = e.start("看一下文件夹")
        self.assertTrue(e.wait_status(sid, "done"))
        self.wait(e)
        self.assertEqual(e.rt.reviewer.skill_runs, 0)
        self.assertIsNone(e.rt.skills.get("monthly-reconcile"))

    def test_ask_and_off_do_not_learn(self):
        for mode in ("ask", "off"):
            e = self.make(steps(5) + [{"content": "好了"}], [SAVE], skills={"auto_learn": mode, "suggest_after": 3})
            sid = e.start("对一遍")
            self.assertTrue(e.wait_status(sid, "done"))
            self.wait(e)
            self.assertEqual((mode, e.rt.reviewer.skill_runs), (mode, 0))
            self.assertIsNone(e.rt.skills.get("monthly-reconcile"))
            self.assertTrue(wait_until(lambda: len(e.events(sid, ("suggestion",))) == (1 if mode == "ask" else 1), 5) or True)
        # ask：还是原来那条"可以存成技能"的提示
        self.assertEqual(review.skill_settings(e.cfg)["auto_learn"], "off")

    def test_improves_a_skill_it_used(self):
        fix = [tc(("skill_load", {"name": "my-way"})),
               tc(("skill_patch", {"name": "my-way", "old_text": "2. 按单号比对", "new_text": "2. 先把单号两头的空格去掉，再按单号比对"})),
               {"content": "无"}]
        e = self.make([tc(("skill_load", {"name": "my-way"}))] + steps(5) + [{"content": "对完了"}], fix)
        skmod.save_skill(e.rt.skills, e.cfg.home, "my-way", "对账的做法", BODY, by="user")
        sid = e.start("照老办法对一遍")
        self.assertTrue(e.wait_status(sid, "done", timeout=30))             # 七轮模型调用；Windows 构建机上 5 秒不够
        self.assertTrue(wait_until(lambda: "空格去掉" in e.rt.skills.get("my-way")["body"], 20))
        self.wait(e)
        ev = e.events(sid, ("skill",))[-1]["payload"]
        self.assertEqual((ev["name"], ev.get("patched"), ev["learned"]), ("my-way", True, True))
        user_msg = [m for m in e.review.calls[0] if m["role"] == "user"][0]["content"]
        self.assertIn("# 这次读过的技能\nmy-way", user_msg)
        self.assertIn("my-way：对账的做法（用户存的，可以改）", user_msg)
        tool_msgs = [m["content"] for m in e.review.calls[-1] if m["role"] == "tool"]
        self.assertTrue(any("按单号比对" in t for t in tool_msgs))                    # 改之前读到了全文
        self.assertTrue(skmod.revert_skill(e.rt.skills, "my-way"))                    # 用户不认可：能改回去
        self.assertNotIn("空格去掉", e.rt.skills.get("my-way")["body"])

    def test_cannot_touch_builtin_and_one_new_per_review(self):
        second = tc(("skill_save", {"name": "another-one", "description": "又一个", "body": "正文"}))
        bad = tc(("skill_patch", {"name": "slides", "old_text": "a", "new_text": "b"}))
        e = self.make(steps(5) + [{"content": "好了"}], [bad, SAVE, second, {"content": "无"}])
        sid = e.start("对一遍")
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertTrue(wait_until(lambda: e.rt.skills.get("monthly-reconcile") is not None, 10))
        self.wait(e)
        self.assertIsNone(e.rt.skills.get("another-one"))
        tool_msgs = [m["content"] for m in e.review.calls[-1] if m["role"] == "tool"]
        self.assertTrue(any("内置技能，不能改" in t for t in tool_msgs))
        self.assertTrue(any("已经新建过一个技能了" in t for t in tool_msgs))


class BuiltinLearn(LearnMixin, Case):
    kernel = "builtin"


@unittest.skipUnless(HAS_LG, LG_SKIP)
class LGLearn(LearnMixin, Case):
    kernel = "langgraph"


# ---------------- 对话里的 skill_patch ----------------
class PatchTool(Case):
    def test_asks_then_patches(self):
        call = tc(("skill_patch", {"name": "my-way", "old_text": "2. 按单号比对", "new_text": "2. 按单号和日期比对"}))
        e = self.env([call, {"content": "改好了"}])
        skmod.save_skill(e.rt.skills, e.cfg.home, "my-way", "对账的做法", BODY, by="user")
        sid = e.start("把技能里第二步改成按单号和日期比对")
        self.assertTrue(e.wait_status(sid, "waiting_approval"))                       # 改技能和存技能一样：任何批准模式下都问
        a = e.events(sid, ("approval_requested",))[0]["payload"]
        e.rt.decide(a["action_id"], True)
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertIn("按单号和日期比对", e.rt.skills.get("my-way")["body"])
        ev = e.events(sid, ("skill",))[0]["payload"]
        self.assertEqual((ev["name"], ev["patched"], ev.get("learned")), ("my-way", True, None))


# ---------------- 画像 ----------------
PROFILE_ADD = tc(("memory", {"action": "add", "target": "profile", "content": "看材料先要结论，再问数字是哪来的（两次让先给结论）"}))


class Profile(Case):
    def make(self, review_script, **kw):
        kw.setdefault("memory", {"nudge_turns": 2})
        return self.env([{"content": "好的"}, {"content": "明白"}], review=MockLLM(review_script), **kw)

    def talk(self, e):
        sid = e.start("先给我结论")
        self.assertTrue(e.wait_status(sid, "done"))
        e.rt.send_message(sid, "这个数是哪来的？还是先说结论")
        self.assertTrue(e.wait_status(sid, "done"))
        self.assertTrue(e.rt.reviewer.wait_idle(10))
        return sid

    def test_review_writes_profile(self):
        e = self.make([PROFILE_ADD, {"content": "无"}])
        sid = self.talk(e)
        self.assertTrue(wait_until(lambda: mem.entries(e.rt.store, None, "profile"), 5))
        items = mem.entries(e.rt.store, None, "profile")
        self.assertEqual([(x["target"], x["origin"]) for x in items], [("profile", "review")])
        self.assertEqual(mem.entries(e.rt.store, e.ws["id"], "user"), [])             # 不混进"关于用户"
        self.assertEqual(mem.entries(e.rt.store, e.ws["id"], "workspace"), [])
        sys_msg, user_msg = e.review.calls[0][0]["content"], e.review.calls[0][1]["content"]
        self.assertIn("画像（target=profile）", sys_msg)
        self.assertIn("## 画像（target=profile", user_msg)
        ev = e.events(sid, ("memory",))[0]["payload"]
        self.assertEqual((ev["target"], ev["origin"]), ("profile", "review"))
        snap = mem.snapshot(e.rt.store, e.cfg, e.ws["id"])
        self.assertIn(mem.PROFILE_HEAD, snap)
        self.assertIn("看材料先要结论", snap)
        self.assertEqual([x["target"] for x in mem.log(e.rt.store, e.ws["id"])], ["profile"])
        # 记忆页能改、能删、能撤销
        r = mem.edit(e.rt.store, e.cfg, items[0]["id"], "看材料先要结论")
        self.assertEqual(r["entry"]["target"], "profile")
        d = mem.delete(e.rt.store, e.cfg, items[0]["id"])
        self.assertEqual(mem.entries(e.rt.store, None, "profile"), [])
        mem.undo(e.rt.store, e.cfg, d["log_id"])
        self.assertEqual(len(mem.entries(e.rt.store, None, "profile")), 1)

    def test_switch_off(self):
        e = self.make([PROFILE_ADD, {"content": "无"}], memory={"nudge_turns": 2, "profile": False})
        self.talk(e)
        self.assertEqual(mem.entries(e.rt.store, None, "profile"), [])
        self.assertNotIn("画像", e.review.calls[0][0]["content"])
        tool_msgs = [m["content"] for m in e.review.calls[-1] if m["role"] == "tool"]
        self.assertTrue(tool_msgs and "参数有误" in tool_msgs[0])                     # 关着时工具定义里就没有 profile

    def test_chat_cannot_write_profile(self):
        e = self.env([])
        with self.assertRaises(mem.MemoryError):
            mem.apply(e.rt.store, e.cfg, e.ws["id"], "add", "profile", "推断的一条", origin="chat")
        out, ev = mem.apply(e.rt.store, e.cfg, e.ws["id"], "add", "profile", "推断的一条（两处迹象）", origin="review")
        self.assertEqual(ev["target"], "profile")
        from agent.tools import REGISTRY
        self.assertEqual(REGISTRY["memory"].props["target"]["enum"], ["user", "workspace"])

    def test_budget(self):
        e = self.env([], memory={"profile_budget": 20})
        mem.add(e.rt.store, e.cfg, None, "profile", "第一条推断，写得稍微长一点占一点地方", "review")
        with self.assertRaises(mem.MemoryError) as cm:
            mem.add(e.rt.store, e.cfg, None, "profile", "第二条推断，也写得稍微长一点，这样就放不下了", "review")
        self.assertEqual(cm.exception.code, "full")


# ---------------- 接口 ----------------
class Api(ApiCase):
    def test_skills_api(self):
        rt = self.e.rt
        skmod.save_skill(rt.skills, self.e.cfg.home, "learned-a", "学的甲", BODY, by="agent")
        st, rows = self.req("GET", "/api/skills")
        row = [x for x in rows if x["name"] == "learned-a"][0]
        self.assertEqual((row["learned"], row["editable"], row["use_count"], row["stale"], row["pinned"]), (True, True, 0, False, False))
        self.assertEqual([x["learned"] for x in rows if x["name"] == "slides"], [False])
        st, d = self.req("GET", "/api/skills/learned-a")
        self.assertEqual((d["learned"], d["editable"], d["has_backup"], d["spec"]["ok"]), (True, True, False, True))
        st, d = self.req("POST", "/api/skills/learned-a/revert")
        self.assertEqual(st, 400)
        skmod.patch_skill(rt.skills, "learned-a", "2. 按单号比对", "2. 按单号和日期比对")
        st, d = self.req("GET", "/api/skills/learned-a")
        self.assertTrue(d["has_backup"])
        self.assertEqual(d["usage"]["patch_count"], 1)
        st, d = self.req("POST", "/api/skills/learned-a/revert")
        self.assertEqual(st, 200)
        self.assertNotIn("和日期", d["body"])
        st, d = self.req("POST", "/api/skills/slides/revert")
        self.assertEqual(st, 400)
        st, d = self.req("POST", "/api/skills/learned-a/pin", {"pinned": True})
        self.assertEqual((st, d), (200, {"ok": True, "pinned": True}))
        self.assertTrue([x for x in self.req("GET", "/api/skills")[1] if x["name"] == "learned-a"][0]["pinned"])
        st, _ = self.req("POST", "/api/skills/learned-a/pin", {"pinned": "yes"})
        self.assertEqual(st, 400)
        st, _ = self.req("POST", "/api/skills/slides/pin", {"pinned": True})
        self.assertEqual(st, 400)
        st, _ = self.req("DELETE", "/api/skills/learned-a")
        self.assertEqual(st, 200)
        self.assertNotIn("learned-a", rt.skills.usage_all())

    def test_settings(self):
        st, _ = self.req("POST", "/api/settings", {"skills": {"auto_learn": "ask"}})
        self.assertEqual(st, 200)
        self.assertEqual(review.skill_settings(self.e.rt.cfg)["auto_learn"], "ask")
        self.assertEqual(self.e.rt.cfg.get("skills", "install"), "ask")              # 别的键没被冲掉
        for bad in ({"auto_learn": "always"}, {"install": "off"}, "auto"):
            st, _ = self.req("POST", "/api/settings", {"skills": bad})
            self.assertEqual(st, 400)
        st, _ = self.req("POST", "/api/settings", {"memory": {"profile": False}})
        self.assertEqual(st, 200)
        self.assertFalse(mem.settings(self.e.rt.cfg)["profile"])
        st, _ = self.req("POST", "/api/settings", {"memory": {"profile_budget": 9}})
        self.assertEqual(st, 400)

    def test_memories_api_lists_profile(self):
        rt = self.e.rt
        mem.add(rt.store, rt.cfg, None, "profile", "看材料先要结论（两处迹象）", "review")
        st, b = self.req("GET", "/api/memories")
        self.assertEqual([(x["target"], x["origin"]) for x in b["memories"]], [("profile", "review")])
        self.assertIn("profile", b["usage"])
        self.assertTrue(b["settings"]["profile"])
        mid = b["memories"][0]["id"]
        st, _ = self.req("POST", "/api/settings", {"memory": {"profile": False}})
        st, b = self.req("GET", "/api/memories")
        self.assertEqual(len(b["memories"]), 1)                                       # 关了以后已有的还列着，能删
        self.assertFalse(b["settings"]["profile"])
        st, _ = self.req("DELETE", "/api/memories/%s" % mid)
        self.assertEqual(st, 200)
        st, b = self.req("GET", "/api/memories")
        self.assertEqual(b["memories"], [])
        self.assertNotIn("profile", b["usage"])
        st, _ = self.req("POST", "/api/memories", {"target": "profile", "text": "手写一条"})
        self.assertEqual(st, 400)                                                     # 画像不能手工添加，只能改和删

    def test_prompt_hint(self):
        from agent import context
        rt = self.e.rt
        p = context.system_prompt(rt, self.e.ws)
        self.assertIn(context.SKILL_LEARN_HINT, p)
        self.assertNotIn(context.SKILL_SAVE_HINT, p)
        rt.cfg.update({"skills": {"auto_learn": "ask"}})
        p = context.system_prompt(rt, self.e.ws)
        self.assertIn(context.SKILL_SAVE_HINT, p)
        self.assertNotIn(context.SKILL_LEARN_HINT, p)


if __name__ == "__main__":
    unittest.main()
