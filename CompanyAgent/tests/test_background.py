"""背景照片（版本 24，docs/实施说明.md 第 38 节）：上传、取、调遮罩、去掉。"""
from __future__ import annotations
import base64, os, unittest

from helpers import ApiCase

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def b64(b):
    return base64.b64encode(b).decode("ascii")


class Background(ApiCase):
    def bgdir(self):
        return os.path.join(self.e.cfg.home, "ui")

    def test_upload_get_replace_delete(self):
        st, r = self.req("GET", "/api/settings")
        self.assertEqual(r["config"]["ui"]["background"], {"image": "", "veil": 0.82})
        st, r = self.req("GET", "/api/ui/background")
        self.assertEqual(st, 404)
        st, r = self.req("POST", "/api/ui/background", {"data": "data:image/jpeg;base64," + b64(JPEG)})
        self.assertEqual(st, 200, r)
        name = r["image"]
        self.assertRegex(name, r"^bg-\d{8}-\d{6}\.jpg$")
        self.assertEqual(os.listdir(self.bgdir()), [name])
        self.assertEqual(self.e.cfg.get("ui", "background")["image"], name)
        self.assertEqual(self.e.cfg.get("ui", "theme"), "auto")            # 别的界面设置没被冲掉
        # 换一张：旧的删掉，只留新的
        import time
        time.sleep(1.1)
        st, r = self.req("POST", "/api/ui/background", {"data": b64(PNG)})
        self.assertEqual(st, 200, r)
        self.assertTrue(r["image"].endswith(".png"))
        self.assertEqual(os.listdir(self.bgdir()), [r["image"]])
        # 去掉
        st, r = self.req("DELETE", "/api/ui/background")
        self.assertEqual((st, r["image"]), (200, ""))
        self.assertEqual(os.listdir(self.bgdir()), [])
        self.assertEqual(self.req("GET", "/api/ui/background")[0], 404)

    def test_served_with_token_in_address(self):
        # 样式表里的背景图没法带请求头：地址里带令牌也认；不带的不给
        st, r = self.req("POST", "/api/ui/background", {"data": b64(JPEG)})
        st, data, hd = self.req("GET", "/api/ui/background?t=" + self.srv.token, token=False, raw=True)
        self.assertEqual((st, hd.get("Content-Type"), data), (200, "image/jpeg", JPEG))
        st, data, hd = self.req("GET", "/api/ui/background", token=False, raw=True)
        self.assertIn(st, (401, 403))

    def test_rejects_what_is_not_a_picture(self):
        for bad, code in (({"data": b64(b"<svg onload=alert(1)>")}, 400), ({"data": b64(b"GIF89a" + b"\x00" * 20)}, 400),
                          ({"data": "不是 base64 ###"}, 400), ({"data": ""}, 400), ({}, 400)):
            st, r = self.req("POST", "/api/ui/background", bad)
            self.assertEqual(st, code, bad)
        self.assertFalse(os.path.isdir(self.bgdir()) and os.listdir(self.bgdir()))

    def test_veil_only_through_settings(self):
        st, r = self.req("POST", "/api/settings", {"ui": {"background": {"veil": 0.7}}})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.e.cfg.get("ui", "background")["veil"], 0.7)
        for bad in ({"veil": 0.2}, {"veil": 1}, {"veil": "0.8"}, {"veil": True}, {"image": "bg-20260101-000000.jpg"},
                    {"image": "../../settings.json", "veil": 0.8}):
            st, r = self.req("POST", "/api/settings", {"ui": {"background": bad}})
            self.assertEqual(st, 400, bad)
        # 设置文件里被人写了个别处的文件名：不认
        self.e.cfg.update({"ui": {"background": {"image": "../settings.json"}}})
        self.assertEqual(self.req("GET", "/api/ui/background")[0], 404)


if __name__ == "__main__":
    unittest.main()
