"""文件的旧版本：列出来、恢复（版本 21，agent/versions.py）。"""
from __future__ import annotations
import os, time, unittest
from pathlib import Path

from helpers import Case, ApiCase
from agent import versions, toolsets


def call(name, args):
    return {"content": "", "tool_calls": [(name, args)]}


class Versions(Case):
    def work(self, script=()):
        e = self.env(list(script), mode="full")
        return e, e.ws["path"]

    def test_overwrite_delete_restore(self):
        """改两次、删掉、恢复成最早那份、再撤回这次恢复。"""
        e, root = self.work([call("write_file", {"path": "a/报告.md", "content": "第一版"}),
                             call("write_file", {"path": "a/报告.md", "content": "第二版"}),
                             {"content": "好"}])
        sid = e.start("写两次")
        self.assertTrue(e.wait_status(sid, "done", timeout=15), e.status(sid))
        p = os.path.join(root, "a", "报告.md")
        self.assertEqual(Path(p).read_text(encoding="utf-8"), "第二版")
        vs = versions.list_versions(root, "a/报告.md")
        self.assertEqual([(v["kind"], v["size"]) for v in vs], [("version", len("第一版".encode("utf-8")))])
        files = versions.list_files(root)
        self.assertEqual([(f["path"], f["count"], f["exists"]) for f in files], [("a/报告.md", 1, True)])
        saved = []

        def keep(path):
            saved.append(Path(path).read_text(encoding="utf-8"))
            return None
        r = versions.restore(root, "a/报告.md", backup=keep)
        self.assertEqual((r["path"], r["kind"]), ("a/报告.md", "version"))
        self.assertEqual(Path(p).read_text(encoding="utf-8"), "第一版")
        self.assertEqual(saved, ["第二版"])                                   # 恢复之前，现在这份先交给 backup 留一份
        with self.assertRaises(versions.NoVersion):
            versions.restore(root, "a/没有.md")
        with self.assertRaises(versions.NoVersion):
            versions.restore(root, "a/报告.md", "19990101-000000")
        from agent import policy
        with self.assertRaises(policy.PathError):
            versions.restore(root, "../外面.md")

    def test_tool(self):
        """模型这边：用户说"改回去" → restore_file；删掉的也能找回来；恢复本身能撤回。"""
        e, root = self.work([call("write_file", {"path": "预算.md", "content": "原来的"}),
                             call("write_file", {"path": "预算.md", "content": "改坏了"}),
                             call("restore_file", {"path": "预算.md"}),
                             call("delete_file", {"path": "预算.md"}),
                             call("restore_file", {"path": "预算.md"}),
                             call("restore_file", {"path": "没有这个.md"}),
                             {"content": "恢复了"}])
        sid = e.start("把预算改回去")
        e.wait_status(sid, "waiting_approval", timeout=15)
        for _ in range(4):                                                     # 删除任何批准方式下都问
            for a in e.rt.store.q("SELECT id FROM actions WHERE session_id=? AND state='awaiting'", (sid,)):
                e.rt.decide(a["id"], True)
            if e.wait_status(sid, "done", timeout=6):
                break
        self.assertEqual(e.status(sid), "done")
        res = {i: r for i, r in enumerate(e.results(sid))}
        self.assertTrue(res[2]["ok"], res[2]["content"])
        self.assertIn("被覆盖前的那份", res[2]["content"])
        self.assertTrue(res[4]["ok"], res[4]["content"])
        self.assertIn("被删掉的那份", res[4]["content"])
        self.assertFalse(res[5]["ok"])
        self.assertIn("没有留下旧版本", res[5]["content"])
        p = os.path.join(root, "预算.md")
        self.assertTrue(os.path.isfile(p))
        self.assertEqual(Path(p).read_text(encoding="utf-8"), "原来的")           # 删掉的是恢复后的"原来的"，找回来的也是它
        # 同一秒里留的几份互不覆盖（名字只精确到秒，后一份会往后挪一秒）
        kept = versions.list_versions(root, "预算.md")
        self.assertEqual(len(kept), 3, kept)
        self.assertEqual(len({v["id"] for v in kept}), 3)
        self.assertEqual(toolsets.TOOL_GROUP["restore_file"], "files")
        for text in ("把刚才那个表改回去", "恢复成上一版", "撤销刚才的修改"):
            self.assertIn("files", [g for g, _ in toolsets.signals(text)], text)


class Api(ApiCase):
    def test_list_and_restore(self):
        root = self.e.ws["path"]
        wid = self.e.ws["id"]
        p = os.path.join(root, "计划.md")
        d = os.path.join(root, ".agent", "versions")
        os.makedirs(d)
        Path(p).write_text("现在的", encoding="utf-8")
        Path(d, "计划.md.20261201-090000").write_text("九点的", encoding="utf-8")
        Path(d, "计划.md.20261201-100000").write_text("十点的", encoding="utf-8")
        Path(d, "乱七八糟").write_text("x", encoding="utf-8")
        st, r = self.req("GET", "/api/versions?workspace=" + wid)
        self.assertEqual(st, 200, r)
        self.assertEqual([(f["path"], f["count"]) for f in r["files"]], [("计划.md", 2)])
        from urllib.parse import quote
        st, r = self.req("GET", "/api/versions?workspace=%s&path=%s" % (wid, quote("计划.md")))
        self.assertEqual([v["id"] for v in r["versions"]], ["versions/计划.md.20261201-100000", "versions/计划.md.20261201-090000"])
        st, r = self.req("POST", "/api/versions/restore?workspace=" + wid, {"path": "计划.md", "id": "versions/计划.md.20261201-090000"})
        self.assertEqual(st, 200, r)
        self.assertEqual(Path(p).read_text(encoding="utf-8"), "九点的")
        self.assertTrue(r["saved"])                                            # 恢复前"现在的"也留了一份
        self.assertEqual(Path(os.path.join(root, r["saved"])).read_text(encoding="utf-8"), "现在的")
        st, r = self.req("POST", "/api/versions/restore?workspace=" + wid, {"path": "计划.md", "id": "versions/别的文件.md.20261201-090000"})
        self.assertEqual(st, 404)
        st, r = self.req("POST", "/api/versions/restore?workspace=" + wid, {"path": "../../etc/passwd"})
        self.assertEqual(st, 400)
        st, r = self.req("GET", "/api/versions?workspace=%s&path=%s" % (wid, "../x"))
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
