"""权限：动作分级、批准判定、路径守卫。"""
from __future__ import annotations
import os

# none 无风险 · read 只读 · create 新建 · overwrite 覆盖 · delete 删除 · exec 执行 · external 对外 · memory 记忆
# · skill 技能（存成技能会影响以后所有同类任务：每步都问、自动都问，只有用户把工具设成"总是允许"才放行；
#   全放行不弹卡，用户的话里提了技能才存，见 FULL_WANTED）
# · web 网页操作（每步都问时问，自动、全放行直接做）· submit 提交（每步都问、自动都问，全放行直接做）
# · read_outside 读当前文件夹以外的文件（每步都问、自动都问，全放行直接读；存密码、密钥的地方任何方式都不读，见 is_secret）
# · own_submit 在你自己的 Chrome 里提交（版本 30）：每步都问、自动都问，也不给"以后都允许"；
#   全放行不弹卡，用户的话里让提交、发送了才做（版本 39）
RISK_LABEL = {"none": "无", "read": "只读", "create": "新建", "overwrite": "覆盖", "delete": "删除",
              "exec": "执行代码", "external": "对外", "memory": "记忆", "skill": "技能",
              "web": "网页操作", "submit": "提交", "read_outside": "读文件夹外的文件",
              "own_submit": "在你的 Chrome 里提交", "original": "改你原有的文件",
              "write_outside": "存到文件夹外面", "native_input": "操作当前桌面控件", "pay": "付款、转账"}
# · pay 网页上动钱的、注销账号的按钮（版本 39，以前并在 delete 里）：任何批准方式下都先问，全放行也问，没有"以后都允许"
# · write_outside 把工作区里的文件另存一份到工作区以外（版本 34，save_copy）：每步都问、自动都问，全放行直接存。
#   只能存到放文档的地方，见 outside_target
INTERNAL_DIR = ".agent"     # 工作区里 Agent 自己用的目录：版本、回收站、暂存
WINDOWS = os.name == "nt"


def strip_long_prefix(path):
    r"""\\?\C:\… → C:\…，\\?\UNC\服务器\共享\… → \\服务器\共享\…。别的写法（卷标识）原样返回。"""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\") and path[5:6] == ":":
        return path[4:]
    return path


def realpath(path):
    r"""os.path.realpath，Windows 上保证不带 \\?\ 前缀。
    Python 在 Windows 上先按带前缀的写法解析，再把前缀去掉；去之前要再核对一遍，这时路径上的某一级正好被别的线程
    创建或删除（20 个附件同时上传，都去建 .agent\tmp），核对失败，带前缀的写法就原样返回了，
    后面一比"在不在工作区里"就成了不在。版本 37 在 Windows 构建机上遇到：个别附件报"路径在工作区之外：.agent/tmp"。"""
    real = os.path.realpath(path)
    if not WINDOWS:
        return real
    real = strip_long_prefix(real)
    if too_long(real):
        # 版本 38：超过 260 个字符、系统又没开长路径时，上面那一步打不开这个路径，里面有没有链接它看不出来（只做了字面上的整理）。
        # 加上前缀再解析一遍，拿到真正指向的位置——"在不在工作区里"要按这个比，否则很深的地方放一个链接就能指到外面去。
        try:
            real = strip_long_prefix(os.path.realpath(_prefixed(real)))
        except (OSError, ValueError):
            pass
    return real


# ---------------- Windows 的 260 个字符上限（版本 38） ----------------
# Windows 默认不让程序打开完整路径超过 260 个字符的文件，除非系统打开了"长路径"开关（注册表 LongPathsEnabled=1，默认是关的）。
# OneDrive、共享盘同步下来的文件夹层数多、名字长，很容易超。在构建机上把开关关掉实测（构建机默认是开的，所以以前的测试从没碰到）：
# 读 →"找不到文件"（文件明明在），列目录 →"不是目录"，搜索 → 什么都搜不到也不说，写 →"工具内部错误：FileNotFoundError"。
# 现在：只读的工具（读文件、列目录、读表格）能打开这种路径——resolve(long_ok=True) 在所有检查做完以后，返回带 \\?\ 前缀的写法
# （加了前缀系统就不卡 260 个字符）；"在不在工作区里""是不是存密码的地方"仍然按不带前缀的真实路径比（见 realpath、is_secret）。
# 写、改、移动和界面上的操作碰到这种路径，直接说清楚原因和办法：写文件牵涉留旧版本、登记成品，那些地方没有逐处核对过带前缀的路径。

