"""版本 38：发给界面的事件里，不带工具结果给模型看的原图（agent/server.py 的 _for_ui）。

读扫描件时每个工具结果带着几页原图的 base64，界面从来不显示它们。以前照发：读完 40 页的对话，界面一打开要拉 17 MB，
几百页的会把页面卡住。现在界面只知道"有几张"；账本里原样留着，模型照样看得到；用户自己发的图（要显示缩略图）照发。"""
import json, os, threading, unittest, urllib.request

from helpers import ApiCase
from agent import server

try:
    from PIL import Image
    HAS_PIL = True
except Exception:
    HAS_PIL = False

EP = {"name": "模型服务", "base_url": "http://127.0.0.1:8000/v1", "model": "m", "api_key": "", "internal": True,
      "caps": {"vision": True, "tools": True}, "context_window": 262144}


class ForUi(unittest.TestCase):
    def test_only_tool_result_images_are_dropped(self):
        shot = "data:image/png;base64," + "A" * 4000
        ev = {"seq": 7, "session_id": "s_1", "type": "tool_result", "ts": 1.0,
              "payload": {"call_id": "c1", "tool": "read_file", "ok": True, "content": "{}", "image": shot, "images": [shot, shot, shot]}}
        out = server._for_ui(ev)
        self.assertEqual(out["payload"], {"call_id": "c1", "tool": "read_file", "ok": True, "content": "{}", "image_count": 3})
        self.assertEqual(len(ev["payload"]["images"]), 3)                       # 原来那条不动（账本、别的订阅者还要用）
        self.assertEqual({k: v for k, v in out.items() if k != "payload"}, {k: v for k, v in ev.items() if k != "payload"})
        single = server._for_ui({"type": "tool_result", "payload": {"tool": "browser_look", "image": shot}})
        self.assertEqual(single["payload"], {"tool": "browser_look", "image_count": 1})
        plain = {"type": "tool_result", "payload": {"tool": "list_dir", "content": "[]"}}
        self.assertIs(server._for_ui(plain), plain)                             # 没有图的原样返回，不复制
        said = {"type": "user_message", "payload": {"text": "看图", "images": [shot]}}
        self.assertIs(server._for_ui(said), said)                               # 用户发的图界面要显示，照发
        for odd in (None, {"type": "tool_result"}, {"type": "tool_result", "payload": None}, {"type": "status", "payload": {"image": shot}}):
            self.assertIs(server._for_ui(odd), odd)


@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class Wire(ApiCase):
    script = [{"content": "", "tool_calls": [("read_file", {"path": "凭证.png"})]}, {"content": "看过了。"}]
    env_kw = {"endpoints": [dict(EP)], "mode": "full"}

    def test_session_and_live_stream_leave_the_page_images_out(self):
        e = self.e
        Image.new("RGB", (900, 1200), (250, 250, 250)).save(os.path.join(e.root, "凭证.png"))
        # 先连上实时事件流，再让任务跑：流里收到的工具结果也不能带图
        got, done = [], threading.Event()

        def listen():
            req = urllib.request.Request("http://127.0.0.1:%d/api/events?since=0" % self.srv.port, headers={"X-Token": self.srv.token})
            with urllib.request.urlopen(req, timeout=30) as stream:
                for raw in stream:
                    line = raw.decode("utf-8").strip()
                    if line.startswith("data: "):
                        ev = json.loads(line[6:])
                        got.append(ev)
                        if ev.get("type") == "assistant_message" and not ev["payload"].get("tool_calls"):
                            break
            done.set()

        threading.Thread(target=listen, daemon=True).start()
        sid = e.start("看一下这张凭证")
        self.assertTrue(e.wait_status(sid, "done", timeout=30), e.status(sid))
        stored, = e.results(sid)
        self.assertTrue(stored["ok"], stored["content"][:200])
        self.assertTrue(stored.get("images") or stored.get("image"))            # 账本里图还在
        self.assertIn("image_url", json.dumps(e.mock.calls[-1]))                # 模型看到了图
        status, data = self.req("GET", "/api/sessions/" + sid)
        self.assertEqual(status, 200)
        result, = [ev for ev in data["events"] if ev["type"] == "tool_result"]
        self.assertNotIn("images", result["payload"])
        self.assertNotIn("image", result["payload"])
        self.assertGreaterEqual(result["payload"]["image_count"], 1)
        self.assertEqual(result["payload"]["content"], stored["content"])       # 文字一个字不少
        self.assertLess(len(json.dumps(data)), 60000)
        self.assertNotIn("data:image/", json.dumps(data))
        self.assertTrue(done.wait(20))
        live, = [ev for ev in got if ev.get("type") == "tool_result"]
        self.assertNotIn("images", live["payload"])
        self.assertNotIn("data:image/", json.dumps(got))


if __name__ == "__main__":
    unittest.main()
