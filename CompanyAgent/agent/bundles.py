"""邮件、另存的网页、压缩包直接读（版本 38）。只用标准库：不启动 Outlook，不往工作区里解压任何东西。

    mail_eml(path)      .eml（各种邮件客户端另存的邮件）→ Mail
    mail_msg(path)      .msg（Outlook 另存、拖出来的邮件）→ Mail
    web_archive(path)   .mht / .mhtml（浏览器"另存为单个文件"的网页，也是不少业务系统导出报表的格式）→ (网页的字节, 编码)
    zip_members(path)   .zip → [Member]

Mail：sender / to / cc / date / subject / body（纯文字正文）/ html（只有网页正文时）/ attachments = [Member]
Member：name、size、locked（加了密码）、load(limit) 取出内容。

为什么要有：领导手里最常见的"文件"除了 Office 和 PDF 就是邮件和打包的资料。以前 .msg、.zip 直接说"暂不支持"，
.eml、.mht 被当成普通文本读——标题是 =?utf-8?b?5YWz…?=、正文是一大段 base64，模型看到的全是乱码。
读不了的（文件坏了、加了密码、太大）抛 BundleError，话是给用户看的。"""
from __future__ import annotations
import email
import email.policy
import email.utils
import os
import re
import struct
import zipfile
from datetime import datetime, timedelta, timezone

MAIL_EXT = {".eml", ".msg"}
WEB_ARCHIVE_EXT = {".mht", ".mhtml"}
ZIP_EXT = {".zip"}
EXT = MAIL_EXT | WEB_ARCHIVE_EXT | ZIP_EXT

MAIL_BYTES = 150 * 1024 * 1024       # 一封 .eml 超过这么大不读
MEMBER_BYTES = 50 * 1024 * 1024      # 压缩包里、邮件里的一个文件超过这么大只列名字
LISTED = 1000                        # 压缩包的目录最多列这么多项
SKIP_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}


class BundleError(Exception):
    pass


class Member:
    """压缩包里的一个文件，或邮件的一个附件。load() 要用的时候才取内容。"""

    def __init__(self, name, size, loader, locked=False):
        self.name, self.size, self._loader, self.locked = name, size, loader, locked

    def load(self, limit=MEMBER_BYTES):
        if self.locked:
            raise BundleError("加了密码")
        if self.size is not None and self.size > limit:
            raise BundleError("太大（%s）" % human(self.size))
        data = self._loader(limit)
        if len(data) > limit:
            raise BundleError("太大（超过 %s）" % human(limit))
        return data


class Mail:
    def __init__(self):
        self.sender = self.to = self.cc = self.date = self.subject = self.body = self.html = ""
        self.attachments = []

    def head(self):
        """邮件头几行（给模型和用户看的样子）。没有的项不写。"""
        rows = [("发件人", self.sender), ("收件人", self.to), ("抄送", self.cc), ("时间", self.date), ("主题", self.subject)]
        if self.attachments:
            rows.append(("附件", "、".join("%s（%s）" % (a.name, human(a.size)) if a.size is not None else a.name
                                         for a in self.attachments)))
        return "\n".join("%s：%s" % (k, v) for k, v in rows if v)


def human(n):
    if n is None:
        return "大小未知"
    for unit, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= size:
            return "%.1f %s" % (n / size, unit)
    return "%d 字节" % n


def text_of(raw, charset=""):
    """一段字节按声明的编码解成文字。gb2312、gbk 一律按 gb18030（声明 gb2312 的邮件里常有 gb2312 没有的字）。"""
    tried = []
    for cs in ((charset or "").strip().lower(), "utf-8", "gb18030"):
        if cs in ("gb2312", "gbk", "x-gbk", "cp936", "936"):
            cs = "gb18030"
        if not cs or cs in tried:
            continue
        tried.append(cs)
        try:
            return raw.decode(cs)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


# ---------------- .eml / .mht ----------------

