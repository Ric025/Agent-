"""版本 37：很多线程同时解析同一个还没建好的目录时，不能有谁被判成"在工作区之外"。

20 个附件同时上传，每个都去解析、创建工作区里的 .agent/tmp。Windows 上 os.path.realpath 在这种时候
偶尔会返回带 \\\\?\\ 前缀的写法，和工作区的路径一比就成了"不在里面"（agent/policy.py 的 realpath）。
这个测试在 Windows 构建机上跑的才是真的检验。"""
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import helpers  # noqa: F401  临时目录用规整后的写法
from agent import policy


class LongPrefix(unittest.TestCase):
    def test_prefix_is_removed_only_for_drive_and_share_paths(self):
        strip = policy.strip_long_prefix
        self.assertEqual(strip("\\\\?\\C:\\工作\\.agent\\tmp"), "C:\\工作\\.agent\\tmp")
        self.assertEqual(strip("\\\\?\\UNC\\文件服务器\\共享\\工作"), "\\\\文件服务器\\共享\\工作")
        for same in ("C:\\工作", "\\\\文件服务器\\共享", "\\\\?\\Volume{0b1c}\\x", "/home/zhang/工作", ""):
            self.assertEqual(strip(same), same)

    @unittest.skipUnless(os.name == "nt", "只有 Windows 有这种写法")
    def test_resolve_accepts_what_windows_returns_under_a_race(self):
        root = tempfile.mkdtemp(prefix="ca_test_")
        real = os.path.realpath

        def prefixed(path):
            out = real(path)
            return out if out.startswith("\\\\") else "\\\\?\\" + out      # 模拟核对失败、前缀没去掉

        with patch.object(policy.os.path, "realpath", prefixed):
            inside = policy.resolve(root, ".agent/tmp")
        self.assertEqual(inside, os.path.join(real(root), ".agent", "tmp"))
        with self.assertRaises(policy.PathError):
            policy.resolve(root, "..\\别处\\a.txt")


class Race(unittest.TestCase):
    def test_many_uploads_reach_a_new_workspace_at_the_same_moment(self):
        """和真的上传一样：一批线程同时去解析、创建同一个还不存在的 .agent/tmp；换新文件夹反复来，谁也不能被拒。
        （Windows 上这时 os.path.realpath 的核对会因为"刚才不存在、现在存在了一半"而失败，返回带前缀的写法。）"""
        refused, made = [], [0]
        for _ in range(40):
            root = tempfile.mkdtemp(prefix="ca_test_")
            gate = threading.Barrier(10)

            def upload():
                gate.wait(10)
                try:
                    target = policy.resolve(root, policy.INTERNAL_DIR + "/tmp")
                    os.makedirs(target, exist_ok=True)
                    again = policy.resolve(root, policy.INTERNAL_DIR + "/tmp")
                    made[0] += again == target
                except policy.PathError as exc:
                    refused.append(str(exc))

            threads = [threading.Thread(target=upload, daemon=True) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(15)
        self.assertEqual(refused, [])
        self.assertEqual(made[0], 400)


if __name__ == "__main__":
    unittest.main()
