"""版本 38：邮件（.eml .msg）、另存的网页（.mht）、压缩包（.zip）直接读；后缀和内容对不上的文件按实际内容读。"""
import email.message
import email.policy
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from agent import bundles, doctext, oldformats
from ole_build import msg_props, ole_bytes, u16

NOTICE = ("关于第三季度经营情况的通报\n\n各部门：\n第三季度公司实现营业收入 128.6 亿元，同比增长 12.4%。\n"
          "请各部门于 10 月 20 日前提交整改计划。\n\n总经理办公室\n")


class _GbkName(zipfile.ZipInfo):
    """中文 Windows 上打的包：文件名是 GBK，头上不标 UTF-8。"""

    def _encodeFilenameFlags(self):
        return self.filename.encode("gbk"), self.flag_bits & ~0x800


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def put(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def read(self, path, **kw):
        kw.setdefault("recognize", False)
        return doctext.read(path, **kw)

    def data(self, path):
        with open(path, "rb") as f:
            return f.read()


class EmlTest(Case):
    def mail(self, **kw):
        m = email.message.EmailMessage()
        m["From"] = "张伟 <zhangwei@example.com>"
        m["To"] = "李娜 <lina@example.com>, 王强 <wangqiang@example.com>"
        m["Cc"] = "总经理办公室 <office@example.com>"
        m["Subject"] = "关于第三季度经营情况的通报"
        m["Date"] = "Mon, 12 Oct 2026 09:30:00 +0800"
        return m

    def test_headers_and_body_are_decoded(self):
        m = self.mail()
        m.set_content(NOTICE, charset="gb18030", cte="base64")
        raw = m.as_bytes(policy=email.policy.SMTP)
        self.assertNotIn("第三季度".encode("utf-8"), raw)             # 文件里看不到中文：标题和正文都编过码
        text = self.read(self.put("通报.eml", raw)).text
        self.assertIn("发件人：张伟 <zhangwei@example.com>", text)
        self.assertIn("收件人：李娜 <lina@example.com>, 王强 <wangqiang@example.com>", text)
        self.assertIn("抄送：总经理办公室 <office@example.com>", text)
        self.assertIn("时间：2026-10-12 09:30（+0800）", text)
        self.assertIn("主题：关于第三季度经营情况的通报", text)
        self.assertIn("营业收入 128.6 亿元", text)
        self.assertNotIn("=?", text)
        self.assertNotIn("base64", text)

    def test_declared_gb2312_with_gbk_only_characters(self):
        m = self.mail()
        m.set_content("placeholder")
        body = "镕基路 3 号的仓库已盘点完毕。".encode("gbk")           # "镕"不在 gb2312 里，邮件却常常这样标
        raw = m.as_bytes(policy=email.policy.SMTP).replace(b'charset="utf-8"', b'charset="gb2312"')
        head, _, _ = raw.partition(b"\r\n\r\n")
        head = head.replace(b"Content-Transfer-Encoding: 7bit", b"Content-Transfer-Encoding: 8bit")
        text = self.read(self.put("仓库.eml", head + b"\r\n\r\n" + body + b"\r\n")).text
        self.assertIn("镕基路 3 号的仓库已盘点完毕", text)

    def test_html_only_mail_gives_readable_text(self):
        m = self.mail()
        m.set_content("<html><head><style>p{color:red}</style></head><body><p>各部门：</p><p>营业收入 <b>128.6</b> 亿元。</p></body></html>",
                      subtype="html")
        text = self.read(self.put("网页正文.eml", m.as_bytes())).text
        self.assertIn("营业收入 128.6 亿元", text.replace("  ", " "))
        self.assertNotIn("<p>", text)
        self.assertNotIn("color:red", text)

    def test_attachments_are_listed_and_read(self):
        m = self.mail()
        m.set_content("详见附件。")
        m.add_attachment(NOTICE.encode("gbk"), maintype="text", subtype="plain", filename="通报全文.txt")
        m.add_attachment("地区,销售额\n华东,12800\n".encode("utf-8"), maintype="text", subtype="csv", filename="销售.csv")
        m.add_attachment(b"MZ\x90\x00" + b"\0" * 3_000_000, maintype="application", subtype="octet-stream", filename="安装程序.exe")
        doc = self.read(self.put("带附件.eml", m.as_bytes()))
        text = doc.text
        self.assertIn("附件：通报全文.txt（", text)
        self.assertIn("销售.csv（", text)
        self.assertIn("安装程序.exe（2.9 MB）", text)
        self.assertIn("【附件 通报全文.txt】\n关于第三季度经营情况的通报", text)
        self.assertIn("【附件 销售.csv】\n地区,销售额\n华东,12800", text)
        self.assertNotIn("【附件 安装程序.exe", text)
        self.assertTrue(any("只列了名字" in n and "安装程序.exe" in n for n in doc.notes), doc.notes)
        self.assertTrue(doc.complete)

    def test_forwarded_mail_inside_is_shown(self):
        inner = self.mail()
        inner.replace_header("Subject", "原始邮件：供应商报价")
        inner.set_content("报价单价 42 元，含税。")
        m = self.mail()
        m.set_content("请看下面转发的邮件。")
        m.add_attachment(inner)
        text = self.read(self.put("转发.eml", m.as_bytes())).text
        self.assertIn("请看下面转发的邮件", text)
        self.assertIn("原始邮件：供应商报价", text)
        self.assertIn("报价单价 42 元", text)

    def test_files_that_are_not_mail(self):
        with self.assertRaises(doctext.DocError) as c:                 # 二进制的东西起了 .eml 的后缀
            self.read(self.put("坏的.eml", b"\x00\x01\x02\xff\xfe" * 50))
        self.assertIn("读不出来", str(c.exception))
        doc = self.read(self.put("笔记.eml", "这只是一段笔记，不是邮件。"))
        self.assertEqual(doc.text, "这只是一段笔记，不是邮件。")
        self.assertIn("没有邮件的格式", doc.notes[0])

    def test_mail_is_not_read_as_raw_text_any_more(self):
        m = self.mail()
        m.set_content(NOTICE, charset="utf-8", cte="base64")
        text = self.read(self.put("通报.eml", m.as_bytes())).text
        self.assertNotIn("Content-Transfer-Encoding", text)
        self.assertNotIn("MIME-Version", text)


class MhtTest(Case):
    MHT = ("From: <Saved by Blink>\nSubject: report\nMIME-Version: 1.0\nContent-Type: multipart/related;\n\ttype=\"text/html\";\n"
           "\tboundary=\"----=_X\"\n\n------=_X\nContent-Type: text/html; charset=\"utf-8\"\nContent-Transfer-Encoding: quoted-printable\n"
           "Content-Location: http://intranet.example/report\n\n<html><head><title>=E7=BB=8F=E8=90=A5=E9=80=9A=E6=8A=A5</title></head>"
           "<body><table><tr><td>=E5=8D=8E=E4=B8=9C</td><td>12800</td></tr></table><script>var a=3D1;</script></body></html>\n"
           "------=_X\nContent-Type: image/png\nContent-Transfer-Encoding: base64\nContent-Location: http://intranet.example/a.png\n\n"
           "iVBORw0KGgo=\n------=_X--\n")

    def test_saved_web_page_reads_like_html(self):
        doc = self.read(self.put("报表.mht", self.MHT))
        self.assertIn("华东 | 12800", doc.text)
        self.assertIn("经营通报", doc.text)
        self.assertNotIn("=E5", doc.text)
        self.assertNotIn("var a", doc.text)
        self.assertNotIn("iVBOR", doc.text)

    def test_source_view(self):
        doc = self.read(self.put("报表.mhtml", self.MHT), raw=True)
        self.assertIn("<td>华东</td>", doc.text)

    def test_archive_without_a_page(self):
        with self.assertRaises(doctext.DocError) as c:
            self.read(self.put("空的.mht", "MIME-Version: 1.0\nContent-Type: multipart/related; boundary=\"b\"\n\n--b--\n"))
        self.assertIn("没有找到网页内容", str(c.exception))


class ZipTest(Case):
    def pack(self, name="资料包.zip", members=(), gbk=False, locked=()):
        path = os.path.join(self.dir, name)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for member, data in members:
                info = (_GbkName if gbk else zipfile.ZipInfo)(member)
                info.compress_type = zipfile.ZIP_DEFLATED
                z.writestr(info, data if isinstance(data, bytes) else data.encode("utf-8"))
        if locked:                                      # 标准库不会写加密的包：直接把"加了密码"那一位标上（本地头和目录各一处）
            with open(path, "rb") as f:
                raw = bytearray(f.read())
            for member in locked:
                name = member.encode("utf-8")
                for sign, flag_at, len_at, name_at in ((b"PK\x03\x04", 6, 26, 30), (b"PK\x01\x02", 8, 28, 46)):
                    at = raw.find(sign)
                    while at >= 0:
                        size = struct.unpack_from("<H", raw, at + len_at)[0]
                        if bytes(raw[at + name_at: at + name_at + size]) == name:
                            raw[at + flag_at] |= 0x1
                        at = raw.find(sign, at + 4)
            with open(path, "wb") as f:
                f.write(raw)
        return path

    def test_lists_and_reads_members(self):
        path = self.pack(members=[("通报.txt", NOTICE), ("数据/销售.csv", "地区,销售额\n华东,12800\n"), ("数据/", b""),
                                  ("__MACOSX/._通报.txt", b"\0\5\x16\7"), ("~$临时.docx", b"lock"), ("Thumbs.db", b"x")])
        before = sorted(os.listdir(self.dir))
        doc = self.read(path)
        self.assertIn("压缩包里有 2 个文件：\n- 通报.txt（", doc.text)
        self.assertIn("- 数据/销售.csv（", doc.text)
        self.assertIn("【压缩包里的 通报.txt】\n关于第三季度经营情况的通报", doc.text)
        self.assertIn("【压缩包里的 数据/销售.csv】\n地区,销售额\n华东,12800", doc.text)
        self.assertNotIn("MACOSX", doc.text)
        self.assertNotIn("Thumbs", doc.text)
        self.assertNotIn("临时.docx", doc.text)
        self.assertTrue(doc.complete)
        self.assertEqual(sorted(os.listdir(self.dir)), before)        # 压缩包旁边什么都没有多出来

    def test_gbk_file_names_from_chinese_windows(self):
        path = self.pack(members=[("第三季度/经营通报.txt", NOTICE)], gbk=True)
        with zipfile.ZipFile(path) as z:
            self.assertNotIn("经营通报", z.namelist()[0])                # 标准库直接读出来的名字是一串怪字符
        doc = self.read(path)
        self.assertIn("- 第三季度/经营通报.txt（", doc.text)
        self.assertIn("【压缩包里的 第三季度/经营通报.txt】", doc.text)

    def test_password_protected_members_are_named_not_read(self):
        path = self.pack(members=[("公开.txt", "可以看的内容"), ("机密.txt", "看不到的内容")], locked=("机密.txt",))
        doc = self.read(path)
        self.assertIn("- 机密.txt（", doc.text)
        self.assertIn("加了密码", doc.text)
        self.assertIn("可以看的内容", doc.text)
        self.assertNotIn("【压缩包里的 机密.txt】", doc.text)
        self.assertTrue(any("加了密码" in n and "机密.txt" in n for n in doc.notes), doc.notes)

    def test_oversized_member_is_not_unpacked(self):
        path = self.pack(members=[("小.txt", "小文件的内容"), ("大.txt", "很大的内容" * 2000)])
        old = bundles.MEMBER_BYTES
        bundles.MEMBER_BYTES = 1000
        self.addCleanup(setattr, bundles, "MEMBER_BYTES", old)
        members, total = bundles.zip_members(path)
        self.assertEqual(total, 2)
        with self.assertRaises(bundles.BundleError):
            members[1].load(1000)
        members[1].size = 10                                           # 包里写的大小是假的：实际解出来超了也要停
        with self.assertRaises(bundles.BundleError):
            members[1].load(1000)
        self.assertEqual(members[0].load(1000).decode("utf-8"), "小文件的内容")

    def test_unreadable_types_are_only_listed(self):
        path = self.pack(members=[("说明.txt", "先看这个"), ("图纸.dwg", b"AC1027" + b"\0" * 3_000_000), ("截图.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 64)])
        doc = self.read(path)
        self.assertIn("- 图纸.dwg（2.9 MB）", doc.text)
        self.assertIn("先看这个", doc.text)
        self.assertTrue(any("只列了名字" in n and "图纸.dwg" in n for n in doc.notes), doc.notes)
        self.assertTrue(any("看不到图" in n and "截图.png" in n for n in doc.notes), doc.notes)

    def test_stops_when_enough_has_been_read_and_says_there_is_more(self):
        path = self.pack(members=[("第%02d份.txt" % i, "第%02d份的内容。" % i * 400) for i in range(1, 9)])
        doc = self.read(path, need=5000)
        self.assertFalse(doc.complete)
        self.assertIn("【压缩包里的 第01份.txt】", doc.text)
        self.assertNotIn("【压缩包里的 第08份.txt】", doc.text)
        self.assertIn("- 第08份.txt（", doc.text)                      # 目录是全的
        full = self.read(path)
        self.assertTrue(full.complete)
        self.assertIn("【压缩包里的 第08份.txt】", full.text)
        self.assertTrue(full.text.startswith(doc.text[:3000]))          # 接着读的时候，前面的内容不变

    def test_nested_bundles_stop_at_a_depth(self):
        level3 = self.pack("第三层.zip", [("最里面.txt", "最里面的内容")])
        level2 = self.pack("第二层.zip", [("第三层.zip", self.data(level3)), ("第二层.txt", "第二层的内容")])
        level1 = self.pack("第一层.zip", [("第二层.zip", self.data(level2)), ("第一层.txt", "第一层的内容")])
        top = self.pack("最外层.zip", [("第一层.zip", self.data(level1))])
        doc = self.read(top)
        self.assertIn("第一层的内容", doc.text)
        self.assertIn("第二层的内容", doc.text)
        self.assertNotIn("最里面的内容", doc.text)
        self.assertTrue(any("第三层.zip" in n for n in doc.notes), doc.notes)

    def test_broken_and_empty_archives(self):
        with self.assertRaises(doctext.DocError) as c:
            self.read(self.put("坏的.zip", b"PK\x03\x04" + b"\0" * 40))
        self.assertIn("压缩包打不开", str(c.exception))
        self.assertIn("这个压缩包是空的", self.read(self.pack("空的.zip")).text)

    def test_office_files_inside_are_read_and_nothing_is_left_behind(self):
        try:
            import docx
            import openpyxl
        except ImportError:
            self.skipTest("没有 python-docx / openpyxl")
        import io
        word, sheet = io.BytesIO(), io.BytesIO()
        d = docx.Document()
        d.add_paragraph("董事会决议：同意第三季度分红方案。")
        d.save(word)
        wb = openpyxl.Workbook()
        wb.active.title = "分红"
        wb.active.append(["股东", "金额"])
        wb.active.append(["甲公司", 1280])
        wb.save(sheet)
        wb.close()
        path = self.pack(members=[("决议.docx", word.getvalue()), ("分红表.xlsx", sheet.getvalue())])
        renamed = self.put("其实是新格式.xls", sheet.getvalue())
        private = os.path.join(self.dir, "临时")
        os.mkdir(private)
        old = tempfile.tempdir
        tempfile.tempdir = private
        self.addCleanup(setattr, tempfile, "tempdir", old)
        doc = self.read(path)
        self.assertIn("【压缩包里的 决议.docx】\n董事会决议：同意第三季度分红方案。", doc.text)
        self.assertIn("【压缩包里的 分红表.xlsx · 工作表 分红】\n股东\t金额\n甲公司\t1280", doc.text)
        self.assertIn("甲公司\t1280", self.read(renamed).text)
        # 读完以后临时副本要删干净（Windows 上只要有一个文件句柄没关，目录就删不掉，公司的资料会留在临时文件夹里）
        self.assertEqual(os.listdir(private), [])

    def test_temporary_copies_are_removed(self):
        seen = []
        real = doctext.read

        def spy(path, *a, **kw):
            seen.append(path)
            return real(path, *a, **kw)
        doctext.read = spy
        self.addCleanup(setattr, doctext, "read", real)
        doctext.read(self.pack(members=[("通报.txt", NOTICE)]), recognize=False)
        inner = [p for p in seen if os.path.basename(p).startswith("m0")]
        self.assertEqual(len(inner), 1)
        self.assertFalse(os.path.exists(inner[0]))
        self.assertFalse(os.path.exists(os.path.dirname(inner[0])))
        self.assertNotIn(self.dir, inner[0])                           # 临时副本不放在用户的文件夹里


def _filetime(when):
    return struct.pack("<Q", int((when - datetime(1601, 1, 1, tzinfo=timezone.utc)) / timedelta(microseconds=1)) * 10)


class MsgTest(Case):
    SENT = datetime(2026, 10, 12, 1, 30, tzinfo=timezone.utc)

    def message(self, **over):
        big = ("附件里的长内容。" * 1200).encode("utf-8")              # 大于 4096 字节：走普通扇区；其余的都在迷你流里
        tree = {
            "__properties_version1.0": msg_props(32, (0x0039, 0x40, _filetime(self.SENT)), (0x3FDE, 3, struct.pack("<I", 936))),
            "__substg1.0_0037001F": u16("关于第三季度经营情况的通报"),
            "__substg1.0_0C1A001F": u16("张伟"),
            "__substg1.0_0C1F001F": u16("/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP/CN=RECIPIENTS/CN=ZHANGWEI"),
            "__substg1.0_5D01001F": u16("zhangwei@example.com"),
            "__substg1.0_0E04001F": u16("李娜; 王强"),
            "__substg1.0_1000001F": u16(NOTICE.replace("\n", "\r\n")),
            "__nameid_version1.0": {"__substg1.0_00020102": b"\0" * 16},
            "__recip_version1.0_#00000000": {
                "__properties_version1.0": msg_props(8, (0x0C15, 3, struct.pack("<I", 1))),
                "__substg1.0_3001001F": u16("李娜"), "__substg1.0_39FE001F": u16("lina@example.com")},
            "__recip_version1.0_#00000001": {
                "__properties_version1.0": msg_props(8, (0x0C15, 3, struct.pack("<I", 1))),
                "__substg1.0_3001001F": u16("王强"), "__substg1.0_3003001F": u16("/O=EXCHANGELABS/CN=WANGQIANG")},
            "__recip_version1.0_#00000003": {
                "__properties_version1.0": msg_props(8, (0x0C15, 3, struct.pack("<I", 3))),
                "__substg1.0_3001001F": u16("密送的人"), "__substg1.0_39FE001F": u16("hidden@example.com")},
            "__recip_version1.0_#00000002": {
                "__properties_version1.0": msg_props(8, (0x0C15, 3, struct.pack("<I", 0x10000002))),      # 带着高位标记的"抄送"
                "__substg1.0_3001001F": u16("总经理办公室"), "__substg1.0_39FE001F": u16("office@example.com")},
            "__attach_version1.0_#00000000": {
                "__properties_version1.0": msg_props(8, (0x0E20, 3, struct.pack("<I", 30))),
                "__substg1.0_3704001F": u16("TONGBA~1.TXT"), "__substg1.0_3707001F": u16("通报全文.txt"),
                "__substg1.0_3001001F": u16("通报全文.txt"), "__substg1.0_37010102": "小附件的内容".encode("utf-8")},
            "__attach_version1.0_#00000001": {
                "__properties_version1.0": msg_props(8),
                "__substg1.0_3707001F": u16("长附件.txt"), "__substg1.0_37010102": big},
            "__attach_version1.0_#00000002": {
                "__properties_version1.0": msg_props(8, (0x7FFE, 0x0B, b"\x01")),
                "__substg1.0_3707001F": u16("image001.png"), "__substg1.0_37010102": b"\x89PNG\r\n\x1a\n"},
            "__attach_version1.0_#00000003": {
                "__properties_version1.0": msg_props(8, (0x3705, 3, struct.pack("<I", 5))),
                "__substg1.0_3001001F": u16("供应商报价"),
                "__substg1.0_3701000D": {
                    "__properties_version1.0": msg_props(24),
                    "__substg1.0_0037001F": u16("原始邮件：供应商报价"), "__substg1.0_0C1A001F": u16("赵敏"),
                    "__substg1.0_1000001F": u16("报价单价 42 元，含税。")}},
        }
        tree.update(over)
        return self.put("通报.msg", ole_bytes({k: v for k, v in tree.items() if v is not None}))

    def test_builder_output_is_a_valid_compound_file(self):
        ole = oldformats.Ole(self.message())
        self.assertEqual(ole.read_path("__substg1.0_0C1A001F").decode("utf-16-le"), "张伟")
        self.assertEqual(ole.read_path("__recip_version1.0_#00000001/__substg1.0_3001001F").decode("utf-16-le"), "王强")
        self.assertEqual(len(ole.read_path("__attach_version1.0_#00000001/__substg1.0_37010102")), 28800)
        self.assertIn("__attach_version1.0_#00000003/__substg1.0_3701000D", ole.dirs)

    def test_outlook_message_is_read(self):
        doc = self.read(self.message())
        text = doc.text
        self.assertIn("发件人：张伟 <zhangwei@example.com>", text)
        self.assertNotIn("EXCHANGELABS", text)                          # 公司内部的地址串用户看不懂，不显示
        self.assertIn("收件人：李娜 <lina@example.com>；王强", text)
        self.assertIn("抄送：总经理办公室 <office@example.com>", text)
        self.assertNotIn("密送的人", text)
        self.assertIn("时间：" + self.SENT.astimezone().strftime("%Y-%m-%d %H:%M"), text)
        self.assertIn("主题：关于第三季度经营情况的通报", text)
        self.assertIn("营业收入 128.6 亿元", text)
        self.assertNotIn("\r", text)
        self.assertIn("附件：通报全文.txt（18 字节）、长附件.txt（28.1 KB）、供应商报价.txt（", text)
        self.assertNotIn("image001.png", text)                          # 正文里嵌的签名图片不算附件
        self.assertIn("【附件 通报全文.txt】\n小附件的内容", text)
        self.assertIn("【附件 长附件.txt】\n附件里的长内容。", text)
        self.assertIn("【附件 供应商报价.txt】\n发件人：赵敏\n主题：原始邮件：供应商报价\n\n报价单价 42 元，含税。", text)

    def test_same_named_streams_in_other_storages_do_not_leak(self):
        # 每个收件人、附件的存储里都有"显示名"这个流，和顶层的同名。只按名字取会张冠李戴
        doc = self.read(self.message(**{"__substg1.0_0037001F": None, "__substg1.0_0C1A001F": None, "__substg1.0_5D01001F": None}))
        head = doc.text.split("\n\n")[0]
        self.assertNotIn("主题：", head)                                 # 顶层没有主题：不拿夹带邮件的主题顶上
        self.assertNotIn("发件人：", head)                               # 顶层没有发件人：不拿夹带邮件的"赵敏"顶上
        self.assertIn("收件人：李娜 <lina@example.com>；王强", head)

    def test_html_only_body(self):
        page = "<html><body><p>营业收入 <b>128.6</b> 亿元。</p></body></html>".encode("gbk")
        doc = self.read(self.message(**{"__substg1.0_1000001F": None, "__substg1.0_10130102": page}))
        self.assertIn("营业收入 128.6 亿元", doc.text.replace("  ", " "))
        self.assertNotIn("<p>", doc.text)

    def test_old_ansi_strings_use_the_message_code_page(self):
        doc = self.read(self.message(**{"__substg1.0_0037001F": None, "__substg1.0_0037001E": "镕基路仓库盘点".encode("gbk")}))
        self.assertIn("主题：镕基路仓库盘点", doc.text)

    def test_not_a_message(self):
        with self.assertRaises(doctext.DocError) as c:
            self.read(self.put("假的.msg", ole_bytes({"WordDocument": b"x" * 5000})))
        self.assertIn("后缀", str(c.exception) + "后缀")              # 里面是 Word：按实际内容去读，读不出来再说
        with self.assertRaises(doctext.DocError) as c:
            self.read(self.put("坏的.msg", ole_bytes({"别的流": b"x"})))
        self.assertIn("不是 Outlook 另存的邮件", str(c.exception))


class MislabelledTest(Case):
    HTML_SHEET = ("<html xmlns:x='urn:schemas-microsoft-com:office:excel'><head><meta http-equiv='Content-Type' "
                  "content='text/html; charset=gb2312'></head><body><table border=1><tr><td>地区</td><td>销售额(万元)</td></tr>"
                  "<tr><td>华东</td><td>12800</td></tr><tr><td>华南</td><td>9600</td></tr></table></body></html>")
    XML_SHEET = ("<?xml version=\"1.0\"?>\n<?mso-application progid=\"Excel.Sheet\"?>\n"
                 "<Workbook xmlns=\"urn:schemas-microsoft-com:office:spreadsheet\" xmlns:ss=\"urn:schemas-microsoft-com:office:spreadsheet\">"
                 "<Worksheet ss:Name=\"销售\"><Table>"
                 "<Row><Cell><Data ss:Type=\"String\">地区</Data></Cell><Cell><Data ss:Type=\"String\">销售额</Data></Cell><Cell><Data ss:Type=\"String\">备注</Data></Cell></Row>"
                 "<Row><Cell><Data ss:Type=\"String\">华东</Data></Cell><Cell><Data ss:Type=\"Number\">12800</Data></Cell></Row>"
                 "<Row><Cell ss:Index=\"3\"><Data ss:Type=\"String\">只有备注</Data></Cell></Row>"
                 "</Table></Worksheet><Worksheet ss:Name=\"第二张\"><Table><Row><Cell><Data ss:Type=\"String\">甲</Data></Cell></Row></Table></Worksheet></Workbook>")

    def test_web_page_exported_as_xls(self):
        doc = self.read(self.put("系统导出.xls", self.HTML_SHEET.encode("gb2312")))
        self.assertIn("地区 | 销售额(万元)", doc.text)
        self.assertIn("华东 | 12800", doc.text)
        self.assertIn("后缀是 .xls，里面实际是一张网页", doc.notes[0])
        self.assertIn("excel_read、excel_query 打不开它", doc.notes[1])

    def test_xml_spreadsheet_exported_as_xls(self):
        doc = self.read(self.put("系统导出.xls", self.XML_SHEET))
        self.assertEqual(doc.segs[0], ("工作表 销售", "地区\t销售额\t备注\n华东\t12800\n\t\t只有备注"))
        self.assertEqual(doc.segs[1], ("工作表 第二张", "甲"))
        self.assertIn("XML 表格", doc.notes[0])
        self.assertEqual(doc.limited_sheets, [])

    def test_xml_spreadsheet_with_its_own_suffix(self):
        path = self.put("导出.xml", self.XML_SHEET)
        doc = self.read(path)
        self.assertEqual(doc.segs[0], ("工作表 销售", "地区\t销售额\t备注\n华东\t12800\n\t\t只有备注"))
        self.assertIn("Excel 2003 XML 表格", doc.notes[0])
        self.assertIn("<Worksheet", self.read(path, raw=True).text)                  # 加 #源码 还是给原文
        other = self.read(self.put("配置.xml", "<?xml version=\"1.0\"?><config><item name=\"a\">1</item></config>"))
        self.assertIn("<config>", other.text)                                        # 别的 XML 照旧是文本
        self.assertEqual(other.notes, [])

    def test_xml_spreadsheet_row_limit_and_unsafe_declarations(self):
        rows = "".join("<Row><Cell><Data ss:Type=\"Number\">%d</Data></Cell></Row>" % i for i in range(doctext.SHEET_MAX_ROWS + 5))
        big = self.XML_SHEET.replace("<Worksheet ss:Name=\"第二张\"><Table>", "<Worksheet ss:Name=\"第二张\"><Table>" + rows)
        doc = self.read(self.put("大表.xls", big))
        self.assertEqual(doc.limited_sheets, ["第二张"])
        self.assertIn("只读取了前 %d 行" % doctext.SHEET_MAX_ROWS, doc.segs[1][1])
        bomb = self.XML_SHEET.replace("<?mso-application", "<!DOCTYPE x [<!ENTITY a \"aaaa\">]>\n<?mso-application")
        with self.assertRaises(doctext.DocError) as c:
            self.read(self.put("带声明.xls", bomb))
        self.assertIn("没有解析", str(c.exception))

    def test_utf16_tab_separated_text_exported_as_xls(self):
        doc = self.read(self.put("导出.xls", "地区\t销售额\r\n华东\t12800\r\n".encode("utf-16")))
        self.assertIn("华东\t12800", doc.text)
        self.assertIn("里面实际是纯文字", doc.notes[0])

    def test_rtf_and_web_page_saved_as_doc(self):
        rtf = r"{\rtf1\ansi\ansicpg936 {\fonttbl{\f0 SimSun;}}\f0 \'b9\'d8\'d3\'da third quarter\par revenue 128.6\par}"
        doc = self.read(self.put("通报.doc", rtf.encode("ascii")))
        self.assertIn("关于 third quarter", doc.text)
        self.assertIn("里面实际是一份 RTF 文档", doc.notes[0])
        page = "<html><head><meta charset='gbk'></head><body><h1>关于第三季度经营情况的通报</h1><p>营业收入 128.6 亿元。</p></body></html>"
        doc = self.read(self.put("通报2.doc", page.encode("gbk")))
        self.assertIn("营业收入 128.6 亿元", doc.text)
        self.assertIn("里面实际是一张网页", doc.notes[0])

    def test_word_2003_xml_saved_as_doc(self):
        xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<?mso-application progid="Word.Document"?>\n'
               '<w:wordDocument xmlns:w="http://schemas.microsoft.com/office/word/2003/wordml"><w:docPr><w:view w:val="print"/></w:docPr>'
               '<w:body><w:p><w:r><w:t>关于第三季度经营情况的通报</w:t></w:r></w:p>'
               '<w:p><w:r><w:t xml:space="preserve">营业收入 </w:t></w:r><w:r><w:t>128.6 亿元 &amp; 净利润 9.3 亿元</w:t></w:r></w:p>'
               '<w:p><w:r><w:pict><w:binData w:name="wordml://03000001.png">iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==</w:binData></w:pict></w:r></w:p>'
               '</w:body></w:wordDocument>')
        doc = self.read(self.put("系统导出.doc", xml))
        self.assertEqual(doc.text, "关于第三季度经营情况的通报\n营业收入 128.6 亿元 & 净利润 9.3 亿元")
        self.assertIn("Word 2003 XML", doc.notes[0])

    def test_new_formats_with_old_suffixes(self):
        try:
            import docx
            import openpyxl
        except ImportError:
            self.skipTest("没有 python-docx / openpyxl")
        d = docx.Document()
        d.add_paragraph("关于第三季度经营情况的通报")
        path = os.path.join(self.dir, "新的.docx")
        d.save(path)
        os.replace(path, os.path.join(self.dir, "其实是新格式.doc"))
        doc = self.read(os.path.join(self.dir, "其实是新格式.doc"))
        self.assertIn("关于第三季度经营情况的通报", doc.text)
        self.assertIn("里面实际是新格式的 Word 文档", doc.notes[0])
        wb = openpyxl.Workbook()
        wb.active.append(["地区", "销售额"])
        wb.active.append(["华东", 12800])
        path = os.path.join(self.dir, "新的.xlsx")
        wb.save(path)
        wb.close()
        os.replace(path, os.path.join(self.dir, "其实是新格式.xls"))
        doc = self.read(os.path.join(self.dir, "其实是新格式.xls"))
        self.assertIn("华东\t12800", doc.text)
        self.assertIn("里面实际是新格式的 Excel 表格", doc.notes[0])
        self.assertEqual(sorted(os.listdir(self.dir)), ["其实是新格式.doc", "其实是新格式.xls"])     # 原文件旁边没有多出副本

    def test_text_under_a_new_format_suffix_is_still_a_broken_file(self):
        # .docx / .xlsx / .pdf 下面是一段"文字"：多半是坏文件或没下载完的东西，不把它当正文交出去
        for name in ("坏.docx", "坏.xlsx", "坏.pptx", "坏.pdf"):
            self.assertEqual(doctext.mislabelled(self.put(name, "不是文档"), os.path.splitext(name)[1]), "", name)
            with self.assertRaises(doctext.DocError):
                self.read(os.path.join(self.dir, name))

    def test_empty_files_say_they_are_empty(self):
        for name in ("空.docx", "空.xlsx", "空.pptx", "空.pdf", "空.doc", "空.xls", "空.msg"):
            with self.assertRaises(doctext.DocError) as c:
                self.read(self.put(name, b""))
            self.assertEqual(str(c.exception), doctext.EMPTY_FILE, name)
        self.assertEqual(self.read(self.put("空.txt", b"")).text, "")     # 空的文本文件照常是空文本

    def test_password_protected_office_files_say_so(self):
        locked = ole_bytes({"EncryptionInfo": b"\x04\x00\x04\x00" + b"\0" * 200, "EncryptedPackage": b"\0" * 6000})
        for name in ("加密.xlsx", "加密.docx", "加密.pptx"):
            with self.assertRaises(doctext.DocError) as c:
                self.read(self.put(name, locked))
            self.assertEqual(str(c.exception), doctext.LOCKED_FILE, name)

    def test_matching_files_are_left_alone(self):
        rtf = self.put("正常.rtf", rb"{\rtf1\ansi plain text\par}")
        doc = self.read(rtf)
        self.assertIn("plain text", doc.text)
        self.assertFalse(any("后缀" in n for n in doc.notes), doc.notes)
        self.assertEqual(doctext.mislabelled(rtf, ".rtf"), "")
        self.assertEqual(doctext.mislabelled(self.put("a.txt", "<html><table>"), ".txt"), "")     # 文本、网页后缀：照后缀来
        self.assertEqual(doctext.mislabelled(self.put("b.html", "{\\rtf1 x}"), ".html"), "")
        self.assertEqual(doctext.mislabelled(self.put("c.dat", "随便一段文字"), ".dat"), "")       # 不认识的后缀、普通内容：照旧

    def test_unknown_suffix_with_a_known_container(self):
        doc = self.read(self.put("下载.tmp", rb"{\rtf1\ansi unfinished download\par}"))
        self.assertIn("unfinished download", doc.text)
        self.assertIn("后缀是 .tmp，里面实际是一份 RTF 文档", doc.notes[0])

    def test_office_files_under_text_suffixes_or_none(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("没有 openpyxl")
        import io
        sheet = io.BytesIO()
        wb = openpyxl.Workbook()
        wb.active.append(["地区", "销售额"])
        wb.active.append(["华东", 12800])
        wb.save(sheet)
        wb.close()
        for name in ("导出.csv", "下载的文件", "报表.txt"):             # 改名成 .csv 的 Excel、下载下来没有后缀的文件
            doc = self.read(self.put(name, sheet.getvalue()))
            self.assertIn("华东\t12800", doc.text, name)
            self.assertIn("里面实际是新格式的 Excel 表格", doc.notes[0], name)
        self.assertEqual(doctext.mislabelled(self.put("源码.txt", "{\\rtf1 这是在讲 RTF 的写法}"), ".txt"), "")
        self.assertEqual(doctext.mislabelled(self.put("图.png", b"%PDF-1.7 not really"), ".png"), "")        # 图片、邮件后缀不管

    def test_common_unreadable_formats_say_what_to_do(self):
        import io
        book = io.BytesIO()
        with zipfile.ZipFile(book, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("xl/workbook.bin", b"\x83\x01\x00")
        for name, data, expect in (("数据.xlsb", book.getvalue(), "另存为 .xlsx"), ("资料.rar", b"Rar!\x1a\x07\x01\x00" + b"\0" * 64, "重新打成 .zip"),
                                   ("照片.heic", b"\0\0\0\x18ftypheic" + b"\0" * 64, "转成 .jpg"), ("图纸.dwg", b"AC1027" + b"\0" * 64, "导出成 PDF"),
                                   ("录音.m4a", b"\0\0\0\x20ftypM4A " + b"\0" * 64, "文字稿")):
            with self.assertRaises(doctext.DocError) as c:
                self.read(self.put(name, data))
            self.assertIn(expect, str(c.exception), name)
            self.assertNotIn("暂不支持", str(c.exception), name)
        with self.assertRaises(doctext.DocError) as c:
            self.read(self.put("东西.xyz", b"\0\1\2\3" * 64))
        self.assertIn("暂不支持读取 .xyz 类型的文件", str(c.exception))
        self.assertIn("邮件（.eml .msg）、压缩包（.zip）", str(c.exception))

    def test_wps_spreadsheet_and_slides_suffixes_are_known(self):
        self.assertIn(".et", doctext.READABLE)
        self.assertIn(".dps", doctext.READABLE)
        self.assertEqual(doctext.OLD_EXT[".dps"], ".pptx")
        with self.assertRaises(doctext.DocError) as c:                 # 外壳对、里面没有表：给的是读表的错，不是"暂不支持"
            self.read(self.put("预算.et", ole_bytes({"别的流": b"x" * 5000})))
        self.assertNotIn("暂不支持", str(c.exception))


class Encodings(Case):
    TRAD = "關於第三季度經營情況的通報\n各部門：營業收入增長百分之十二，請於十月二十日前提交整改計劃。\n總經理辦公室\n"

    def test_traditional_chinese_big5_text(self):
        doc = self.read(self.put("通報.txt", self.TRAD.encode("big5")))
        self.assertEqual(doc.text, self.TRAD)                         # 以前按 GB18030 解，出来是一串不认识的字

    def test_simplified_text_is_not_mistaken_for_big5(self):
        for text in (NOTICE * 3, "镕基路 3 号仓库盘点表\n" + "张伟,李娜,王强,赵敏,刘洋,陈静,杨帆,黄磊,周杰,吴倩\n" * 5,
                     "地区,销售额(万元),同比\n华东,12800,12.4%\n华南,9600,-3.1%\n华北,7400,5.0%\n" * 4):
            for enc in ("gbk", "gb18030", "utf-8", "utf-16"):
                self.assertEqual(self.read(self.put("简体.txt", text.encode(enc))).text, text, enc)
        self.assertFalse(doctext._looks_big5(NOTICE.encode("gbk") * 5))
        self.assertTrue(doctext._looks_big5(self.TRAD.encode("big5")))
        self.assertFalse(doctext._looks_big5("短".encode("big5")))      # 太短的不猜


class ThroughTheReadTool(unittest.TestCase):
    """模型实际拿到的样子：经过 read_file 这个工具。"""

    def results(self, files):
        from helpers import Env
        script = [{"content": "", "tool_calls": [("read_file", {"path": name})]} for name in files] + [{"content": "读完了"}]
        env = Env(script, mode="full")
        self.addCleanup(env.close)
        for name, data in files.items():
            with open(os.path.join(env.root, name), "wb") as f:
                f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        before = sorted(os.listdir(env.root))
        sid = env.start("读一下这些文件")
        self.assertTrue(env.wait_status(sid, "done", timeout=60))
        self.assertEqual([n for n in sorted(os.listdir(env.root)) if not n.startswith(".")], before)     # 工作区里没有多出解压的东西
        out = env.results(sid)
        self.assertEqual(len(out), len(files))
        return dict(zip(files, out))

    def test_mail_zip_and_exported_sheet(self):
        m = email.message.EmailMessage()
        m["From"] = "张伟 <zhangwei@example.com>"
        m["Subject"] = "关于第三季度经营情况的通报"
        m.set_content(NOTICE, charset="gb18030", cte="base64")
        m.add_attachment("地区,销售额\n华东,12800\n".encode("utf-8"), maintype="text", subtype="csv", filename="销售.csv")
        import io
        pack = io.BytesIO()
        with zipfile.ZipFile(pack, "w") as z:
            z.writestr("通报.txt", NOTICE)
        got = self.results({"通报.eml": m.as_bytes(), "资料包.zip": pack.getvalue(),
                            "系统导出.xls": MislabelledTest.HTML_SHEET.encode("gb2312"), "资料.rar": b"Rar!\x1a\x07\x01\x00" + b"\0" * 64})
        mail = got["通报.eml"]
        self.assertTrue(mail["ok"], mail)
        self.assertIn("主题：关于第三季度经营情况的通报", mail["content"])
        self.assertIn("营业收入 128.6 亿元", mail["content"])
        self.assertIn("【附件 销售.csv】", mail["content"])
        self.assertNotIn("=?", mail["content"])
        pack = got["资料包.zip"]
        self.assertTrue(pack["ok"], pack)
        self.assertIn("压缩包里有 1 个文件", pack["content"])
        self.assertIn("【压缩包里的 通报.txt】", pack["content"])
        sheet = got["系统导出.xls"]
        self.assertTrue(sheet["ok"], sheet)
        self.assertIn("华东 | 12800", sheet["content"])
        self.assertIn("里面实际是一张网页", sheet["content"])
        self.assertIn("excel_read、excel_query 打不开它", sheet["content"])
        rar = got["资料.rar"]
        self.assertFalse(rar["ok"])
        self.assertIn("重新打成 .zip", rar["content"])


class KnowledgeBase(Case):
    def test_mail_and_mislabelled_files_can_be_indexed(self):
        from agent import docparse
        self.assertTrue({".eml", ".msg", ".mht", ".mhtml"} <= docparse.SUPPORTED)
        m = email.message.EmailMessage()
        m["From"] = "张伟 <zhangwei@example.com>"
        m["Subject"] = "关于第三季度经营情况的通报"
        m.set_content(NOTICE, charset="gb18030", cte="base64")
        parsed = docparse.parse_file(self.put("通报.eml", m.as_bytes()))
        text = "\n".join(sec["text"] for sec in parsed["sections"])
        self.assertIn("营业收入 128.6 亿元", text)
        self.assertIn("关于第三季度经营情况的通报", text)
        parsed = docparse.parse_file(self.put("系统导出.xls", MislabelledTest.HTML_SHEET.encode("gb2312")))
        self.assertIn("华东 | 12800", "\n".join(sec["text"] for sec in parsed["sections"]))
        with self.assertRaises(docparse.ParseError) as c:
            docparse.parse_file(self.put("空的.docx", b""))
        self.assertEqual(str(c.exception), doctext.EMPTY_FILE)
        with self.assertRaises(docparse.ParseError) as c:
            docparse.parse_file(self.put("加密.xlsx", ole_bytes({"EncryptionInfo": b"\0" * 200, "EncryptedPackage": b"\0" * 6000})))
        self.assertEqual(str(c.exception), doctext.LOCKED_FILE)


if __name__ == "__main__":
    unittest.main()