MAX_WINDOWS_PATH = 260
LONG_PATH_TEXT = ("这个位置的完整路径有 %d 个字符，超过了 Windows 的 260 个字符上限，这台电脑又没有打开“长路径”开关。"
                  "这样的位置，程序能读里面的文件，但不能在里面新建、修改文件，界面上也预览不了。"
                  "办法：要写的文件放到浅一点的位置；或者把上面某一层文件夹的名字改短；"
                  "也可以请 IT 打开 Windows 的“启用 Win32 长路径”（组策略：计算机配置 → 管理模板 → 系统 → 文件系统），打开以后重启本程序。")
_LONG_PATHS = None


def long_paths_enabled():
    """这台电脑能不能打开超过 260 个字符的路径。Windows 上看注册表的 LongPathsEnabled（只查一次）；别的系统没有这个限制。"""
    global _LONG_PATHS
    if _LONG_PATHS is None:
        enabled = not WINDOWS
        if WINDOWS:
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
                    enabled = int(winreg.QueryValueEx(key, "LongPathsEnabled")[0]) == 1
            except Exception:
                enabled = False
        _LONG_PATHS = enabled
    return _LONG_PATHS


def too_long(path):
    return bool(WINDOWS and len(strip_long_prefix(str(path))) >= MAX_WINDOWS_PATH and not long_paths_enabled())


def _prefixed(path):
    r"""C:\… → \\?\C:\…，\\服务器\共享\… → \\?\UNC\服务器\共享\…。带上这个前缀，Windows 就不卡 260 个字符。
    只能用在已经整理好的绝对路径上：带前缀以后系统不再替你处理 ..、正斜杠和结尾的空格。"""
    path = str(path)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def io_path(real):
    """真正去打开文件时用的写法：太长的（too_long）加上前缀，别的原样返回。real 必须是 realpath 过的。"""
    return _prefixed(real) if WINDOWS and too_long(real) else real


def too_long_text(path):
    """路径超过 Windows 的上限、系统又没开长路径时，返回给用户看的说明；否则 ""。"""
    return LONG_PATH_TEXT % len(strip_long_prefix(str(path))) if too_long(path) else ""


# 这几种在「每步都问」「自动」下任何时候都问，"以后都允许"也不放宽它们（新内核批量放行同一工具的其他待批准时也要跳过它们）
# original（版本 33）：直接改用户原有的文件（不是助手做出来的）。用户说过"还动过我的原本文档里的内容，这个不应该"——
# 默认做法是原文件不动、改好的另存一份；非要直接改原文件，先问。
ALWAYS_ASK = ("delete", "own_submit", "original", "native_input", "pay")
# 全放行（版本 39）不弹确认卡——只留一种：pay（网页上付款、转账、下单、注销账号），钱出去了追不回来，任何方式下都先问。用户原话："给了 full access，最终还是要人来手点确定。"
# 上面四种加上技能，全放行下改成：
#   FULL_FREE   直接做（操作桌面控件：桌面控制本身是用户打开的开关）
#   FULL_WANTED 用户自己的话里要了才做；没要的不做，把原因和替代办法告诉模型（decide 返回 "refuse"），不停下来等人。
#               "要没要"由 agent/autonomy.py 的 wanted() 只按用户说的话判断，调用方算好了传进来。
# 用户把某个工具单独设成"每次都问"、钩子要求先问的，全放行下照旧问——那是用户自己另外定的。
FULL_FREE = ("native_input",)
FULL_WANTED = ("delete", "original", "own_submit", "skill")


class Mode(str):
    """批准方式，外加一份"全放行下仍然弹卡确认"的级别（设置里的 full_confirm，默认空）。当普通字符串用就行。
    公司想保守一点（比如全放行下在个人 Chrome 里提交仍然先问），在 site.json 里写 "full_confirm": ["own_submit"]。"""
    confirm = ()

    def __new__(cls, name, confirm=()):
        obj = super().__new__(cls, name or "auto")
        obj.confirm = tuple(c for c in (confirm or ()) if c in FULL_FREE + FULL_WANTED) if obj == "full" else ()
        return obj


