"""Agent 认识自己（版本 18）：系统提示里写着这个程序是什么、有哪两种模式、现在是哪种；使用说明是一个按需读的技能。

起因：用户问"这个软件里 CariAi 和 Hspace 的区别是什么"，Agent 去翻文件、上网搜、反问"哪个软件"，还把猜测记进了记忆。"""
from __future__ import annotations
import os, unittest

from helpers import Case, APP
from agent import context, modes


class About(Case):
    def prompt(self, mode, sub=False):
        e = self.env([{"content": "好"}])
        return e, context.system_prompt(e.rt, e.ws, sub, mode=mode)

    def test_prompt_says_what_this_program_is(self):
        e, p = self.prompt("cariai")
        self.assertIn("# 关于你自己", p)
        self.assertIn("CariAi：日常助手", p)
        self.assertIn("Hspace：高阶工作空间", p)
        self.assertIn("现在是「CariAi」模式", p)
        self.assertIn("不要反问是哪个软件", p)
        self.assertIn("app-guide", p)
        # 2026-12-01 用户问"为什么告诉我是程序"：原来的写法让它把自己叫成"这个程序"。现在要它说"我"
        self.assertIn('说到自己用"我"', p)
        self.assertNotIn("你就是这个程序里的 Agent", p)
        self.assertEqual(p, context.system_prompt(e.rt, e.ws, False, mode="cariai"))      # 每次都一样：不影响前缀缓存
        _, h = self.prompt("hspace")
        self.assertIn("现在是「Hspace」模式", h)
        self.assertIn("# 你在 Hspace 里：资料优先", h)
        _, s = self.prompt("cariai", sub=True)
        self.assertNotIn("# 关于你自己", s)                                             # 派出去的助手用不着

    def test_no_guessing_into_memory(self):
        _, p = self.prompt("cariai")
        self.assertIn("你自己的猜测", p)

    def test_guide_skill_in_both_modes(self):
        e = self.env([{"content": "好"}])
        for mode in ("cariai", "hspace"):
            names = [s["name"] for s in e.rt.skills.index(mode)]
            self.assertIn("app-guide", names, mode)
        with open(os.path.join(APP, "skills", "app-guide", "SKILL.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("你就是这个程序里的 Agent", text)
        for word in ("CariAi", "Hspace", "两种模式", "操作网页", "知识库", "批准", "排队", "装别人写好的技能包"):
            self.assertIn(word, text)
        self.assertLess(len(text), 2600)                                                  # 读一次不能太占地方

    def test_modes_carry_onboarding(self):
        for m in modes.public():
            self.assertTrue(m["intro"] and m["basis"])
            self.assertGreaterEqual(len(m["examples"]), 3)
            for ex in m["examples"]:
                self.assertTrue(ex["label"] and ex["say"])
        self.assertIn("「Hspace」", modes.about("hspace"))
        self.assertIn("「CariAi」", modes.about("不认识的"))

    def test_first_request_carries_it(self):
        """真正发给模型的第一条系统消息里就有。"""
        e = self.env([{"content": "CariAi 是日常助手，Hspace 以公司资料为底。"}])
        sid = e.start("这个软件里 cariai 和 hspace 的区别是什么")
        self.assertTrue(e.rt.wait_idle(sid, 20))
        system = [m["content"] for m in e.mock.calls[0] if m.get("role") == "system"][0]
        self.assertIn("# 关于你自己", system)
        self.assertIn("用户插话", system)                                                  # 插话的编号也在（tests/test_queue.py）


if __name__ == "__main__":
    unittest.main()
