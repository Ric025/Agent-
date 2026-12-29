"""测试公用：临时数据目录和工作区、带假模型的运行时、等待、消息顺序校验。"""
from __future__ import annotations
import os, shutil, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
if APP not in sys.path:
    sys.path.insert(0, APP)
os.environ.setdefault("COMPANYAGENT_SITE", "")      # 测试不读项目目录里的 site.json（那是这台电脑自己的模型地址）
# 临时目录用规整后的写法。程序里工作区存的是规整过的路径（store.add_workspace），测试拿临时目录去比：
# Windows 构建机的临时目录是 8.3 短路径（RUNNER~1），macOS 的 /var 是个链接，不规整就对不上。
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())

from agent.config import Config            # noqa: E402
from agent.runtime import Runtime          # noqa: E402
from agent.llm import MockLLM              # noqa: E402
from agent.context import validate_messages  # noqa: E402


# 慢机器（GitHub 的 Windows 构建机：几个测试同时跑、磁盘慢）上把"等它发生"的时限放宽几倍：CA_TEST_SLOW=3。
# 等到了就马上返回，所以只影响本来就要失败的情况。5 秒以下的等待多半是"确认它没发生"，不放宽。
SLOW = max(1.0, float(os.environ.get("CA_TEST_SLOW") or 1))


if SLOW > 1:
    # 浏览器测试里"等页面上出现什么、等某个请求回来"的默认时限也跟着放宽（page.set_default_timeout）。
    # 版本 37 在 Windows 构建机上遇到：两个文件各有一个测试卡在 6、7 秒的默认时限上，重跑又过。
    # 和上面一样，等到了就马上往下走；3 秒以下的多半是"确认它没出现"，不放宽。
    try:
        from playwright.sync_api import BrowserContext as _Context, Page as _Page
    except Exception:                      # 没装 Playwright：浏览器测试自己会跳过
        _Context = _Page = None

    def _slower(original):
        def set_default_timeout(self, timeout):
            return original(self, timeout * SLOW if timeout and timeout >= 3000 else timeout)
        set_default_timeout.scaled = True
        return set_default_timeout

    for _cls in (_Page, _Context):
        if _cls is not None and not getattr(_cls.set_default_timeout, "scaled", False):
            _cls.set_default_timeout = _slower(_cls.set_default_timeout)


def wait_until(pred, timeout=5.0, step=0.02):
    if timeout >= 5:
        timeout *= SLOW
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


TEST_ENDPOINT = {"name": "模型服务", "base_url": "http://127.0.0.1:8000/v1", "model": "", "api_key": "", "internal": True}


LEGACY_CONFIRM = ("delete", "original", "own_submit", "native_input", "skill")     # 版本 38 及以前全放行下仍然弹卡的那几种


class Env:
    """一套临时环境：数据目录 + 工作区目录 + 运行时。"""

    def __init__(self, script=None, mode="auto", budgets=None, mock=None, home=None, root=None, review=None, **cfg_patch):
        self.tmp = tempfile.mkdtemp(prefix="ca_test_")
        self.home = home or os.path.join(self.tmp, "home")
        self.root = root or os.path.join(self.tmp, "ws")
        os.makedirs(self.home, exist_ok=True)
        os.makedirs(self.root, exist_ok=True)
        self.cfg = Config(self.home)
        # 旧内核的测试固定用旧内核；新内核的测试（test_lg_*.py）传 kernel="langgraph"
        # full_confirm：版本 39 起全放行默认不弹确认卡（tests/test_full_autonomy.py 测的是这个默认）。
        # 这之前写的几百个测试用全放行跑流程，顺带验证批准卡本身的机制（卡上记的指纹、等批准时暂停、批准后情况变了作废……）。
        # 这些机制在「自动」「每步都问」下照旧在用，所以老测试保留原来的条件：全放行下这几种仍然弹卡。
        patch = {"approval_mode": mode, "kernel": "builtin", "full_confirm": list(LEGACY_CONFIRM)}
        if "endpoints" not in cfg_patch:
            # 程序默认一条模型都不预填（版本 34）。测试要有一条，放一条和以前的默认值一样的
            patch["endpoints"] = [dict(TEST_ENDPOINT)]
        if budgets:
            patch["budgets"] = budgets
        patch.update(cfg_patch)
        self.cfg.update(patch)
        self.mock = mock if mock is not None else MockLLM(script or [])
        # review：后台回顾用的假模型（MockLLM）。不给时回顾不运行，现有测试的脚本不会被它吃掉
        self.review = review
        self.rt = Runtime(self.cfg, lambda: self.mock, app_dir=APP, review_llm_factory=self._review_factory())
        self.ws = self.rt.store.workspaces()[0] if self.rt.store.workspaces() else self.rt.store.add_workspace("测试", self.root)
        self._closed = False
        if SLOW > 1:                        # 同上：等任务做完的时限放宽
            wait_idle = self.rt.wait_idle
            self.rt.wait_idle = lambda sid, timeout=10, *a, **kw: wait_idle(sid, timeout * SLOW if timeout >= 5 else timeout, *a, **kw)

    # ---- 便捷 ----
    def new_session(self):
        return self.rt.store.add_session(self.ws["id"])["id"]

    def start(self, text):
        sid = self.new_session()
        self.rt.send_message(sid, text)
        return sid

    def status(self, sid):
        return self.rt.store.session(sid)["status"]

    def wait_status(self, sid, *statuses, timeout=20.0):
        # 到了就马上返回；20 秒是给慢机器留的（Windows 构建机上磁盘慢，5 秒有时不够）
        ok = wait_until(lambda: self.status(sid) in statuses, timeout)
        return ok

    def events(self, sid, types=None):
        return self.rt.store.events(sid, types=types)

    def types(self, sid):
        return [e["type"] for e in self.rt.store.events(sid)]

    def results(self, sid):
        return [e["payload"] for e in self.rt.store.events(sid, types=("tool_result",))]

    def write(self, rel, text, own=False):
        """在工作区里放一个文件。own=True：算助手自己做出来的（成品登记里有它）；不写的是用户原有的文件——
        直接改它任何批准方式下都先问（版本 33）。"""
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as f:      # newline=""：Windows 上也原样写，不把 \n 换成 \r\n
            f.write(text)
        if own:
            self.own(rel)
        return p

    def own(self, rel):
        import hashlib, time, uuid
        with open(os.path.join(self.root, rel), "rb") as f:
            data = f.read()
        self.rt.store.x("INSERT INTO artifacts(id,session_id,workspace_id,path,version,hash,size,note,created) VALUES(?,?,?,?,?,?,?,?,?)",
                        ("f_" + uuid.uuid4().hex[:12], "", self.ws["id"], rel.replace(os.sep, "/"), 1,
                         hashlib.sha256(data).hexdigest()[:16], len(data), "测试", time.time()))

    def read(self, rel):
        with open(os.path.join(self.root, rel), encoding="utf-8") as f:
            return f.read()

    def restart(self, mock=None):
        """模拟进程重启：关掉旧运行时（不改账本状态），用同一个数据目录新开一个。"""
        self.rt.shutdown()
        self.mock = mock if mock is not None else MockLLM([])
        self.cfg = Config(self.home)
        self.rt = Runtime(self.cfg, lambda: self.mock, app_dir=APP, review_llm_factory=self._review_factory())
        return self.rt

    def _review_factory(self):
        return (lambda: self.review) if self.review is not None else None

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                self.rt.shutdown()
            except Exception:
                pass
            shutil.rmtree(self.tmp, ignore_errors=True)


