"""Windows 上路径超过 260 个字符时，程序的读、列、写、搜各是什么结果。公司电脑上 OneDrive / 共享盘同步下来的文件夹，
层数多、名字长，很容易超过。系统的 LongPathsEnabled 开关默认是关的。"""
import os, sys, json, time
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


print("LongPathsEnabled =", setting(), "| Python", sys.version.split()[0])
from helpers import Env, wait_until
LEVELS = ["2026年度经营分析与预算执行情况汇报材料汇编", "第三季度各事业部及区域公司经营情况专题汇报", "华东大区下属各分公司与办事处提交的原始材料",
          "经总经理办公会审议后修订的正式版本及其附件", "供董事会战略与投资委员会审阅的最终稿", "法务与财务会签意见及修改对照表", "会后补充材料与问题答复汇总"]
NAME = "关于华东大区第三季度经营情况的汇报（修订稿）"
script = []
env = Env([], mode="full")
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
    try:
        import docx
        d = docx.Document(); d.add_paragraph("董事会决议：同意第三季度分红方案。"); d.save(ext(os.path.join(deep, NAME + ".docx")))
    except Exception as e:
        print("准备 docx 失败：", type(e).__name__, e)
    for label, fn in (("直接 open（不加前缀）", lambda: open(os.path.join(deep, NAME + ".txt"), encoding="utf-8").read()),
                      ("os.listdir（不加前缀）", lambda: os.listdir(deep)),
                      ("os.path.exists（不加前缀）", lambda: os.path.exists(os.path.join(deep, NAME + ".txt"))),
                      ("os.path.realpath", lambda: len(os.path.realpath(os.path.join(deep, NAME + ".txt"))))):
        try:
            print("  %-28s → %r" % (label, fn()))
        except Exception as e:
            print("  %-28s → %s: %s" % (label, type(e).__name__, str(e)[:120]))
    relu = rel.replace("\\", "/")
    calls = [("list_dir", {"path": relu}), ("read_file", {"path": relu + "/" + NAME + ".txt"}), ("read_file", {"path": relu + "/" + NAME + ".docx"}),
             ("search_files", {"query": "修订稿"}), ("search_files", {"query": "128.6"}),
             ("write_file", {"path": relu + "/新写的说明.txt", "content": "这是程序新写的文件。"}),
             ("write_docx", {"path": relu + "/新写的纪要.docx", "markdown": "# 纪要\n\n同意分红方案。"}),
             ("read_file", {"path": relu + "/新写的纪要.docx"}),
             ("write_xlsx", {"path": relu + "/新写的表.xlsx", "sheets": [{"name": "表", "rows": [["地区", "销售额"], ["华东", 12800]]}]}),
             ("excel_read", {"path": relu + "/新写的表.xlsx", "sheet": "表"})]
    env.mock.script = [{"content": "", "tool_calls": [c]} for c in calls] + [{"content": "完成"}]
    sid = env.start("在很深的文件夹里读、列、写")
    wait_until(lambda: env.status(sid) in ("done", "paused", "error", "waiting"), 240)
    print("会话状态：", env.status(sid))
    results = env.results(sid)
    for (tool, args), r in zip(calls, results):
        print("  %-12s ok=%-5s %s" % (tool, r.get("ok"), str(r.get("content"))[:260].replace("\n", "⏎")))
    if len(results) < len(calls):
        print("  只做了 %d / %d 步" % (len(results), len(calls)))
        for e in env.events(sid, ("error", "status", "loop_guard"))[-4:]:
            print("   ", e["type"], json.dumps(e["payload"], ensure_ascii=False)[:300])
    for leaf in ("新写的说明.txt", "新写的纪要.docx", "新写的表.xlsx"):
        print("  磁盘上有没有 %-12s %s" % (leaf, os.path.exists(ext(os.path.join(deep, leaf)))))
finally:
    try:
        import shutil
        shutil.rmtree(ext(env.tmp), ignore_errors=True)
    except Exception:
        pass
    env.close()