def _parse(path):
    try:
        if os.path.getsize(path) > MAIL_BYTES:
            raise BundleError("这个文件有 %s，太大了，读不了。" % human(os.path.getsize(path)))
        with open(path, "rb") as f:
            return email.message_from_binary_file(f, policy=email.policy.default)
    except BundleError:
        raise
    except Exception:
        raise BundleError("这个文件读不出来（可能坏了，或者不是邮件格式）。")


def _header(msg, name):
    try:
        value = msg.get(name)
        return re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""
    except Exception:                                   # 头里写了不认识的编码
        try:
            return re.sub(r"\s+", " ", str(msg.get(name, "", ))).strip()
        except Exception:
            return ""


def _payload(part):
    try:
        data = part.get_payload(decode=True)
    except Exception:
        data = None
    return data if isinstance(data, bytes) else b""


def _part_text(part):
    return text_of(_payload(part), part.get_content_charset() or "")


def _mail_date(raw):
    """Date 头 → "2026-10-12 09:30（+0800）"。解不开就原样给。"""
    if not raw:
        return ""
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except Exception:
        return raw
    if when is None:
        return raw
    zone = when.strftime("%z")
    return when.strftime("%Y-%m-%d %H:%M") + ("（%s）" % zone if zone else "")


def _from_message(msg, depth=0):
    mail = Mail()
    mail.sender, mail.to, mail.cc = _header(msg, "From"), _header(msg, "To"), _header(msg, "Cc")
    mail.subject, mail.date = _header(msg, "Subject"), _mail_date(_header(msg, "Date"))
    plain = html = None
    try:
        plain = msg.get_body(preferencelist=("plain",))
        html = msg.get_body(preferencelist=("html",))
    except Exception:
        pass
    if plain is not None:
        mail.body = _part_text(plain).replace("\r\n", "\n").strip()
    if html is not None and not mail.body:
        mail.html = _part_text(html)
    if plain is None and html is None and not msg.is_multipart() and msg.get_content_maintype() == "text":
        mail.body = _part_text(msg).replace("\r\n", "\n").strip()
    try:
        parts = list(msg.iter_attachments())
    except Exception:
        parts = []
    for n, part in enumerate(parts, 1):
        if part.get_content_type() == "message/rfc822":         # 转发时整封夹带的另一封邮件
            inner = part.get_payload()
            inner = inner[0] if isinstance(inner, list) and inner else None
            if inner is None:
                continue
            title = _header(inner, "Subject") or "转发的邮件 %d" % n
            data = _render(_from_message(inner, depth + 1)).encode("utf-8")
            mail.attachments.append(Member(_safe_name(title) + ".txt", len(data), lambda limit, d=data: d))
            continue
        try:
            name = part.get_filename()
        except Exception:
            name = None
        data = _payload(part)
        mail.attachments.append(Member(_safe_name(name or "附件 %d" % n), len(data), lambda limit, d=data: d))
    return mail


def _safe_name(name):
    name = re.sub(r"[\x00-\x1f]+", " ", str(name)).strip().replace("\\", "/").rsplit("/", 1)[-1]
    return name[:150] or "未命名"


def _render(mail):
    """夹带的邮件转成一段文字（当作一个 .txt 附件给出去）。"""
    return (mail.head() + "\n\n" + (mail.body or "（这封夹带的邮件只有网页格式的正文，这里没有展开）")).strip()


def mail_eml(path):
    return _from_message(_parse(path))


def web_archive(path):
    """.mht / .mhtml → (网页那一段的字节, 声明的编码)。没有网页部分、只有文字的，返回 (文字的字节, 编码)。"""
    msg = _parse(path)
    first_text = None
    for part in msg.walk():
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        if kind == "text/html":
            data = _payload(part)
            if data.strip():
                return data, part.get_content_charset() or ""
        if kind == "text/plain" and first_text is None:
            first_text = (_payload(part), part.get_content_charset() or "")
    if first_text and first_text[0].strip():
        return first_text
    raise BundleError("这个网页存档里没有找到网页内容（文件可能不完整）。")