def _has_lg():
    try:
        from agent import lg
        return lg.available()[0]
    except Exception:
        return False


HAS_LG = _has_lg()
LG_SKIP = "没有安装 LangChain / LangGraph（运行 tests/run_lg_tests.sh 会建虚拟环境装好再测）"


def no_dns():
    """测试里不去查域名（agent/egress.py 的 resolves_inside）：要测它的地方自己换一个假的。"""
    from agent import egress
    egress.RESOLVE = None
    egress.forget_dns()


no_dns()


def no_ocr():
    """测试里默认当成没有本机文字识别（版本 33）：不管这台电脑上装没装，结果都一样。要用的测试自己换上假的引擎（ocr.reset）。"""
    from agent import ocr
    ocr.disable("没有装文字识别组件（测试）")


no_ocr()


class Case(unittest.TestCase):
    """每个测试结束时关掉运行时、删临时目录，并检查假模型收到的每次请求消息顺序都合法。"""

    def setUp(self):
        no_ocr()
        self.envs = []

    def env(self, *a, **kw):
        e = Env(*a, **kw)
        self.envs.append(e)
        return e

    def lg_env(self, *a, **kw):
        """新内核的环境：kernel=langgraph；模型不重试（假模型脚本里的错误要原样暴露）。"""
        kw.setdefault("kernel", "langgraph")
        model = dict(kw.pop("model", {}) or {})
        model.setdefault("retries", 0)
        kw["model"] = model
        return self.env(*a, **kw)

    def tearDown(self):
        for e in self.envs:
            self.check_calls(e.mock)
            if e.review is not None:
                self.check_calls(e.review)
        for e in self.envs:
            e.close()

    def check_calls(self, mock):
        for i, msgs in enumerate(getattr(mock, "calls", [])):
            errs = validate_messages(msgs)
            self.assertEqual(errs, [], "第 %d 次模型请求的消息顺序不合法：%s" % (i + 1, errs))


class ApiCase(Case):
    """起一个本机 HTTP 服务的测试基类：self.e 是环境，self.req(...) 发请求。"""
    script = []
    env_kw = {}

    def setUp(self):
        super().setUp()
        from agent.server import make_server
        self.e = self.env(list(self.script), **dict(self.env_kw))
        self.srv = make_server(self.e.rt, 0)
        self.srv.start()

    def tearDown(self):
        self.srv.stop()
        super().tearDown()

    def req(self, method, path, body=None, token=True, raw=False):
        import http.client, json
        c = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", "127.0.0.1:%d" % self.srv.port)
        if token:
            c.putheader("X-Token", self.srv.token if token is True else token)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        payload = r.read()
        c.close()
        if raw:
            return r.status, payload, dict(r.getheaders())
        return r.status, (json.loads(payload.decode("utf-8")) if payload else None)
