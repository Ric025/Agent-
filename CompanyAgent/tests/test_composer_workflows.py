"""临时工作区、合成文档、本机服务。覆盖 @ 引用、模板和多窗口配置。"""
import json
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from helpers import ApiCase, Case, HAS_LG, wait_until


class References(ApiCase):
    def setUp(self):
        super().setUp()
        self.root, self.wid = Path(self.e.root), self.e.ws["id"]
        for d in ("行政/本月", "招聘", ".内部", ".agent"):
            (self.root/d).mkdir(parents=True)
            (self.root/d/"名册 汇总.csv").write_text(d + ",0001", encoding="utf8")

    def suggest(self, q="", path=".", token=True):
        return self.req("GET", "/api/files?" + urlencode(dict(workspace=self.wid, suggest=1, q=q, path=path)), token=token)

    def attach(self, name):
        return self.req("POST", "/api/sessions", dict(workspace_id=self.wid, files=[name], text="只读编号"))

    def test_bounded_nested_search_returns_unambiguous_relative_paths(self):
        self.assertEqual(self.suggest(token=False)[0], 403)
        code, data = self.suggest("名册 汇总.CSV")
        self.assertEqual(code, 200)
        self.assertCountEqual([r["path"] for r in data["items"]], ["招聘/名册 汇总.csv", "行政/本月/名册 汇总.csv"])
        self.assertFalse(data["truncated"])
        self.assertEqual([r["path"] for r in self.suggest("名册", "行政/")[1]["items"]], ["行政/本月/名册 汇总.csv"])
        (self.root/"行政"/"Résumé.txt").touch()
        self.assertEqual(len(self.suggest("RE\u0301SUME\u0301")[1]["items"]), 1)
        for i in range(20):
            (self.root/"招聘"/("名册%02d.csv" % i)).touch()
        rows = self.suggest("名册")[1]
        self.assertEqual(len(rows["items"]), 12)
        self.assertTrue(rows["truncated"])
        self.assertEqual([d["name"] for d in self.suggest("名册19")[1]["items"]], ["名册19.csv"])

    def test_exact_file_after_listing_limit_still_requires_a_safe_name(self):
        folder = self.root/"招聘"
        for name in ("预算Q4.CSV", ".隐藏.csv", "id_rsa", "会议.txt"):
            (folder/name).touch()
        # 空的枚举预算可稳定复现目标位于最后一项的情形，不依赖平台目录顺序。
        with mock.patch("agent.references.MAX_ENTRIES", 0):
            status, data = self.suggest("预算Q4.CSV", "招聘/")
            self.assertEqual(status, 200)
            self.assertEqual([r["path"] for r in data["items"]], ["招聘/预算Q4.CSV"])
            self.assertTrue(data["truncated"])
            self.assertTrue(data["incomplete"])
            for query in ("预算", "id_rsa", ".隐藏.csv", "../行政/本月/名册 汇总.csv", "不存在"):
                with self.subTest(query=query):
                    self.assertEqual(self.suggest(query, "招聘/")[1]["items"], [])
        self.assertFalse(self.e.rt.store.sessions())

    def test_reject_hidden_secret_escape_and_deleted_before_session_creation(self):
        (self.root/"id_rsa").write_text("synthetic")
        (self.root/"~$草稿").touch()
        count = len(self.e.rt.store.sessions())
        for name in (".agent/名册 汇总.csv", ".内部/名册 汇总.csv", "id_rsa", "~$草稿", "招聘",
                     "../outside", "招聘/../招聘/名册 汇总.csv", "不存在", "/etc/passwd", "C:\\a", "a\0b"):
            with self.subTest(name=name):
                self.assertEqual(self.attach(name)[0], 400)
        for name in ("招聘/../招聘", ".agent", "/tmp", str(self.root), ".内部"):
            self.assertEqual(self.suggest(path=name)[0], 400, name)
        picked = self.suggest("名册")[1]["items"][0]["path"]
        (self.root/picked).unlink()
        self.assertEqual(self.attach(picked)[0], 400)
        self.assertEqual(len(self.e.rt.store.sessions()), count)

    def test_reject_even_inside_links_and_changed_parent(self):
        try:
            (self.root/"捷径").symlink_to("招聘", target_is_directory=True)
            (self.root/"别名.csv").symlink_to("招聘/名册 汇总.csv")
        except OSError:
            self.skipTest("当前账户不能创建符号链接")
        self.assertEqual(self.suggest(path="捷径")[0], 400)
        self.assertEqual(self.suggest("别名")[1]["items"], [])
        with mock.patch("agent.references.MAX_ENTRIES", 0):
            self.assertEqual(self.suggest("别名.csv")[1]["items"], [])
            self.assertEqual(self.suggest("名册 汇总.csv", "捷径")[0], 400)
        self.assertEqual(self.attach("别名.csv")[0], 400)
        chosen = self.suggest("名册", "招聘")[1]["items"][0]["path"]
        (self.root/"招聘").rename(self.root/"旧")
        (self.root/"招聘").symlink_to(self.root/"旧", target_is_directory=True)
        self.assertEqual(self.attach(chosen)[0], 400)

    def test_reference_does_not_follow_a_replaced_workspace(self):
        outside = self.root.parent/"另一个目录"
        outside.mkdir()
        (outside/"外部.csv").write_bytes(b"outside")
        self.root.rename(self.root.parent/"已移动")
        try:
            self.root.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("当前账户不能创建符号链接")
        self.assertEqual(self.suggest("外部")[0], 400)
        self.assertEqual(self.attach("外部.csv")[0], 400)

    def test_reference_rejects_redirected_ancestor_of_registered_workspace(self):
        parent = self.root/"分类"
        project = parent/"新项目"
        project.mkdir(parents=True)
        (project/"资料.csv").write_text("原目录", encoding="utf8")
        code, ws = self.req("POST", "/api/workspaces", {"path": str(project)})
        self.assertEqual(code, 200)
        self.wid = ws["id"]
        self.assertEqual(self.suggest("资料")[1]["items"][0]["path"], "资料.csv")
        other = self.root.parent/"另一个分类"
        (other/"新项目").mkdir(parents=True)
        (other/"新项目"/"资料.csv").write_text("另一个目录", encoding="utf8")
        parent.rename(self.root/"已移动的分类")
        try:
            parent.symlink_to(other, target_is_directory=True)
        except OSError:
            self.skipTest("当前账户不能创建符号链接")
        self.assertEqual(self.suggest("资料")[0], 400)
        self.assertEqual(self.attach("资料.csv")[0], 400)
        self.assertFalse(self.e.rt.store.sessions())
        # 只有显式选择另一个位置才可引用其中的文件，不能复用旧项目对话。
        code, new = self.req("POST", "/api/workspaces", {"path": str(other/"新项目")})
        self.assertEqual(code, 200)
        self.assertNotEqual(new["id"], ws["id"])
        self.wid = new["id"]
        self.assertEqual(self.suggest("资料")[0], 200)

    def test_template_files_bound_to_workspace_without_implicit_reads(self):
        a, b = "招聘/名册 汇总.csv", "行政/本月/名册 汇总.csv"
        body = dict(id="reconcile", values={"销售明细": a, "财务入账表": b}, workspace_id=self.wid)
        url = "/api/templates/render"
        code, out = self.req("POST", url, body)
        self.assertEqual(code, 200, out)
        self.assertEqual(out["files"], [a, b])
        self.assertIn(b, out["text"])
        self.assertNotIn("0001", out["text"])
        for bad in ("未上传.csv", "../越界", ".内部/名册 汇总.csv"):
            body["values"]["销售明细"] = bad
            self.assertEqual(self.req("POST", url, body)[0], 400)
        del body["workspace_id"]  # 模板管理页仅预览文字
        self.assertEqual(self.req("POST", url, body)[0], 200)


