"""在本机界面新建真实项目，或由代理在工作区里建一个空文件夹。只操作临时目录。"""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from agent import policy, toolsets
from agent.loop import Runner
from agent.tools import REGISTRY, ToolError, available
from helpers import ApiCase, Case


CREATE = "/api/workspaces/create"


class ProjectFolders(ApiCase):
    def create(self, name, parent=None, **kw):
        return self.req("POST", CREATE, {"parent": self.e.root if parent is None else parent, "name": name}, **kw)

    def test_real_folder_add_existing_unchanged_and_detach(self):
        p = Path(self.e.root) / "入职 资料"
        self.assertEqual(self.req("POST", "/api/workspaces", {"path": str(p)})[0], 400)
        self.assertFalse(p.exists())
        code, ws = self.create(p.name)
        self.assertEqual(code, 200, ws)
        self.assertTrue(p.samefile(ws["path"]))
        self.assertEqual(list(p.iterdir()), [])
        self.assertEqual(ws["name"], p.name)
        self.assertFalse(ws.get("is_default"))
        self.assertEqual(ws["egress"], "intranet")
        self.assertEqual(self.req("POST", "/api/workspaces", {"path": str(p)})[1]["id"], ws["id"])
        self.assertEqual(self.create(p.name)[0], 409)
        (p / "原件").write_bytes(b"original")
        self.assertEqual(self.req("DELETE", "/api/workspaces/" + ws["id"])[0], 200)
        self.assertEqual((p / "原件").read_bytes(), b"original")

    def test_explicit_parent_and_default_files(self):
        d = self.e.rt.ensure_default_workspace()
        for path in (self.e.tmp, d["path"]):
            with self.subTest(parent=path):
                status, item = self.create("季度招聘", path)
                self.assertEqual(status, 200, item)
                self.assertTrue((Path(path) / "季度招聘").samefile(item["path"]))

    def test_auth_names_and_private_paths(self):
        count = len(self.e.rt.store.workspaces())
        self.assertIn(self.create("拒绝", token=False)[0], (401, 403))
        for item in ("", " ", None, 1, ["A"], ".", "..", "../逃逸", "/abs", r"D:\bad", "a\\b", "a/b",
                     ".agent", ".AgEnT", "A.", "A ", "aux.txt", "COM¹", "NUL", "x:y", "x?y", "x\x00y", "a\nb", "a"*256):
            with self.subTest(name=item):
                self.assertEqual(self.create(item)[0], 400)
        for parent in ("", "..", ".", os.path.join(self.e.root, "不存在"), 1, self.e.home):
            with self.subTest(parent=parent):
                self.assertEqual(self.create("项目", parent)[0], 400)
        self.assertEqual(list(Path(self.e.root).iterdir()), [])
        self.assertEqual(len(self.e.rt.store.workspaces()), count)

    def test_suggestions_hide_internal_and_external_paths(self):
        from urllib.parse import urlencode
        root = Path(self.e.root)
        for name in (".agent", ".hidden", "样本"):
            (root/name).mkdir()
        for i in range(34):
            (root/f"样本{i:02d}.csv").touch()
        try:
            (root/"链接").symlink_to(self.e.tmp, target_is_directory=True)
        except OSError:
            pass
        def suggest(q="", path="."):
            return self.req("GET", "/api/files?" + urlencode(dict(workspace=self.e.ws["id"], suggest=1, q=q, path=path)))
        code, data = suggest()
        self.assertEqual(code, 200)
        self.assertLessEqual(len(data["items"]), 12)
        self.assertTrue(all(item["name"].startswith("样本") for item in data["items"]))
        self.assertEqual([d["name"] for d in suggest("33.CSV")[1]["items"]], ["样本33.csv"])
        self.assertEqual(suggest(path=".agent")[0], 400)
        self.assertEqual(suggest(path="../")[0], 400)

    def test_collisions_race_and_error_cleanup(self):
        existing = Path(self.e.root, "原件")
        existing.write_bytes(b"safe")
        self.assertEqual(self.create("原件")[0], 409)
        self.assertEqual(existing.read_bytes(), b"safe")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.create, ["同一项目"] * 4))
        self.assertEqual(sorted(code for code, _ in results), [200, 409, 409, 409])
        self.assertEqual(sum(w["name"] == "同一项目" for w in self.e.rt.store.workspaces()), 1)
        with mock.patch("os.mkdir", side_effect=PermissionError):
            self.assertEqual(self.create("写保护")[0], 403)
        with mock.patch.object(self.e.rt.store, "add_workspace", side_effect=OSError("模拟存储失败")):
            self.assertEqual(self.create("回滚")[0], 500)
        self.assertFalse(Path(self.e.root, "回滚").exists())
        self.assertFalse(Path(self.e.root, "写保护").exists())


class FolderTool(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.ctx = Runner(self.e.rt, self.e.new_session(), self.e.mock).ctx
        self.root = Path(self.e.root)

    def test_empty_folder_obeys_permissions_and_discovery(self):
        tool = REGISTRY["create_folder"]
        self.assertEqual(tool.risk_of(self.ctx, {"path": "项目"}), "create")
        self.assertEqual(policy.decide("create", "manual"), "ask")
        self.assertFalse(tool.sub_ok)
        self.assertNotIn("create_folder", [t.name for t in available(self.ctx, sub=True)])
        for prompt in ("帮我创建文件夹 项目", "请建一个招聘项目文件夹", "新建目录", "create a folder"):
            self.assertIn("folders", dict(toolsets.signals(prompt)))
        self.assertEqual(tool.handler(self.ctx, path="项目")["path"], "项目")
        self.assertEqual(tool.handler(self.ctx, path="项目/简历")["path"], "项目/简历")
        self.assertEqual(list((self.root/"项目"/"简历").iterdir()), [])
        with self.assertRaisesRegex(ToolError, "已存在"):
            tool.handler(self.ctx, path="项目")

    def test_cannot_write_outside_or_through_link(self):
        handler = REGISTRY["create_folder"].handler
        outside = Path(self.e.tmp, "外部")
        outside.mkdir()
        for name in ("../bad", str(outside / "bad"), ".agent/versions", ".agent", "NUL", "d:stream", "A/../../bad"):
            with self.subTest(path=name), self.assertRaises((ToolError, policy.PathError)):
                handler(self.ctx, path=name)
        try:
            (self.root / "链接").symlink_to(outside, target_is_directory=True)
            (self.root / "未建").symlink_to(self.root / "替身", target_is_directory=True)
        except OSError as exc:
            self.skipTest("系统未授权符号链接：" + str(exc))
        for name in ("链接/bad", "未建"):
            with self.subTest(path=name), self.assertRaises((ToolError, policy.PathError)):
                handler(self.ctx, path=name)
        self.assertFalse((self.root / "替身").exists())
        self.assertEqual(list(outside.iterdir()), [])