# ---------------- .msg（Outlook） ----------------
# 格式见微软公开的 [MS-OXMSG]：一个 OLE 复合文件，每个属性一个流，名字是 __substg1.0_<属性号><类型>；
# 定长的属性（时间、整数）都在 __properties_version1.0 里，16 字节一条。收件人、附件各占一个存储。

_PROPS = "__properties_version1.0"
_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


def _fixed_props(raw, header):
    """__properties_version1.0 → {(属性号, 类型): 8 字节的值}。header 是这一层的头长（顶层 32，夹带的邮件 24，收件人和附件 8）。"""
    out = {}
    for off in range(header, len(raw or b"") - 15, 16):
        typ, pid = struct.unpack_from("<HH", raw, off)
        out[(pid, typ)] = raw[off + 8: off + 16]
    return out


class _MsgAt:
    """.msg 里某一层（顶层、一个收件人、一个附件、夹带的一封邮件）的属性。prefix 是这一层在目录树里的路径（带末尾的 /）。"""

    def __init__(self, ole, prefix, header):
        self.ole, self.prefix = ole, prefix
        self.fixed = _fixed_props(ole.read_path(prefix + _PROPS), header)
        self.codepage = ""
        for pid in (0x3FDE, 0x3FFD):                    # 网上传输用的编码、邮件本身的代码页
            if (pid, 3) in self.fixed:
                self.codepage = "cp%d" % struct.unpack("<I", self.fixed[(pid, 3)][:4])[0]
                break

    def text(self, pid):
        raw = self.ole.read_path("%s__substg1.0_%04X001F" % (self.prefix, pid))
        if raw is not None:
            return raw.decode("utf-16-le", "replace").rstrip("\0")
        raw = self.ole.read_path("%s__substg1.0_%04X001E" % (self.prefix, pid))
        if raw is not None:
            return text_of(raw, "utf-8" if self.codepage == "cp65001" else self.codepage).rstrip("\0")
        return ""

    def binary(self, pid):
        return self.ole.read_path("%s__substg1.0_%04X0102" % (self.prefix, pid))

    def number(self, pid, default=None):
        raw = self.fixed.get((pid, 3))
        return struct.unpack("<I", raw[:4])[0] if raw else default

    def flag(self, pid):
        raw = self.fixed.get((pid, 0x0B))
        return bool(raw and raw[0])

    def time(self, pid):
        raw = self.fixed.get((pid, 0x40))
        if not raw:
            return ""
        ticks = struct.unpack("<Q", raw)[0]
        if not ticks:
            return ""
        try:
            when = (_EPOCH + timedelta(microseconds=ticks // 10)).astimezone()        # 换成这台电脑的时间
        except (OverflowError, OSError, ValueError):
            return ""
        return when.strftime("%Y-%m-%d %H:%M")

    def children(self, kind):
        """这一层下面的收件人（"recip"）或附件（"attach"）存储，按编号排。"""
        head = "%s__%s_version1.0_#" % (self.prefix, kind)
        return sorted(d + "/" for d in self.ole.dirs if d.startswith(head) and "/" not in d[len(head):])


def _address(name, addr):
    addr = addr if "@" in (addr or "") else ""           # 公司内部的地址是 /O=EXCHANGELABS/… 这种，用户看不懂，不显示
    if name and addr and addr.lower() != name.lower():
        return "%s <%s>" % (name, addr)
    return name or addr


def _msg_mail(ole, prefix, header, depth=0):
    at = _MsgAt(ole, prefix, header)
    mail = Mail()
    mail.subject = at.text(0x0037)
    mail.sender = _address(at.text(0x0C1A) or at.text(0x0042), at.text(0x5D01) or at.text(0x0C1F) or at.text(0x0065))
    mail.date = at.time(0x0039) or at.time(0x0E06)       # 发出的时间；没有就用收到的时间
    to, cc = [], []
    for sub in at.children("recip"):
        who = _MsgAt(ole, sub, 8)
        shown = _address(who.text(0x3001), who.text(0x39FE) or who.text(0x3003))
        if shown:
            role = (who.number(0x0C15, 1) or 1) & 0x0F       # 高位上可能带着"已提交"之类的标记；1 收件人，2 抄送，3 密送（不显示）
            (cc if role == 2 else to if role == 1 else []).append(shown)
    mail.to, mail.cc = "；".join(to) or at.text(0x0E04), "；".join(cc) or at.text(0x0E03)
    mail.body = at.text(0x1000).replace("\r\n", "\n").strip()
    if not mail.body:
        raw = at.binary(0x1013)
        mail.html = text_of(raw, "utf-8" if at.codepage == "cp65001" else at.codepage) if raw else at.text(0x1013)
    for n, sub in enumerate(at.children("attach"), 1):
        part = _MsgAt(ole, sub, 8)
        if part.flag(0x7FFE):                             # 隐藏的附件：正文里嵌的签名图片之类
            continue
        name = part.text(0x3707) or part.text(0x3704) or part.text(0x3001)
        inner = sub + "__substg1.0_3701000D"
        if inner in ole.dirs:                             # 夹带的另一封邮件
            if depth >= 3:
                continue
            data = _render(_msg_mail(ole, inner + "/", 24, depth + 1)).encode("utf-8")
            mail.attachments.append(Member(_safe_name(name or "转发的邮件 %d" % n) + ".txt", len(data), lambda limit, d=data: d))
            continue
        path = sub + "__substg1.0_37010102"
        if path not in ole.paths:
            continue
        mail.attachments.append(Member(_safe_name(name or "附件 %d" % n), ole.paths[path][1],
                                       lambda limit, p=path: ole.read_path(p) or b""))
    return mail


def mail_msg(path):
    from .oldformats import Ole, OldFormatError
    try:
        ole = Ole(path)
    except (OldFormatError, OSError, ValueError, IndexError, struct.error):
        raise BundleError("这不是 Outlook 另存的邮件（.msg），或者文件坏了。")
    if _PROPS not in ole.paths:
        raise BundleError("这不是 Outlook 另存的邮件（.msg），或者文件坏了。")
    try:
        return _msg_mail(ole, "", 32)
    except (ValueError, IndexError, struct.error, UnicodeError):
        raise BundleError("这封 Outlook 邮件读不出来（文件可能不完整）。")


# ---------------- .zip ----------------

def _zip_name(info):
    """压缩包里的文件名。没有标"UTF-8"的，标准库按 cp437 解——中文 Windows 打的包名字其实是 GBK，会变成一串怪字符。"""
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            raw = None
        if raw is not None and any(b >= 0x80 for b in raw):
            for enc in ("utf-8", "gb18030"):
                try:
                    name = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
    return name.replace("\\", "/")


def zip_members(path):
    """压缩包里的文件（不含文件夹和系统自己放的小文件），按包里的顺序，最多 LISTED 个。返回 (成员, 包里一共多少个文件)。"""
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        raise BundleError("这个压缩包打不开（文件可能坏了，或者不是 zip 格式）。")
    with archive:
        infos = archive.infolist()
    members, total = [], 0
    for info in infos:
        name = _zip_name(info)
        leaf = name.rsplit("/", 1)[-1]
        if (name.endswith("/") or not leaf or name.startswith("__MACOSX/") or leaf.lower() in SKIP_NAMES
                or leaf.startswith("~$") or leaf.startswith("._")):
            continue
        total += 1
        if len(members) >= LISTED:
            continue

        def loader(limit, info=info):
            try:
                with zipfile.ZipFile(path) as z, z.open(info) as f:
                    return f.read(limit + 1)             # 不信包里写的大小：最多只解这么多
            except RuntimeError:                          # 加了密码而头上没标
                raise BundleError("加了密码")
            except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError, EOFError):
                raise BundleError("解不出来（压缩包这一段坏了，或者用了不支持的压缩方式）")
            except Exception as e:                        # zlib.error、lzma 的错
                raise BundleError("解不出来（%s）" % type(e).__name__)
        members.append(Member(name, info.file_size, loader, locked=bool(info.flag_bits & 0x1)))
    return members, total