class WindowConsistency(ApiCase):
    def test_stale_composer_rejected_before_even_creating_a_session(self):
        self.req("POST", "/api/settings", {"approval_mode": "full"})
        req = Request("http://127.0.0.1:%d/api/sessions" % self.srv.port,
                      json.dumps(dict(workspace_id=self.e.ws["id"], text="只读编号")).encode(),
                      {"X-Token": self.srv.token, "Content-Type": "application/json", "X-Approval-Mode": "auto"})
        count = len(self.e.rt.store.sessions())
        with self.assertRaises(HTTPError) as err:
            with urlopen(req, timeout=5):
                pass
        with err.exception as response:
            self.assertEqual(response.code, 409)
            self.assertEqual(json.load(response)["code"], "approval_changed")
        self.assertEqual(len(self.e.rt.store.sessions()), count)

    def test_two_windows_cannot_overwrite_each_other_during_settings_validation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest.mock import patch
        from agent import server
        cfg = self.e.cfg
        gate = Barrier(2)
        original = server.Handler.body

        def both_read(handler):
            received = original(handler)
            gate.wait(timeout=6)  # 两个旧页面都通过了第一次检查
            return received

        def change(mode):
            req = Request("http://127.0.0.1:%d/api/settings" % self.srv.port,
                          json.dumps(dict(approval_mode=mode)).encode(),
                          {"X-Token": self.srv.token, "Content-Type": "application/json", "X-Approval-Mode": "auto"})
            try:
                with urlopen(req, timeout=10) as response:
                    return mode, response.status
            except HTTPError as err:
                with err as response:
                    return mode, response.code

        self.assertEqual(cfg.get("approval_mode"), "auto")
        with patch.object(server.Handler, "body", both_read), ThreadPoolExecutor(2) as pool:
            codes = dict(pool.map(change, ["manual", "full"]))
        self.assertCountEqual(codes.values(), [200, 409])
        self.assertEqual(codes[cfg.get("approval_mode")], 200)
        self.assertEqual(json.loads(Path(cfg.path).read_text(encoding="utf8"))["approval_mode"], cfg.get("approval_mode"))

    def test_model_errors_describe_gateway_status_without_its_raw_body(self):
        if not HAS_LG:
            self.skipTest("需要正式内核")
        from agent.lg.kernel import describe_model_error
        for code, hint in [(401, "授权"), (403, "授权"), (429, "频率"), (503, "暂时不可用"), (504, "暂时不可用")]:
            with self.subTest(status=code):
                error = RuntimeError("SYNTHETIC_GATEWAY_BODY")
                error.status_code = code
                message = describe_model_error(error)
                self.assertIn("HTTP %d" % code, message)
                self.assertIn(hint, message)
                self.assertNotIn("SYNTHETIC_GATEWAY_BODY", message)
        self.assertIn("无法处理的内容", describe_model_error(KeyError("choices")))

    def test_unreachable_and_misnamed_models_are_explained_in_plain_words(self):
        """版本 38：连不上、超时、模型名或地址填错——以前把英文的异常名直接丢给用户（OpenAIConnectionError: Connection error.）。"""
        if not HAS_LG:
            self.skipTest("需要正式内核")
        import httpx
        import openai
        from agent.lg.kernel import describe_model_error
        request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
        text = describe_model_error(openai.APIConnectionError(message="Connection error.", request=request))
        self.assertIn("连不上模型服务", text)
        self.assertIn("公司内网", text)
        self.assertNotIn("Error", text)
        text = describe_model_error(openai.APITimeoutError(request))
        self.assertIn("很久没有回应", text)
        self.assertNotIn("Error", text)
        self.assertIn("连不上模型服务", describe_model_error(httpx.ConnectError("refused", request=request)))
        self.assertIn("连不上模型服务", describe_model_error(ConnectionRefusedError(111, "refused")))
        self.assertIn("很久没有回应", describe_model_error(TimeoutError("timed out")))

        def not_found(message):
            response = httpx.Response(404, request=request, json={"object": "error", "message": message, "code": 404})
            return openai.NotFoundError(message, response=response, body={"message": message})
        text = describe_model_error(not_found("The model `deepseek-v4.1-flash` does not exist."))
        self.assertIn("没有这个名字的模型", text)
        self.assertIn("模型名", text)
        self.assertNotIn("does not exist", text)
        text = describe_model_error(not_found("Not Found"))
        self.assertIn("地址不对", text)
        self.assertIn("/v1", text)
        try:
            from langchain_openai.chat_models.base import OpenAIConnectionError, OpenAIModelNotFoundError
        except ImportError:
            return
        self.assertIn("连不上模型服务", describe_model_error(OpenAIConnectionError(message="Connection error.", request=request)))

    def test_model_list_distinguishes_unauthorized_and_offline(self):
        from unittest.mock import patch
        from agent import server
        for status, alive in [(401, None), (403, None), (404, None), (503, False)]:
            with patch("agent.capability.ping", return_value=status):
                state, items, msg = server._served({})
                self.assertEqual((state, items), (alive, []))
                self.assertIn(str(status), msg)
                if status in (401, 403):
                    self.assertIn("权限", msg)

    def test_model_card_refuses_an_index_reused_by_another_service(self):
        cfg = self.e.cfg
        a, b = [{"name": n, "base_url": "http://127.0.0.1:1/v1", "model": "model" + n} for n in ("A", "B")]
        cfg.update({"endpoints": [b, a]})
        code, out = self.req("POST", "/api/model", {"service": 0, "expected": a, "model": "otherA"})
        self.assertEqual((code, out["code"]), (409, "models_changed"))
        self.assertEqual(cfg.get("endpoints"), [b, a])

    def test_locked_approval_and_model_never_overwrite_local_values(self):
        cfg = self.e.cfg
        before = Path(cfg.path).read_bytes()
        eps = [{"name": "locked1", "base_url": "http://127.0.0.1:1/v1", "model": "modelA"},
               {"name": "locked2", "base_url": "http://127.0.0.1:2/v1", "model": "modelB"}]
        cfg.set_overlay({"locked": {("approval_mode",): "manual", ("endpoints",): eps}})
        self.assertTrue(self.req("GET", "/api/state")[1]["approval_locked"])
        self.assertTrue(self.req("GET", "/api/models")[1]["locked"])
        self.assertEqual(self.req("POST", "/api/settings", {"approval_mode": "full"})[0], 400)
        for body in ({"service": 1, "model": "modelA"}, {"name": "modelB"}):
            self.assertEqual(self.req("POST", "/api/model", body)[0], 409)
            self.assertEqual(before, Path(cfg.path).read_bytes())
        cfg.set_overlay(None)
        self.assertNotEqual(cfg.get("endpoints")[0].get("name"), "locked2")


