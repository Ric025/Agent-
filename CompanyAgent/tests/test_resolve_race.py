"""版本 37：很多线程同时解析同一个还没建好的目录时，不能有谁被判成"在工作区之外"。

20 个附件同时上传，每个都去解析、创建工作区里的 .agent/tmp。Windows 上 os.path.realpath 在这种时候
偶尔会返回带 \\\\?\\ 前缀的写法，和工作区的路径一比就成了"不在里面"（agent/policy.py 的 realpath）。
这个测试在 Windows 构建机上跑的才是真的检验。"""
import os
import tempfile
import threading
import time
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
    def test_many_threads_resolve_a_folder_that_comes_and_goes(self):
        root = tempfile.mkdtemp(prefix="ca_test_")
        stop, refused, made = threading.Event(), [], [0]
        real, seen = os.path.realpath, threading.local()

        def recorded(path, **kw):
            out = real(path, **kw)
            seen.last = getattr(seen, "last", [])[-3:] + [(str(path)[-40:], str(out)[-60:])]
            return out

        watch = patch.object(policy.os.path, "realpath", recorded)
        watch.start()
        self.addCleanup(watch.stop)

        def upload():
            while not stop.is_set():
                try:
                    target = policy.resolve(root, policy.INTERNAL_DIR + "/tmp")
                    os.makedirs(target, exist_ok=True)
                    made[0] += 1
                except policy.PathError as exc:
                    refused.append((str(exc), getattr(seen, "last", None)))     # 当时 realpath 给了什么
                    return
                except OSError:
                    pass                      # 正好被另一个线程删掉：不是这里要查的

        def sweep():
            while not stop.is_set():
                for name in (policy.INTERNAL_DIR + "/tmp", policy.INTERNAL_DIR):
                    try:
                        os.rmdir(os.path.join(root, name))
                    except OSError:
                        pass

        threads = [threading.Thread(target=upload, daemon=True) for _ in range(8)]
        threads += [threading.Thread(target=sweep, daemon=True) for _ in range(2)]
        for t in threads:
            t.start()
        time.sleep(3)
        stop.set()
        for t in threads:
            t.join(5)
        self.assertEqual(refused, [])
        self.assertGreater(made[0], 50)


if __name__ == "__main__":
    unittest.main()
