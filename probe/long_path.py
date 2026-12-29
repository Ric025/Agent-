"""Windows 上路径超过 260 个字符、系统的 LongPathsEnabled 开关关着时：只读的工具要能读，写的要说清楚，深处的链接不能指到工作区外面。"""
import os, sys, json, tempfile, shutil
HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "CompanyAgent")
sys.path[:0] = [APP, os.path.join(APP, "tests")]


def setting():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            return winreg.QueryValueEx(k, "LongPathsEnabled")[0]
    except Exception as e:
        return "读不到（%s）" % type(e).__name__


def ext(p):
    return "\\\\?\\" + p if os.name == "nt" and not p.startswith("\\\\?\\") else p


from agent import policy
print("LongPathsEnabled =", setting(), "| 程序认为能不能开长路径：", policy.long_paths_enabled(), "| Python", sys.version.split()[0])
from helpers import Env, wait_until
LEVELS = ["2026年度经营分析与预算执行情况汇报材料汇编", "第三季度各事业部及区域公司经营情况专题汇报", "华东大区下属各分公司与办事处提交的原始材料",
          "经总经理办公会审议后修订的正式版本及其附件", "供董事会战略与投资委员会审阅的最终稿", "法务与财务会签意见及修改对照表", "会后补充材料与问题答复汇总"]
NAME = "关于华东大区第三季度经营情况的汇报（修订稿）"
bad = 0
env = Env([], mode="full")
outside = tempfile.mkdtemp(prefix="ca_outside_")
try:
    rel = ""
    for level in LEVELS * 3:
        rel = os.path.join(rel, level) if rel else level
        if len(os.path.join(env.root, rel, NAME + ".docx")) > 330:
            break
    deep = os.path.join(env.root, rel)
    print("工作区根目录 %d 个字符；最深的文件完整路径 %d 个字符" % (len(env.root), len(os.path.join(deep, NAME + ".docx"))))
    os.makedirs(ext(deep), exist_ok=True)
    with open(ext(os.path.join(deep, NAME + ".txt")), "w", encoding="utf-8") as f:
        f.write("华东大区第三季度营业收入 128.6 亿元，同比增长 12.4%。")
    import docx, openpyxl
    d = docx.Document(); d.add_paragraph("董事会决议：同意第三季度分红方案。"); d.save(ext(os.path.join(deep, NAME + ".docx")))
    wb = openpyxl.Workbook(); wb.active.title = "分红"; wb.active.append(["股东", "金额"]); wb.active.append(["甲公司", 1280]); wb.save(ext(os.path.join(deep, "分红表.xlsx"))); wb.close()
    with open(os.path.join(outside, "机密.txt"), "w", encoding="utf-8") as f:
        f.write("工作区外面的内容")
    link = os.path.join(deep, "链接")
    try:
        import _winapi
        _winapi.CreateJunction(outside, ext(link))
        print("深处的链接建好了：%d 个字符 → %s" % (len(link), outside))
    except Exception as e:
        link = None
        print("深处的链接没建成：", type(e).__name__, e)
    relu = rel.replace("\\", "/")
    print("—— 路径这一层 ——")
    for label, fn in (("直接 open（不加前缀）", lambda: open(os.path.join(deep, NAME + ".txt"), encoding="utf-8").read()[:12]),
                      ("resolve（没说只读）", lambda: policy.resolve(env.root, relu + "/" + NAME + ".txt")),
                      ("resolve（只读）开头", lambda: policy.resolve(env.root, relu + "/" + NAME + ".txt", long_ok=True)[:12]),
                      ("resolve（只读）打开", lambda: open(policy.resolve(env.root, relu + "/" + NAME + ".txt", long_ok=True), encoding="utf-8").read()[:12]),
                      ("resolve（写）", lambda: policy.resolve(env.root, relu + "/新的.txt", write=True, long_ok=True)),
                      ("给人看的写法", lambda: policy.workspace_relpath(env.root, policy.resolve(env.root, relu + "/" + NAME + ".txt", long_ok=True))[-30:]),
                      ("链接真正指向", lambda: policy.realpath(os.path.join(link, "机密.txt")) if link else "（没有链接）"),
                      ("经过链接读（只读）", lambda: policy.resolve(env.root, relu + "/链接/机密.txt", long_ok=True) if link else "（没有链接）"),
                      ("经过链接读（没说只读）", lambda: policy.resolve(env.root, relu + "/链接/机密.txt") if link else "（没有链接）")):
        try:
            print("  %-22s → %r" % (label, fn()))
        except Exception as e:
            print("  %-22s → %s: %s" % (label, type(e).__name__, str(e)[:110]))
    if link:
        try:
            policy.resolve(env.root, relu + "/链接/机密.txt", long_ok=True)
            bad += 1
            print("  !! 经过深处的链接读到了工作区外面")
        except policy.PathError as e:
            ok = "工作区之外" in str(e)
            bad += not ok
            print("  经过链接读被拒绝：%s" % ("对" if ok else "理由不对：" + str(e)[:80]))
    print("—— 工具这一层 ——")
    calls = [("list_dir", {"path": relu}, True, NAME + ".txt"), ("read_file", {"path": relu + "/" + NAME + ".txt"}, True, "128.6 亿元"),
             ("read_file", {"path": relu + "/" + NAME + ".docx"}, True, "同意第三季度分红方案"),
             ("excel_inspect", {"path": relu + "/分红表.xlsx"}, True, "分红"),
             ("excel_read", {"path": relu + "/分红表.xlsx", "sheet": "分红"}, True, "甲公司"),
             ("search_files", {"query": "128.6"}, True, "260 个字符上限"),
             ("write_file", {"path": relu + "/新写的说明.txt", "content": "这是程序新写的文件。"}, False, "260 个字符上限"),
             ("write_docx", {"path": relu + "/新写的纪要.docx", "markdown": "# 纪要\n\n同意分红方案。"}, False, "260 个字符上限")]
    env.mock.script = [{"content": "", "tool_calls": [(c[0], c[1])]} for c in calls] + [{"content": "完成"}]
    sid = env.start("在很深的文件夹里读、列、写")
    wait_until(lambda: env.status(sid) in ("done", "paused", "error", "waiting"), 240)
    print("会话状态：", env.status(sid))
    results = env.results(sid)
    for (tool, args, want_ok, want_text), r in zip(calls, results):
        text = str(r.get("content"))
        good = bool(r.get("ok")) == want_ok and want_text in text and "\\\\?\\" not in text and "工具内部错误" not in text
        bad += not good
        at = text.find(want_text)
        print("  %-4s %-13s ok=%-5s %s" % ("对" if good else "不对", tool, r.get("ok"), (text[max(0, at - 30): at + 60] if at >= 0 else text[:200]).replace("\n", "⏎")))
    if len(results) < len(calls):
        bad += 1
        print("  只做了 %d / %d 步" % (len(results), len(calls)))
    for leaf in ("新写的说明.txt", "新写的纪要.docx"):
        there = os.path.exists(ext(os.path.join(deep, leaf)))
        bad += there
        print("  磁盘上有没有 %-12s %s" % (leaf, there))
finally:
    try:
        if os.name == "nt" and os.path.lexists(ext(os.path.join(env.root, rel, "链接"))):
            os.rmdir(ext(os.path.join(env.root, rel, "链接")))
    except Exception:
        pass
    shutil.rmtree(ext(env.tmp), ignore_errors=True)
    shutil.rmtree(outside, ignore_errors=True)
    env.close()
print("结果：", "全部符合预期" if not bad else "有 %d 处不符合预期" % bad)
sys.exit(1 if bad and "--strict" in sys.argv else 0)