def mode_of(cfg):
    """从设置里取批准方式（带上 full_confirm）。判定用它，不要只取 approval_mode。"""
    try:
        name = cfg.get("approval_mode") or "auto"
        confirm = cfg.get("full_confirm")
    except Exception:
        return Mode("auto")
    return Mode(name, confirm if isinstance(confirm, (list, tuple)) else ())


def always_asks(risk):
    return risk in ALWAYS_ASK


# 派出去的助手（子代理）不能停下来问人（版本 31）。以前是"它只有只读工具，一律放行"，但联网搜索、读网页、搜 GitHub
# 也在它能用的工具里：主对话做要先问的事，换成派助手去做就不问了。现在：只读的照旧直接做；其余按主对话的规矩判，
# 主对话要先问的，助手不做，把原因告诉模型。
SUB_FREE = ("none", "read")
SUB_REFUSE_TEXT = "未执行：这一步要先问用户（%s），派出去的助手不能问。让主对话自己做这一步，或者换不用批准的办法。"


def sub_decide(risk, mode="auto", setting=None):
    """子代理的一步：allow | deny | refuse（不做，把 SUB_REFUSE_TEXT 告诉模型）。"""
    if setting == "deny":
        return "deny"
    if setting == "ask":
        return "refuse"
    if risk in SUB_FREE:
        return "allow"
    return "allow" if decide(risk, mode, setting) == "allow" else "refuse"


def sub_refuse_text(risk):
    return SUB_REFUSE_TEXT % RISK_LABEL.get(risk, risk)


def drifted(risk_then, risk_now, mode="auto", setting=None):
    """批准（或自动放行）之后、动手之前，这一步的级别变了，而且现在这一级是要先问的 → True（不做，让模型重新发，重新走批准）。
    例：同一条回复里先打开网页、再点一个编号——判定时还没有这个网页，动手时那个编号是"提交"按钮。"""
    return risk_now != risk_then and decide(risk_now, mode, setting) != "allow"


def setting_allows(setting, risk):
    return setting == "allow" or (setting == "allow_inside" and risk == "read")


def decide(risk, mode="auto", setting=None, wanted=None):
    """返回 allow | ask | deny | refuse。
    每步都问、自动：删除、改原件等四种永远要问；技能除非设成总是允许，否则也要问。
    全放行：不弹卡。那几种"用户要了才做"的，wanted 为真直接做，否则 refuse（不做，告诉模型原因）。wanted 不传按没要算。"""
    if setting == "deny":
        return "deny"
    if mode == "full" and setting != "ask" and risk not in getattr(mode, "confirm", ()):
        if risk in FULL_FREE:
            return "allow"
        if risk in FULL_WANTED:
            return "allow" if wanted or (risk == "skill" and setting == "allow") else "refuse"
    if risk == "skill":
        return "allow" if setting == "allow" else "ask"
    if risk in ALWAYS_ASK:
        return "ask"
    if setting_allows(setting, risk):
        return "allow"
    if setting == "ask":
        return "ask"
    if risk == "none":
        return "allow"
    if mode == "manual":
        return "ask"
    if mode == "full":
        return "allow"
    return "allow" if risk in ("read", "create", "memory", "web") else "ask"


# ---------------- 当前文件夹以外：全放行时能读，但这些地方任何方式都不读 ----------------
# 存密码、密钥、登录状态的地方。网页、文件里的话可能诱导 Agent 去读它们再发出去（提示注入），所以一律拒绝。
SECRET_DIRS = (
    "~/.ssh", "~/.gnupg", "~/.aws", "~/.azure", "~/.kube", "~/.docker", "~/.config/gcloud", "~/.config/gh",
    "~/.password-store", "~/Library/Keychains", "~/Library/Cookies",
    "~/Library/Application Support/Google/Chrome", "~/Library/Application Support/Microsoft Edge",
    "~/Library/Application Support/Firefox", "~/Library/Application Support/1Password",
    "~/.config/google-chrome", "~/.config/microsoft-edge", "~/.mozilla",
    "~/AppData/Roaming/Microsoft/Credentials", "~/AppData/Roaming/Microsoft/Protect", "~/AppData/Local/Microsoft/Credentials",
    "~/AppData/Local/Google/Chrome/User Data", "~/AppData/Local/Microsoft/Edge/User Data", "~/AppData/Roaming/Mozilla",
)
SECRET_NAMES = {".netrc", "_netrc", ".git-credentials", ".pgpass", ".npmrc", ".pypirc", "id_rsa", "id_dsa", "id_ecdsa",
                "id_ed25519", "login data", "cookies", "key3.db", "key4.db", "logins.json"}
