#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""钩子例子：Agent 每产出一个文件，就往归档文件夹里按日期存一份。

时机：产出了文件（artifact）。只管哪些：空着是全部，或者 *.xlsx|*.docx|*.pptx
命令：
    macOS / Linux：  "$CA_PYTHON" "$CA_APP_DIR/examples/hooks/archive.py"
    Windows：        "%CA_PYTHON%" "%CA_APP_DIR%\\examples\\hooks\\archive.py"

默认存到 ~/Documents/Agent产出/年-月-日/ 。想换地方：设环境变量 CA_ARCHIVE_DIR，或者复制这个文件改 DEST。
同名的不覆盖，后面加 (2)、(3)。在设置页点"试一下"时只说会存到哪儿，不真的复制。
"""
import json
import os
import shutil
import sys
import time

DEST = os.environ.get("CA_ARCHIVE_DIR") or os.path.join(os.path.expanduser("~"), "Documents", "Agent产出")


def free_name(folder, name):
    stem, ext = os.path.splitext(name)
    out, n = os.path.join(folder, name), 1
    while os.path.exists(out):
        n += 1
        out = os.path.join(folder, "%s (%d)%s" % (stem, n, ext))
    return out


def main():
    try:
        d = json.load(sys.stdin)
    except Exception:
        return 0
    src = d.get("abs_path")
    if not (isinstance(src, str) and src):
        return 0
    folder = os.path.join(DEST, time.strftime("%Y-%m-%d"))
    if d.get("test") or os.environ.get("CA_HOOK_TEST") == "1":
        print("试运行：真用的时候会把文件复制到 %s" % folder)
        return 0
    if not os.path.isfile(src):
        print("没有找到 %s，没有归档。" % src)
        return 0
    os.makedirs(folder, exist_ok=True)
    out = free_name(folder, os.path.basename(src))
    shutil.copy2(src, out)
    print("已归档到 %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
