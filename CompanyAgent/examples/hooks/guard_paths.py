#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""钩子例子：给某些文件加一道锁——有的一律不许动，有的每次都先问你。

时机：工具执行之前（pre_tool）。只管哪些：write_*|edit_file|move_file|delete_file
命令：
    macOS / Linux：  "$CA_PYTHON" "$CA_APP_DIR/examples/hooks/guard_paths.py"
    Windows：        "%CA_PYTHON%" "%CA_APP_DIR%\\examples\\hooks\\guard_paths.py"
建议勾上"钩子自己出错或超时，也拦下"。

用之前把这个文件复制到别处（比如 ~/agent-hooks/），改下面两张名单，命令里换成新位置。
写法是通配：* 任意一段字，? 一个字。路径是相对工作文件夹的，用 / 分隔。
"""
import fnmatch
import json
import sys

# 一律不许改、不许删、不许挪
LOCKED = ["合同/*", "*/合同/*", "*.key", "*.pem", "原始数据/*"]
# 每次都先问（就算批准方式选了"全放行"）
ASK_FIRST = ["*.xlsx", "*.docx", "*.pptx"]

PATH_KEYS = ("path", "src", "dst", "output_path", "out", "target")


def paths_of(args):
    out = []
    for k, v in (args or {}).items():
        if isinstance(v, str) and v.strip() and (k in PATH_KEYS or k.endswith("_path")):
            p = v.strip().replace("\\", "/")
            while p.startswith("./"):
                p = p[2:]
            out.append(p)
    return out


def hit(path, patterns):
    return next((p for p in patterns if fnmatch.fnmatch(path, p) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], p)), None)


def main():
    d = json.load(sys.stdin)                 # 读不出来就让它报错：配合"出错也拦下"，宁可拦错也不放过
    paths = paths_of(d.get("args"))
    for p in paths:
        pat = hit(p, LOCKED)
        if pat:
            sys.stderr.write("「%s」在锁定名单里（%s），不能改动。" % (p, pat))
            return 2                         # 退出码 2：拦下。上面这句话会原样告诉模型
    for p in paths:
        pat = hit(p, ASK_FIRST)
        if pat:
            print(json.dumps({"decision": "ask", "reason": "要动的是 %s（%s 每次都先问）" % (p, pat)}, ensure_ascii=False))
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