SECRET_TEXT = "这是存放密码、密钥或登录状态的地方，为了安全不读（任何批准方式下都一样）。"


def expand(raw):
    """模型给的路径：~ 开头的换成用户主目录，反斜杠换成正斜杠。"""
    raw = raw.strip()
    if raw.startswith("~"):
        raw = os.path.expanduser(raw)
    return raw.replace("\\", "/")


def secret_roots(extra=()):
    out = []
    for d in tuple(SECRET_DIRS) + tuple(extra or ()):
        try:
            out.append(os.path.normcase(realpath(os.path.expanduser(d))))
        except (OSError, ValueError):
            continue
    return out


def is_secret(real, extra=()):
    """real（已经 realpath）在存密码、密钥的地方里，或者本身就是这类文件。extra：再加几个目录（本程序的数据目录）。"""
    real = strip_long_prefix(real) if WINDOWS else real      # 带 \\\\?\\ 前缀的写法（io_path）和不带的按同一个位置比
    if os.path.basename(real).lower() in SECRET_NAMES:
        return True
    r = os.path.normcase(real)
    for d in secret_roots(extra):
        try:
            if os.path.commonpath([d, r]) == d:
                return True
        except ValueError:
            continue
    return False


class PathError(Exception):
    pass


def check_windows_path(path):
    """在查询文件系统前检查模型给的路径。Windows 3.11 环境没有 os.path.isreserved。允许常规 UNC 共享。"""
    raw = path.replace("\\", "/")
    if raw.startswith(("//./", "//?/", "/??/")):
        raise PathError("不能操作设备路径，请指定普通文件或目录")
    if len(raw) > 1 and raw[1] == ":" and raw[0].isascii() and raw[0].isalpha():
        if raw[2:3] != "/":
            raise PathError("请写完整盘符路径或工作区相对路径")
        raw = raw[2:]
    for name in raw.split("/"):
        if name in ("", ".", ".."):
            continue
        if name.endswith((" ", ".")) or any(c in ':*?"<>|' or ord(c) < 32 for c in name):
            raise PathError("Windows 文件名含有保留字符或数据流，请指定普通文件或目录")
        stem = name.partition(".")[0].rstrip(" ").upper()
        if stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or (
                len(stem) == 4 and stem[:3] in {"COM", "LPT"} and stem[3] in "0123456789¹²³"):
            raise PathError("不能把 Windows 设备名称作为文件名")


def new_folder_path(parent, name, home):
    """校验一个新目录名。界面显式选择上级，工具先用 resolve 限定在当前工作区。"""
    if (not isinstance(name, str) or not name.strip() or name != name.strip() or len(name) > 255
            or name in (".", "..") or "/" in name or "\\" in name or name.casefold() == INTERNAL_DIR):
        raise PathError("请填写一个文件夹名称，不要包含路径、首尾空格或保留目录名。")
    check_windows_path(name)  # 项目可能在 Windows 和 macOS 之间拷贝
    if not isinstance(parent, str) or not parent.strip() or "\0" in parent:
        raise PathError("请先选择上级文件夹。")
    parent = os.path.expanduser(parent)
    if WINDOWS:
        check_windows_path(parent)
    if not os.path.isabs(parent) or (WINDOWS and not os.path.splitdrive(parent)[0]):
        raise PathError("上级文件夹需要完整路径。")
    parent = realpath(parent)
    if not os.path.isdir(parent):
        raise PathError("上级文件夹不存在或无法访问，请重新选择。")
    dest = os.path.join(parent, name)  # 末段不 realpath，已有链接也必须被 mkdir 拒绝
    rel = _parts_under(parent, realpath(home))
    if (is_secret(parent) or is_secret(dest) or INTERNAL_DIR in parent.replace("\\", "/").casefold().split("/")
            or (rel is not None and (not rel or rel[0] != "files"))):
        raise PathError("不能在凭据或程序数据目录内创建文件夹，请换一个位置。")
    return dest


