"""版本 38：LangGraph 的检查点库（checkpoints.db）和账本库一样用 WAL + synchronous=NORMAL。

LangGraph 每一步往检查点库提交将近 20 次。SQLite 默认的 synchronous=FULL 每次提交都等磁盘落盘，
在 Windows 上这一等就是几毫秒（构建机上量到 5.6 毫秒，一步 134 毫秒里 84% 花在这上面）。
NORMAL 下库不会坏，程序崩溃或被强行关掉也不丢；只有断电或系统崩溃时最后几次提交可能回退（sqlite.org/wal.html）。
这里看住两件事：设置确实生效；被强行关掉（不正常关闭连接）之后，已经提交的检查点还在。"""
import os, sqlite3, subprocess, sys, textwrap, unittest

from helpers import Case, HAS_LG, LG_SKIP


@unittest.skipUnless(HAS_LG, LG_SKIP)
class CheckpointSync(Case):
    def test_checkpoint_database_uses_wal_with_normal_sync(self):
        e = self.lg_env([{"content": "好的。"}])
        sid = e.start("你好")
        self.assertTrue(e.wait_status(sid, "done", "idle"))
        saver = e.rt.lg.saver()
        self.assertEqual(saver.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(saver.conn.execute("PRAGMA synchronous").fetchone()[0], 1)          # 1 = NORMAL
        ledger = e.rt.store.db
        self.assertEqual(ledger.execute("PRAGMA synchronous").fetchone()[0], 1)              # 账本库一直是这样
        self.assertTrue(os.path.isfile(os.path.join(e.home, "checkpoints.db")))

    def test_commits_survive_the_process_being_killed(self):
        """另起一个进程按同样的设置写 50 次提交，不关连接直接 os._exit：重新打开，50 条都在。"""
        e = self.env([])
        path = os.path.join(e.tmp, "killed.db")
        code = textwrap.dedent('''
            import os, sqlite3, sys
            con = sqlite3.connect(sys.argv[1], check_same_thread=False)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("CREATE TABLE writes(n INTEGER PRIMARY KEY, body TEXT)")
            con.commit()
            for n in range(50):
                con.execute("INSERT INTO writes(n, body) VALUES(?, ?)", (n, "x" * 4000))
                con.commit()
            os._exit(9)
        ''')
        done = subprocess.run([sys.executable, "-c", code, path], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 9, done.stderr.decode("utf-8", "replace")[-400:])
        con = sqlite3.connect(path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*), MAX(n) FROM writes").fetchone(), (50, 49))
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