class ReceiptAndScope(Case):
    def test_vision_route_and_usage_survive_another_model_becoming_preferred(self):
        from unittest.mock import patch
        from agent import capability
        from test_capability import IMG, RealEnv
        from fake_openai import FakeOpenAI
        a = FakeOpenAI("Text", model="brief-text", max_len=32768, vision=False, tools=True)
        b = FakeOpenAI("View", model="big-vision", max_len=131072, vision=True, tools=True)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        for kernel in (["builtin", "langgraph"] if HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel), patch.object(capability.Capabilities, "start"):
                env = RealEnv([a.endpoint(), b.endpoint(api_key="sk-do-not-record")], kernel=kernel)
                self.addCleanup(env.close)
                sid = env.session()
                env.say(sid, "请看图里的编号", images=[IMG])
                self.assertEqual(b.chats()[-1]["model"], "big-vision")
                env.cfg.update({"endpoints": [a.endpoint()]})
                st = env.rt.session_status(sid)
                self.assertEqual((st["model"], st["endpoint"]), ("big-vision", "View"))
                self.assertEqual(st["last_route"]["window"]["size"], 131072)
                self.assertEqual(st["window"]["size"], 32768)
                self.assertNotIn("sk-do-not-record", str(env.rt.store.events(sid)))
                self.assertNotIn(b.base_url, str(st["last_route"]))

    def test_approval_cannot_redirect_a_pending_reference(self):
        for kernel in (["builtin", "langgraph"] if HAS_LG else ["builtin"]):
            for changed in ("workspace", "file"):
                with self.subTest(kernel=kernel, changed=changed):
                    name = "演示人员.csv"
                    env = self.env([], mode="manual", kernel=kernel, memory={"auto": False})
                    store = env.rt.store
                    root = Path(env.tmp)/"项目"
                    root.mkdir()
                    (root/name).write_text("EXPECTED_ID", encoding="utf8")
                    other = Path(env.tmp)/"其他项目" if changed == "workspace" else root/"其他部门"
                    other.mkdir()
                    (other/name).write_text("REDIRECTED_ID", encoding="utf8")
                    sid = store.add_session(store.add_workspace("项目", str(root))["id"])["id"]
                    env.mock.script[:] = [{"tool_calls": [("read_file", {"path": name})]}, {"content": "待重新选择"}]
                    env.rt.send_message(sid, "核对表格", files=[name])
                    self.assertTrue(env.wait_status(sid, "waiting_approval", timeout=10))
                    action = store.actions(sid, states=("awaiting",))[0]
                    try:
                        if changed == "workspace":
                            root.rename(root.with_name("已移走"))
                            root.symlink_to(other, target_is_directory=True)
                        else:
                            (root/name).unlink()
                            (root/name).symlink_to(other/name)
                    except OSError:
                        self.skipTest("当前账户不能创建符号链接")
                    env.rt.decide(action["id"], True)
                    self.assertTrue(env.rt.wait_idle(sid, 10))
                    self.assertFalse(env.results(sid)[0]["ok"])
                    self.assertNotIn("REDIRECTED_ID", str(env.mock.calls))

    def test_missing_reference_does_not_fall_back_to_an_unrelated_library(self):
        from types import SimpleNamespace
        from agent import kb
        env = self.env()
        store = env.rt.store
        source = Path(env.tmp)/"资料库来源"
        source.mkdir()
        (source/"月报.csv").write_text("LIBRARY_DATA", encoding="utf8")
        lib = kb.create_library(store, "行政")
        kb.add_source(store, lib["id"], str(source))
        sid = env.new_session()
        ctx = SimpleNamespace(store=store, sid=sid, root=env.ws["path"], ws=env.ws, cfg=env.cfg)
        name = "行政/月报.csv"
        self.assertEqual(Path(kb.resolve_read(ctx, name)), (source/"月报.csv").resolve())
        store.add_event(sid, "user_message", {"text": "核对", "files": [name]})
        with self.assertRaises(kb.ReadPathError):
            kb.resolve_read(ctx, name)
        file = Path(ctx.root)/name
        file.parent.mkdir()
        file.write_text("WORKSPACE_DATA", encoding="utf8")
        self.assertEqual(Path(kb.resolve_read(ctx, name)), file)
        self.assertEqual(Path(kb.resolve_read(ctx, str(file))), file)
        file.unlink()
        with self.assertRaises(kb.ReadPathError):
            kb.resolve_read(ctx, "./" + name)

    def test_read_card_permission_does_not_allow_reading_external_files(self):
        for kernel in (["builtin", "langgraph"] if HAS_LG else ["builtin"]):
            with self.subTest(kernel=kernel):
                def read(path):
                    return {"tool_calls": [("read_file", {"path": path})]}
                env = self.env([], kernel=kernel, mode="manual")
                outside = Path(env.tmp)/"工作区外.txt"
                outside.write_text("OUTSIDE_MARKER", encoding="utf8")
                env.write("示例.txt", "SYNTHETIC")
                env.mock.script[:] = [read("示例.txt"), read("示例.txt"), read(str(outside)), {"content": "已停止"}]
                sid = env.start("核对工作区")
                def pending():
                    return env.rt.store.actions(sid, states=("awaiting",))
                self.assertTrue(wait_until(pending))
                card = pending()[0]
                self.assertEqual(card["risk"], "read")
                env.rt.decide(card["id"], True, always=True)
                self.assertTrue(wait_until(lambda: pending() and pending()[0]["risk"] == "read_outside"))
                self.assertEqual(env.rt.store.tool_setting("read_file"), "allow_inside")
                self.assertEqual(sum(x["risk"] == "read" for x in env.rt.store.actions(sid)), 2)
                env.rt.decide(pending()[0]["id"], False)
                self.assertTrue(env.rt.wait_idle(sid, 10))
                self.assertNotIn("OUTSIDE_MARKER", str(env.mock.calls))
