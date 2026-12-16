"""执行轨迹只显示本轮能核对的记录，查询既不访问模型也不使用文件工具。"""
import json
import os
from unittest.mock import patch
from helpers import Case


class Trace(Case):
    def setUp(self):
        super().setUp()
        self.e = self.env([])
        self.db = self.e.rt.store
        self.sid = self.e.new_session()
        self.secret = "正文和账号不出现在诊断中"
        self.first = self.event("user_message", text=self.secret, files=["档案/甲.txt", "乙.pdf"])

    def event(self, kind, sid=None, **args):
        return self.db.add_event(sid or self.sid, kind, args)["seq"]

    def inspect(self, turn=None):
        from agent.traceview import project
        before = self.db.last_seq()
        with patch("agent.filecontext._still_current", side_effect=AssertionError("查询不应检查磁盘")), \
                patch("agent.tools.fs.read_doc", side_effect=AssertionError("禁止再次读文件")):
            result = project(self.db, self.sid, turn)
        self.assertEqual(self.db.last_seq(), before)
        self.assertNotIn(self.secret, json.dumps(result, ensure_ascii=False))
        return result

    def test_batch_program_and_typed_errors_do_not_expose_ids_or_payloads(self):
        self.event("tool_started", tool="read_file", call_id="x", batch_id=self.secret, parent_action_id=self.secret)
        self.event("tool_result", tool="read_file", call_id="x", content=self.secret, ok=False, code="timeout")
        self.event("tool_result", tool="read_file", call_id="y", content=self.secret, ok=False, code=self.secret)
        first, second = [r for r in self.inspect()["events"] if r["kind"] == "tool"]
        self.assertTrue(first["batch"])
        self.assertTrue(first["nested"])
        self.assertEqual(first["code"], "timeout")
        self.assertNotIn("code", second)

    def test_turns_scope_usage_retry_summary_and_no_payloads(self):
        self.event("assistant_message", content=self.secret, usage={"prompt_tokens": 100, "completion_tokens": 6})
        self.event("model_retry", http_status=503, note=self.secret)
        self.event("summary", automatic=True, text=self.secret, attempts=1,
                   usage={"prompt_tokens": 60, "completion_tokens": 12})
        self.event("assistant_message", content=self.secret, auto_read=True)
        self.event("notice", file_coverage=True, text=self.secret)
        self.event("status", status="done", verification_gap=True)
        follow = self.event("user_message", text="回执")
        self.event("assistant_message", content=self.secret)
        earlier = self.inspect(self.first)
        self.assertEqual([r["seq"] for r in earlier["turns"]], [self.first, follow])
        self.assertFalse(earlier["current"])
        self.assertEqual(earlier["usage"], {"prompt":160, "completion":18})
        self.assertEqual([f["name"] for f in earlier["files"]], ["甲.txt", "乙.pdf"])
        self.assertTrue(all(f["gap"] for f in earlier["files"]))
        self.assertEqual(len([r for r in earlier["events"] if r["kind"]=="model"]), 1)
        self.assertEqual(len([r for r in earlier["events"] if r["kind"]=="retry" and r["http"]==503]), 1)
        self.assertTrue(any(r["kind"]=="coverage" and r["attention"] for r in earlier["events"]))
        current = self.inspect()
        self.assertTrue(current["current"])
        self.assertEqual(current["turn"], follow)
        self.assertEqual(current["files"], [])
        self.assertEqual(current["usage"], {"prompt":0,"completion":0})
        other = self.e.new_session()
        with self.assertRaises(LookupError):
            self.inspect(self.event("user_message",other,text=self.secret))

    def test_read_evidence_cannot_hide_missing_middle_or_cross_turn(self):
        def read(start, text, cut, total=None):
            content = {"path":"档案/甲.txt","offset":start,"text":text,"truncated":cut}
            if cut:content["next_offset"] = start + len(text)
            if total is not None:content["total_chars"]=total
            self.event("tool_result", tool="read_file", ok=True, content=json.dumps(content))
        read(0,"aaa",True)
        read(7,"zzz",False)
        view = self.inspect()
        self.assertEqual(view["files"][0]["cursor"],3)
        self.assertTrue(view["files"][0]["gap"])
        read(3,"bbbb",True)
        self.assertIn("总长度未知", self.inspect()["files"][0]["detail"])
        read(7,"zzz",False,10)
        self.assertFalse(self.inspect()["files"][0]["gap"])
        self.event("user_message",text="下一批",files=["档案/甲.txt"])
        self.assertTrue(self.inspect()["files"][0]["gap"])

    def test_overlapping_reads_are_not_counted_twice(self):
        for offset, text in [(0, "abcd"), (0, "abcd"), (2, "cdef")]:
            receipt = {"path":"档案/甲.txt","offset":offset,"total_chars":6,
                       "text":text,"truncated":offset == 0}
            self.event("tool_result", tool="read_file", ok=True, content=json.dumps(receipt))
        row = self.inspect()["files"][0]
        self.assertFalse(row["gap"])
        self.assertEqual(row["chars"], 6)
        self.assertEqual(row["segments"], 3)

    def test_repeated_scan_page_and_missing_image_not_counted_as_full(self):
        for page, images in [(1,["image"]), (1,["image"]), (2,[]), (3,["image"])]:
            receipt = {"path":"乙.pdf","page":page,"pages":3,"view_pages":[page],"text":""}
            self.event("tool_result", tool="read_file", ok=True, content=json.dumps(receipt),images=images)
        files = self.inspect()["files"]
        self.assertEqual(len(files), 2)
        self.assertTrue(files[1]["gap"])
        self.assertEqual((files[1]["pages"], files[1]["viewed"]), (3,2))
        receipt = {"path":"乙.pdf","page":2,"pages":3,"view_pages":[2],"text":""}
        self.event("tool_result", tool="read_file", ok=True, content=json.dumps(receipt),images=["image"])
        row = self.inspect()["files"][1]
        self.assertFalse(row["gap"])
        self.assertEqual(row["viewed"], 3)

    def test_untracked_tools_legacy_calls_must_not_pair_across_tools(self):
        for tool in ("read_file","write_file"):
            self.event("tool_started",tool=tool,call_id="call-1")
        self.event("tool_result",tool="read_file",call_id="call-1",ok=True,content=self.secret)
        result = [e for e in self.inspect()["events"] if e["kind"]=="tool"]
        self.assertEqual([(e["tool"],e["state"]) for e in result], [("read_file","done"),("write_file","missing")])

    def test_reused_call_id_does_not_resolve_unknown_write_or_approval(self):
        def action(name,state):
            a = self.db.add_action(self.sid,1,"same","write_docx",{"path":name,"markdown":self.secret},"original",state=state)
            self.event("approval_requested",action_id=a["id"],tool=a["tool"],call_id="same",risk="original")
            return a["id"]
        first = action("甲.docx","unknown")
        self.event("approval_decided",action_id=first,allow=True)
        self.event("tool_started",action_id=first,tool="write_docx",call_id="same")
        self.event("tool_result",action_id=first,tool="write_docx",call_id="same",ok=False,content=self.secret)
        second = action("乙.docx","awaiting")
        self.db.set_session(self.sid,status="paused",meta={"reason":"程序重启"})
        snapshot = self.inspect()
        one = [x for x in snapshot["events"] if x["kind"]=="tool"]
        self.assertEqual([(x["state"],x["name"]) for x in one], [("unknown","甲.docx")])
        self.assertTrue(one[0]["attention"])
        self.assertEqual(snapshot["pending"],1)
        self.assertEqual(snapshot["status"],"paused")
        self.assertEqual(self.db.action(second)["state"],"awaiting")
        self.assertEqual(self.e.mock.calls,[])

    def test_only_subtasks_owned_by_this_turn_and_workspace(self):
        self.event("assistant_message",auto_groups=[["档案/甲.txt"],["乙.pdf"]],auto_parallel=2)
        a = self.db.add_action(self.sid,1,"auto","spawn_agent",{"tasks":[self.secret]*2},"read",state="running")
        self.event("tool_started",action_id=a["id"],tool="spawn_agent",call_id="auto")
        def group(workspace,number,name):
            meta={"parent_action_id":a["id"],"child_index":number,"auto_files":[name]}
            sub = self.db.add_session(workspace,self.secret,kind="sub",parent_id=self.sid,meta=meta)["id"]
            self.event("user_message",sub,text=self.secret,files=[name])
            self.event("assistant_message",sub,content=self.secret,usage={"prompt_tokens":12})
            return sub
        sub=group(self.e.ws["id"],0,"档案/甲.txt")
        other=self.db.add_workspace("隔离",os.path.dirname(self.e.root))
        group(other["id"],1,"不应出现的文件.txt")
        from agent.traceview import project
        with self.assertRaises(LookupError):
            project(self.db,sub)
        x=self.inspect()
        self.assertNotIn("不应出现",json.dumps(x,ensure_ascii=False))
        self.assertEqual(len(x["groups"]),1)
        self.assertEqual(x["groups"][0]["files"],["甲.txt"])
        self.assertEqual(x["usage"]["prompt"],12)
        self.assertEqual(x["planned_groups"],2)
        self.assertEqual(x["parallel"],2)
        self.assertTrue(all(r["gap"] for r in x["files"]))
        self.event("user_message",text="下一轮")
        self.assertFalse(self.inspect()["groups"])

    def test_empty_and_unknown_session_and_safe_filenames(self):
        from agent.traceview import project
        self.assertEqual(project(self.db,self.e.new_session())["events"],[])
        with self.assertRaises(LookupError):project(self.db,"missing")
        self.event("artifact",path=r"C:\财务\凭证.docx",version=2,note=self.secret)
        self.event("error",text=self.secret)
        result=self.inspect()
        self.assertTrue(any(r.get("name")=="凭证.docx" and r.get("version")==2 for r in result["events"]))
        self.assertNotIn("财务",json.dumps(result,ensure_ascii=False))
        self.assertTrue(result["events"][-1]["attention"])