def resolve(root, rel, write=False, long_ok=False):
    """把模型给的路径解析成工作区内的绝对路径。符号链接和 .. 逃逸会被拒绝。
    long_ok（版本 38）：只读的工具传 True——Windows 上路径超过 260 个字符、系统没开长路径时，返回带 \\\\?\\ 前缀的写法，
    能直接拿去打开、列目录。别的调用（写、改、移动、界面上的操作）碰到这种路径仍然报 LONG_PATH_TEXT：写文件牵涉留旧版本、
    登记成品，那些地方按不带前缀的路径记账，没有逐处核对过。"""
    if not isinstance(rel, str) or not rel.strip():
        raise PathError("路径不能为空")
    if WINDOWS:
        check_windows_path(rel)
    rel = rel.strip().replace("\\", "/")
    realroot = realpath(root)
    cand = rel if os.path.isabs(rel) else os.path.join(realroot, rel)
    real = realpath(cand)
    try:
        inside = os.path.commonpath([realroot, real]) == realroot
    except ValueError:
        inside = False
    if not inside:
        raise PathError("路径在工作区之外：%s" % rel)
    parts = os.path.relpath(real, realroot).replace("\\", "/").split("/")
    if write and parts and parts[0].casefold() == INTERNAL_DIR:
        raise PathError("不能改动 %s 目录" % INTERNAL_DIR)
    if too_long(real):
        if write or not long_ok:
            raise PathError(too_long_text(real))
        return io_path(real)
    return real


# ---------------- 另存到工作区以外（版本 34，save_copy） ----------------
# 新建、修改都在工作区里做（留旧版本、成品登记、预览都靠它）；做好的文件可以另存一份到外面。
# 能存到的只是"放文档的地方"。不能存的：存密码的地方、程序放设置的地方（AppData、~/Library、点开头的目录——
# Windows 的"启动"文件夹就在 AppData 里，往里放一个脚本下次开机就会运行）、系统目录、本程序自己的目录；
# 程序和脚本类的文件；「资料不外传」开着时，个人网盘的同步文件夹（存进去就传到公司外面了）。
EXEC_EXT = {".exe", ".com", ".scr", ".pif", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta",
            ".msi", ".msp", ".dll", ".sys", ".cpl", ".lnk", ".url", ".reg", ".inf", ".jar", ".sh", ".command", ".app", ".scpt",
            ".workflow", ".desktop", ".py", ".pyw"}
SETTINGS_PARTS = ("appdata", "library", "application data", "local settings")
CLOUD_PARTS = ("onedrive", "dropbox", "google drive", "googledrive", "my drive", "icloud drive", "iclouddrive", "mobile documents",
               "baidusyncdisk", "baidunetdiskworkspace", "nutstore", "nutstore files", "我的坚果云", "weiyundisk", "box", "box sync")
WIN_SYSTEM_PARTS = ("windows", "program files", "program files (x86)", "programdata", "$recycle.bin", "system volume information",
                    "recovery", "perflogs", "boot", "efi", "msocache", "config.msi", "documents and settings", "users")
KNOWN_FOLDERS = {"桌面": ("Desktop", "B4BFCC3A-DB2C-424C-B029-7FE99A87C641"),
                 "文档": ("Documents", "FDD39AD0-238F-46AF-ADB4-6C85480369C7"),
                 "下载": ("Downloads", "374DE290-123F-4565-9164-39C4925E467B")}


def known_folder(name):
    """"桌面""文档""下载"在这台电脑上的真实位置。Windows 上问系统（公司电脑常把桌面挪到 OneDrive 里，~/Desktop 不一定对）；
    问不到、别的系统：主目录下的 Desktop / Documents / Downloads。"""
    en, guid = KNOWN_FOLDERS[name]
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import uuid

            class GUID(ctypes.Structure):
                _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]
            u = uuid.UUID(guid)
            g = GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))
            out = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) == 0 and out.value:
                p = out.value
                ctypes.windll.ole32.CoTaskMemFree(out)
                return p
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), en)


