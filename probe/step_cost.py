"""量一步要花多少时间在记账上（SQLite 提交、fsync、换文件）。Linux 和 Windows 上各跑一遍对比。

    python probe/step_cost.py [步数]

做法：把 sqlite3.connect 换成带计时的连接和游标，把 os.fsync / os.replace 包一层，
然后用假模型各跑一遍旧内核和 LangGraph 内核（每步读一个不同的文件），打印每步耗时和钱花在哪。
环境变量 PROBE_SYNC=NORMAL 时给 checkpoints.db 的连接加 PRAGMA synchronous=NORMAL，用来对比。
"""
import os, sys, time, sqlite3, threading, tempfile, collections

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "CompanyAgent")
sys.path[:0] = [APP, os.path.join(APP, "tests")]

COST = collections.defaultdict(lambda: [0, 0.0])      # (库, 动作) → [次数, 秒]
LOCK = threading.Lock()
SYNC = os.environ.get("PROBE_SYNC", "")


def add(key, seconds):
    with LOCK:
        row = COST[key]
        row[0] += 1
        row[1] += seconds


def kind(sql):
    word = (sql or "").lstrip().split(None, 1)[0].upper() if (sql or "").strip() else "?"
    return word if word in ("INSERT", "UPDATE", "DELETE", "REPLACE", "SELECT", "PRAGMA", "BEGIN", "COMMIT", "CREATE") else "其他"


class Cursor(sqlite3.Cursor):
    def execute(self, sql, *a):
        t = time.perf_counter()
        try:
            return super().execute(sql, *a)
        finally:
            add((self.connection.label, kind(sql)), time.perf_counter() - t)

    def executemany(self, sql, *a):
        t = time.perf_counter()
        try:
            return super().executemany(sql, *a)
        finally:
            add((self.connection.label, kind(sql) + "*"), time.perf_counter() - t)

    def executescript(self, sql):
        t = time.perf_counter()
        try:
            return super().executescript(sql)
        finally:
            add((self.connection.label, "SCRIPT"), time.perf_counter() - t)


class Connection(sqlite3.Connection):
    label = "?"

    def cursor(self, factory=Cursor):
        return super().cursor(factory)

    def execute(self, sql, *a):
        return self.cursor().execute(sql, *a)

    def executemany(self, sql, *a):
        return self.cursor().executemany(sql, *a)

    def executescript(self, sql):
        return self.cursor().executescript(sql)

    def commit(self):
        t = time.perf_counter()
        try:
            return super().commit()
        finally:
            add((self.label, "commit()"), time.perf_counter() - t)


_connect = sqlite3.connect


def connect(database, *a, **kw):
    kw.setdefault("factory", Connection)
    con = _connect(database, *a, **kw)
    if isinstance(con, Connection):
        con.label = os.path.basename(str(database)).split("?")[0] or "?"
        if SYNC and con.label == "checkpoints.db":
            sqlite3.Connection.execute(con, "PRAGMA synchronous=" + SYNC)
    return con


def wrap(module, name, label):
    original = getattr(module, name)

    def timed(*a, **kw):
        t = time.perf_counter()
        try:
            return original(*a, **kw)
        finally:
            add(("文件", label), time.perf_counter() - t)
    setattr(module, name, timed)


def raw(mode, n=200):
    """裸的 SQLite：WAL 下每次提交要多久。"""
    d = tempfile.mkdtemp(prefix="probe_sql_")
    con = _connect(os.path.join(d, "t.db"), isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=" + mode)
    con.execute("CREATE TABLE t(a INTEGER PRIMARY KEY, b TEXT)")
    t = time.perf_counter()
    for i in range(n):
        con.execute("INSERT INTO t(b) VALUES(?)", ("x" * 2000,))
    cost = (time.perf_counter() - t) / n
    con.close()
    return cost * 1000


def run(kernel, steps):
    from helpers import Env, wait_until
    COST.clear()
    script = [{"content": "", "tool_calls": [("read_file", {"path": "f%02d.txt" % i})]} for i in range(steps)] + [{"content": "做完了。"}]
    extra = {"kernel": kernel, "model": {"retries": 0}} if kernel == "langgraph" else {"kernel": kernel}
    env = Env(script, mode="full", **extra)
    try:
        for i in range(steps):
            env.write("f%02d.txt" % i, "第 %d 份文件的内容。\n" % i * 20)
        t = time.perf_counter()
        sid = env.start("把这 %d 份文件挨个读一遍" % steps)
        ok = wait_until(lambda: env.status(sid) in ("idle", "done", "paused", "error", "waiting"), 180)
        wall = time.perf_counter() - t
        done = len(env.results(sid))
        status = env.status(sid)
    finally:
        env.close()
    rows = sorted(COST.items(), key=lambda kv: -kv[1][1])
    total = sum(v[1] for _, v in rows)
    print("\n== %s 内核：%d 步，状态 %s，共 %.2f 秒，每步 %.0f 毫秒；计到的记账 %.2f 秒（%.0f%%）" % (
        kernel, done, status, wall, wall / max(1, done) * 1000, total, total / max(wall, 1e-9) * 100))
    for (db, what), (count, seconds) in rows[:14]:
        print("   %-16s %-10s %5d 次  %7.3f 秒  平均 %6.2f 毫秒" % (db, what, count, seconds, seconds / count * 1000))
    return wall / max(1, done)


def main():
    steps = int(sys.argv[1]) if len(sys.argv) > 1 else 12
    print("系统 %s，Python %s，SQLite %s，临时目录 %s，PROBE_SYNC=%s" % (
        sys.platform, sys.version.split()[0], sqlite3.sqlite_version, tempfile.gettempdir(), SYNC or "(不改)"))
    for mode in ("FULL", "NORMAL", "OFF"):
        print("裸 SQLite，WAL + synchronous=%s：每次提交 %.2f 毫秒" % (mode, raw(mode)))
    sqlite3.connect = connect
    wrap(os, "fsync", "fsync")
    wrap(os, "replace", "replace")
    for kernel in ("builtin", "langgraph"):
        try:
            run(kernel, steps)
        except Exception as e:
            print("%s 内核没跑成：%s: %s" % (kernel, type(e).__name__, e))


if __name__ == "__main__":
    main()
