"""用这台电脑上的程序打开成品，或者在文件夹里把它指出来（版本 40）。

做出来的 Word、Excel、PPT 就在这台电脑的工作区里。以前界面上只有"预览"（在程序里看个大概）和"下载"
（再复制一份到下载文件夹）——想用 Word 打开改两笔，得自己去文件夹里找。现在成品卡片上多一个"打开"：
交给系统，系统用默认的程序打开它，和在文件夹里双击一样。

规矩：
- 只有界面调得到（本机地址 + 口令，POST /api/open）。模型没有这个工具，网页、文件里的话也够不着它。
- 只打开工作区里现成的文件（路径照 policy.resolve 那一套查，出不了工作区；存密码的地方不碰）。
- 只有文档、表格、演示、PDF、图片、文本这些"看的东西"才直接打开（OPENABLE）。
  程序、脚本、快捷方式、带宏的 Office 文件一律不替人双击——改成在文件夹里把它指出来，开不开由人自己定。
- 打开是人点的，不是 Agent 做的：不走批准，也不记成 Agent 的动作。

只用标准库。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

# 双击了只是"看"的文件。不在这里的（.exe .bat .cmd .ps1 .vbs .js .lnk .url .msi .jar .py .sh .command、
# 带宏的 .docm .xlsm .pptm……）不直接打开。
OPENABLE = frozenset("""
.docx .doc .rtf .wps .xlsx .xls .csv .et .pptx .ppt .pps .ppsx .dps .pdf
.txt .md .log .json .xml .yaml .yml .ini .tsv
.png .jpg .jpeg .gif .bmp .webp .tif .tiff .heic
.eml .msg .zip
""".split())

NO_WAY = "这台电脑上没有可以用来打开文件的系统程序。"


class OpenError(Exception):
    """打不开：给人看的一句话。"""


def can_open(path):
    return os.path.splitext(str(path))[1].lower() in OPENABLE


def _spawn(argv):
    """起一个系统命令，不等它。单独拿出来是为了测试时换掉。"""
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True)


def _startfile(path):
    os.startfile(path)                                   # noqa: 只有 Windows 有


def open_file(path):
    """用默认程序打开一个文件。调用方已经确认它在工作区里、是 OPENABLE 里的类型。"""
    try:
        if sys.platform == "win32":
            _startfile(path)
        elif sys.platform == "darwin":
            _spawn(["/usr/bin/open", path])
        else:
            tool = shutil.which("xdg-open")
            if not tool:
                raise OpenError(NO_WAY)
            _spawn([tool, path])
    except OpenError:
        raise
    except OSError as e:
        raise OpenError("没能打开：%s" % (getattr(e, "strerror", None) or e)) from e


def reveal(path):
    """打开它所在的文件夹，能选中就选中它。"""
    try:
        if sys.platform == "win32":
            # explorer 的 /select 要和路径写在同一个参数里；它的退出码一向不是 0，不看
            _spawn(["explorer.exe", "/select,%s" % os.path.normpath(path)])
        elif sys.platform == "darwin":
            _spawn(["/usr/bin/open", "-R", path])
        else:
            tool = shutil.which("xdg-open")
            if not tool:
                raise OpenError(NO_WAY)
            _spawn([tool, path if os.path.isdir(path) else os.path.dirname(path)])
    except OpenError:
        raise
    except OSError as e:
        raise OpenError("没能打开文件夹：%s" % (getattr(e, "strerror", None) or e)) from e