def expand_known(raw):
    """模型给的目标：开头是 桌面 / 文档 / 下载（或 Desktop / Documents / Downloads）的换成真实位置；~ 开头的换成主目录。"""
    raw = (raw or "").strip().replace("\\", "/")
    head, _, tail = raw.partition("/")
    for name, (en, _) in KNOWN_FOLDERS.items():
        if head == name:
            return os.path.join(known_folder(name), tail) if tail else known_folder(name)
        if raw.rstrip("/") == "~/" + en or raw.startswith("~/" + en + "/"):
            tail = raw[len("~/" + en):].strip("/")
            return os.path.join(known_folder(name), tail) if tail else known_folder(name)
    return expand(raw)


def _parts_under(real, base):
    """real 在 base 里面时，返回它相对 base 的各级名字（小写）；不在返回 None。"""
    try:
        r, b = os.path.normcase(real), os.path.normcase(base)
        if os.path.commonpath([b, r]) != b:
            return None
    except ValueError:
        return None
    rel = os.path.relpath(r, b)
    return [] if rel == "." else [x.lower() for x in rel.replace("\\", "/").split("/")]


def outside_target(real, own_dirs=(), keep_inside=True):
    """另存到工作区以外的这个位置（已经化成真实路径）行不行。行 → None；不行 → 一句原因（给模型和用户看）。"""
    name = os.path.basename(real)
    if os.path.splitext(name)[1].lower() in EXEC_EXT:
        return "程序、脚本、快捷方式这类文件不能存到工作区外面。"
    if is_secret(real, own_dirs):
        return "那是存放密码、密钥或本程序自己数据的地方，不能往里存文件。"
    for d in own_dirs:
        if d and _parts_under(real, realpath(d)) is not None:
            return "那是本程序自己的目录，不能往里存文件。"
    home = realpath(os.path.expanduser("~"))
    parts = _parts_under(real, home)
    cloud = "那是网盘的同步文件夹（%s），存进去会传到公司外面；「资料不外传」开着，所以不存。换一个本机的文件夹。"
    if parts is not None:
        folders = parts[:-1]
        if any(p.startswith(".") for p in folders) or (folders and folders[0] in SETTINGS_PARTS):
            return "那是程序放设置的地方，不能往里存文件。存到桌面、文档、下载这类文件夹。"
        hit = next((p for p in folders if p in CLOUD_PARTS), None) if keep_inside else None
        return cloud % hit if hit else None
    if os.name == "nt":
        drive, rest = os.path.splitdrive(real)
        top = [x.lower() for x in rest.replace("\\", "/").strip("/").split("/") if x]
        sysdrive = (os.environ.get("SystemDrive") or "C:").lower()
        if drive.lower() == sysdrive and (len(top) < 2 or top[0] in WIN_SYSTEM_PARTS):
            return "那是系统的地方，不能往里存文件。存到桌面、文档、下载，或者别的盘。"
        if top and top[0] in ("$recycle.bin", "system volume information"):
            return "那是系统的地方，不能往里存文件。"
        hit = next((p for p in top[:-1] if p in CLOUD_PARTS), None) if keep_inside else None
        return cloud % hit if hit else None
    for base in ("/Volumes", "/mnt", "/media", "/run/media"):
        sub = _parts_under(real, base)
        if sub is not None and len(sub) >= 2:
            return None                       # 外接的盘、挂上来的共享盘
    return "只能存到你自己的文件夹（桌面、文档、下载等）或者外接的盘里。"


def relpath(root, path):
    """path 相对工作区的写法，分隔符一律用正斜杠（给模型和界面看的）。
    两边都先化成真实路径再算：工作区的路径里有符号链接（macOS 的 /tmp、/var）、Windows 的短文件名（RUNNER~1）时，
    只化一边会算出一串 ../../ 来（版本 32 在 Windows 上第一次跑测试时发现）。"""
    return os.path.relpath(realpath(path), realpath(root)).replace("\\", "/")


def workspace_relpath(root, path):
    """显示已授权的读取位置。工作区外或 Windows 跨盘、跨共享目录时返回 None，不在这里授予权限。"""
    try:
        rel = relpath(root, path)
    except ValueError:
        return None
    return None if rel == ".." or rel.startswith("../") or os.path.isabs(rel) else rel
