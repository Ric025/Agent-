"""配置：数据目录、默认值、读写设置。只用标准库。"""
from __future__ import annotations
import json, os, sys, copy, threading

APP_NAME = "CompanyAgent"

SETTINGS_VERSION = 39         # 设置文件是照哪一版的默认值存的（见 carry_over）

DEFAULTS = {
    "settings_version": SETTINGS_VERSION,
    "display_name": "Agent",
    "instructions": "",            # 对所有对话生效的要求（说话风格、规矩）；设置页能填，最多 2000 字（版本 21）
    "user_location": "",           # 所在城市（设置页能填）；空着时按电脑时区推断，见 agent/whereami.py
    "port": 8765,
    # 模型端点池。可以写多个，运行时会探活并在失败时换台。
    # 默认是空的（版本 34）：以前这里预先放了一条"模型服务 http://127.0.0.1:8000/v1"，装好一打开，模型那一页就有一条
    # 没人填过的地址，用户以为是谁的测试配置留在里面了。现在一条都不预填，界面上请用户点"添加模型"。
    # 真正的地址和模型名在界面"设置 → 模型"里填，或者写在项目目录的 site.json（本单位的默认值，不进 git，见 load_site）。
    # 代码里不要写任何单位自己的内网地址、机器名、模型名。
    "endpoints": [],
    "model": {
        "context_window": 32768,   # 输入输出共用
        "context_auto": True,      # 上下文大小按模型服务报的来（探测不到时才用上面那个数）；端点自己写了 context_window 的以它为准
        "context_use_max": 262144,  # 自动认出来的上下文大小最多按这么大用（0 = 不封顶）。给模型自己填了大小的不受它限制（版本 34）
        "max_output": 0,           # 一次最多让模型写多少 token。0 = 自动：上下文 20 万以上的模型 8192，其余 4096（版本 34；以前固定 4096）
        "temperature": 0.3,
        "timeout": 180,
        "thinking": False,         # 是否开启模型的思考模式（真实模型测试后再定默认值）
        "tool_mode": "auto",       # auto | native | json
        "local_ocr": True,          # 对话中仅在纯文本模型需要兜底或员工明确要求 OCR 时使用；资料库建索引单独处理
        # 手写的模型能力（只能写在配置文件里），形如 {"vision": false, "tools": true}；端点自己也可以写 caps 和 context_window
        "caps": {},
    },
    # 全放行（版本 39）：不弹确认卡。删除、改原件、在你的 Chrome 里提交、存技能，用户的话里要了才做（agent/autonomy.py）；
    # 密码框、验证码、存密码的目录、资料外传照样拦。
    "approval_mode": "auto",
    # 全放行下仍然弹卡确认的动作级别，默认空（不弹）。可填 delete、original、own_submit、native_input、skill。
    # 公司想保守一点的写在 site.json 里，例如 ["own_submit"]：全放行下在个人 Chrome 里提交仍然先问。
    "full_confirm": [],
    # max_steps、max_minutes：连续做多少步、跑多久之后停下来问要不要继续。0 = 不限（版本 33 起的默认；
    # 以前是 40 步、30 分钟，读一份长文件就会撞上。Hermes、OpenClaw、Codex 默认都不按步数停）。
    # 卡在同一个动作上转圈（工具分组里的 loop_guard）和连续失败（max_failures）照样会停。
    # 全放行下（版本 39）：连续失败到了 max_failures 先提醒模型换办法，3 倍才停；重复调用再发也不停，算失败。
    "budgets": {"max_steps": 0, "max_failures": 4, "max_minutes": 0,
                # 已有操作进度时只重连未完成的模型请求，0 = 关闭额外重连。版本 39：120 → 1800（服务器重启、换模型要十几分钟）
                "reconnect_seconds": 1800,
                # tool_result_chars：一个工具结果最多留多少字。0 = 自动，跟着模型的上下文大小走（版本 34；以前固定 6000）
                # 子任务按进度持续工作，0 = 不限。显式指定正数时仍是硬上限。
                "tool_result_chars": 0, "sub_agent_steps": 0},
    # 版本 26：子代理并行（照 Hermes 的 delegation.max_concurrent_children）。max_parallel：同时跑几个（两台小型机，默认 3）；
    # max_tasks：一次最多派几个，超了报错让模型分两次派，不悄悄截掉
    # auto_split：自动拆分独立读件、员工给出的独立编号条目。关闭后仍可按原流程调用 spawn_agent。
    # 可选 strategy 默认 adaptive，优先在主任务内并发阅读小批次。groups 保留原分组方式。
    "subagents": {"max_parallel": 3, "max_tasks": 8, "auto_split": True},
    # 版本 28：多端接入（agent/gateway/，照 Hermes 的 messaging gateway）。默认关。progress：一轮做了 20 秒还没答完先回一句"还在做"。
    # 每个平台：enabled、凭据、allowed_users（白名单里的人不用配对；别人要用配对码，由主人在"设置 → 多端"里批准）
    "gateway": {"enabled": False, "progress": True,
                "platforms": {"telegram": {"enabled": False, "token": "", "allowed_users": []},
                              "feishu": {"enabled": False, "app_id": "", "app_secret": "", "allowed_users": []},
                              "dingtalk": {"enabled": False, "client_id": "", "client_secret": "", "allowed_users": []}}},
    # enabled：联网搜索（版本 21 起默认开；抓取任意网页另外要文件夹的网络设成"开放"）。
    # provider：auto（填了 search_url 用自建的 SearXNG，否则 DuckDuckGo，不用钥匙）| duckduckgo | searxng | tavily | brave；
    # api_key：tavily、brave 的钥匙。github：在 GitHub 上找开源项目（只连 GitHub 的搜索接口）
    "web": {"enabled": True, "search_url": "", "provider": "auto", "api_key": "", "github": True},
    "mcp_servers": {},             # {"名字": {"command": [...], "env": {...}}}
    # 钩子（docs/钩子.md）：在固定的时机跑你配置的命令。rules 里每条 {id, name, event, match, command, timeout, required, enabled}
    "hooks": {"enabled": True, "rules": []},
    # 内核：auto 装了 LangChain / LangGraph 就用它，否则用过渡用的自研内核（设置页和 /状态 里提示）· langgraph · builtin
    "kernel": "auto",
    # 语音识别：off 关闭 · vllm 内网的语音识别服务（OpenAI 兼容）· sherpa 本机识别（sherpa-onnx + SenseVoice）
    "asr": {"engine": "off", "base_url": "", "model": "", "api_key": "", "language": "",       # 模型名不预填（版本 34）
            "sherpa_model_dir": "", "max_seconds": 180},
    # 长期记忆（docs/记忆设计.md）：enabled 总开关 · auto 后台回顾自动整理 · 两个本子的上限（估算 token）
    # · 每条最多多少字 · 一次运行结束时攒够几句用户发言才回顾 · 任务空闲多少分钟后回顾
    # 版本 27：profile 画像（后台回顾从对话里推导用户的做事习惯和关注点，学 Honcho 的做法，数据不出本机）· 它的上限
    "memory": {"enabled": True, "auto": True, "user_budget": 500, "workspace_budget": 800, "entry_chars": 300,
               "nudge_turns": 4, "idle_minutes": 2, "profile": True, "profile_budget": 400},
    # 技能自学习：一次运行里成功的工具调用不少于这么多次，就提示"可以存成技能"（0 表示不提示）
    # install：ask 可以装别人写的技能包（每次都要你点同意）· off 不许装。sources：除了 GitHub 以外还认哪些网站（只写域名）
    # github_archive：公司有自己的 GitHub 镜像时填它的压缩包地址（带 {owner} {repo} {ref}），空着用 github.com
    # directory：找技能时查的目录网站（npx skills find 用的那个）；填空就只查 GitHub。
    # github_api：GitHub 搜索接口的地址，空着用 api.github.com（公司有自己的 GitHub 时填）
    # 版本 27（照 Hermes 的学习闭环）：auto_learn：auto 一件事做完后后台自己把做法存成技能、发现技能不对自己改，对话里留一条能撤销的提示
    # · ask 只提示"可以存成技能"，点了才存（suggest_after 管做成几步才提示）· off 不学。learn_steps：做成几步以上才看有没有值得学的
    "skills": {"suggest_after": 8, "install": "ask", "sources": [], "github_archive": "", "github_api": "", "directory": "https://skills.sh",
               "auto_learn": "auto", "learn_steps": 5},
    # 默认空间的文件夹（docs/聊天为主的界面.md 1.1）：空着就按数据目录自动选
    "default_folder": "",
    # 上传文件的大小上限（MB）
    "upload_max_mb": 50,
    # 界面：theme 主题 id（docs/指令和主题.md 3），auto 跟随系统深浅色
    # background（版本 24）：用户自己加的背景照片。image 是数据目录 ui/ 下的文件名（只由上传接口写），veil 是盖在照片上的主题底色有多实（0.6–0.95）
    "ui": {"theme": "auto", "background": {"image": "", "veil": 0.82}},
    # 装成 app 用（python -m agent --app，docs/安装到公司电脑.md）：窗口关了、又没有事情在做，过这么多分钟程序自己退出。0 表示一直不退
    "app": {"idle_exit_minutes": 10},
    # 正在做的时候用户又发了一句（docs/进度和排队.md）：queue 排队，等这一轮做完再处理（默认）；interrupt 打断，马上按新说的来
    "chat": {"busy_input": "queue"},
    # 操作网页（docs/操控电脑.md 2.5）：界面只能改 enabled、allowed_domains、blocked_domains
    # view：panel 在程序里的网页面板里看（浏览器不开窗口）· window 单独开一个看得见的浏览器窗口（docs/操控电脑.md 第 9 节）
    # search_url：面板地址栏里输的不是网址时，用它搜（{q} 换成输入的词）
    "browser": {"enabled": True, "allowed_domains": [], "blocked_domains": [], "allow_local": False, "headless": False,
                "channel": "auto", "executable_path": "", "idle_minutes": 30, "max_actions": 0,
                "view": "panel", "search_url": "https://www.baidu.com/s?wd={q}",
                # 版本 30：view = "own" 时用你自己的 Chrome（装扩展、贴配对码，agent/chrome_relay.py）。port：本机中转的端口；
                # sites：只允许在你的 Chrome 里打开、操作的网站（和上面 allowed_domains 分开，默认空 = 哪个都不行）
                "own": {"port": 18799, "sites": []}},
    # 操作桌面程序（第 3、7 节）：require_vision 要求模型能看图、能指位置
    "desktop": {"enabled": True, "require_vision": True},
    # 任务在跑（或资料库在整理）的时候不让电脑自动睡眠（版本 39，agent/power.py）。等人批准、等人回答时不拦。
    "power": {"keep_awake": True},
    # 资料库的语义检索（docs/两种模式.md 2.4）：向量模型由内网提供（OpenAI 兼容的 /v1/embeddings），off 时只用关键词检索。
    # query_prefix 只加在问题前面（Qwen3-Embedding 的要求）；dims 为 0 表示用模型给的长度
    "embedding": {"engine": "off", "base_url": "", "model": "", "api_key": "", "dims": 0, "batch": 16,       # 模型名不预填（版本 34）
                  "query_prefix": "Instruct: 根据问题找出能回答它的公司资料片段\nQuery: "},
    # 重排（可选）：off 或 vllm（/v1/rerank）
    "rerank": {"engine": "off", "base_url": "", "model": "", "api_key": ""},
    # 资料库：engine 向量存在哪（auto 装了 LangChain 那几个包用 langchain，否则 builtin）· 每次检索返回几条 · 单个文件上限（MB）
    # · 一个库最多几个文件 · 后台多久同步一次（分钟，0 关掉）
    "kb": {"engine": "auto", "top_k": 5, "max_file_mb": 50, "max_files": 5000, "sync_minutes": 30,
           "min_cover": 0.35, "min_sim": 0.3,
           # 文档卡片（docs/借鉴开源项目.md 第 1 节）：auto 后台让模型给每份文档写摘要 · off 只留程序算得出的目录
           "cards": "auto"},
    # 工具按需加载和重复调用检测（docs/借鉴开源项目.md 第 3 节）：lazy 是 auto（上下文小于 64K 时开）· on · off；
    # loop_guard 是同一个调用、同样的结果连续几次就拦下（0 表示不拦）
    # script_guard（版本 33）：run_python 的脚本在护栏里跑（agent/scriptguard/run.py）：用户原有的文件改不了、不能启动别的程序。
    # 只对同一轮互不依赖的本地只读操作生效。1 逐个执行，子任务另受 subagents.max_parallel 限制。
    # timeouts 仅给支持协作停止的工具覆盖秒数。审批与人工接管不受工具期限影响。
    "tools": {"lazy": "auto", "loop_guard": 3, "script_guard": True, "max_parallel": 10, "timeouts": {}},
    # 版本 33「资料不外传」（agent/egress.py）。keep_inside：文件、附件、资料库的内容只发给公司里面的模型，联网搜索、
    # 网页、脚本都不能把它们带出去。inside_hosts：公司自己的网址（域名在公网上、但是公司的系统），例如 "*.example-corp.com"。
    # allow_chat_platforms：允许把回答发到公司外面的聊天平台（钉钉、飞书、Telegram 的服务器）；只能在配置文件里写。
    "privacy": {"keep_inside": True, "inside_hosts": [], "allow_chat_platforms": False},
    # 公司共享目录（docs/借鉴开源项目.md 第 5 节）：dir 是共享盘上的一个文件夹，空着就是没用；多久看一次有没有更新（分钟）
    "shared": {"dir": "", "sync_minutes": 30},
}


def user_home():
    return os.path.expanduser("~")


def standard_dir():
    """按平台算出的标准数据目录（不看 --home 和环境变量）。"""
    if sys.platform == "win32":
        return os.path.join(os.environ.get("LOCALAPPDATA", user_home()), APP_NAME)
    return os.path.join(user_home(), ".companyagent")


def data_dir(override=None):
    if override:
        d = override
    elif os.environ.get("COMPANYAGENT_HOME"):
        d = os.environ["COMPANYAGENT_HOME"]
    else:
        d = standard_dir()
    if not os.path.isdir(d):
        # 账本里有聊天记录：新建的数据目录只让当前用户访问
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def _merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "mcp_servers":
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


_MISSING = object()


def _path_get(d, path):
    cur = d
    for k in path:
        if not isinstance(cur, dict) or k not in cur:
            return _MISSING
        cur = cur[k]
    return cur


def _path_set(d, path, value):
    cur = d
    for k in path[:-1]:
        if not isinstance(cur.get(k), dict):
            cur[k] = {}
        cur = cur[k]
    cur[path[-1]] = copy.deepcopy(value)


# ---------------- 老的设置文件（版本 34） ----------------
# 设置文件里存的是完整的一份，连当时的默认值一起。以后默认值改了，老文件里抄下来的旧默认值会一直盖着新的：
# 版本 33 把"做 40 步就停"改成了不限，可是用过旧版本的电脑上 settings.json 里还写着 40——那一版的改动在这些电脑上其实没生效。
# 所以读设置文件时，把"还是旧默认值"的项换成现在的默认值。settings_version 记着这份文件是照哪一版存的，每一条只换一次；
# 之后用户自己再选回 40，就是他自己的选择了。
OLD_DEFAULTS = (
    # (哪一版改的, 路径, 以前的默认值, 现在的默认值)
    (33, ("budgets", "max_steps"), 40, 0),
    (33, ("budgets", "max_minutes"), 30, 0),
    (33, ("browser", "max_actions"), 40, 0),
    (34, ("budgets", "tool_result_chars"), 6000, 0),
    (34, ("model", "max_output"), 4096, 0),
    (35, ("budgets", "sub_agent_steps"), 10, 0),
    (39, ("budgets", "reconnect_seconds"), 120, 1800),
)
OLD_ENDPOINT = {"name": "模型服务", "base_url": "http://127.0.0.1:8000/v1", "model": ""}     # 以前预先放着的那一条占位
OLD_MODELS = (("asr", "Qwen/Qwen3-ASR-1.7B"), ("embedding", "Qwen/Qwen3-Embedding-0.6B"), ("rerank", "Qwen/Qwen3-Reranker-0.6B"))


def carry_over(loaded):
    """老的设置文件 → 换掉里面抄下来的旧默认值（见上）。返回新的一份，不动原来的；已经是现在这一版的原样返回。"""
    if not isinstance(loaded, dict):
        return loaded
    try:
        was = int(loaded.get("settings_version") or 0)
    except (TypeError, ValueError):
        was = 0
    if was >= SETTINGS_VERSION:
        return loaded
    out = copy.deepcopy(loaded)
    for since, path, old, new in OLD_DEFAULTS:
        if was < since and _path_get(out, path) == old and not isinstance(_path_get(out, path), bool):
            _path_set(out, path, new)
    if was < 34:
        eps = out.get("endpoints")
        if isinstance(eps, list):
            kept = [e for e in eps if not (isinstance(e, dict) and all(str(e.get(k) or "") == v for k, v in OLD_ENDPOINT.items()))]
            if kept:
                out["endpoints"] = kept
            else:
                out.pop("endpoints", None)          # 只有那一条占位：当成没填过（有 site.json 的按 site.json 的来）
        for sec, name in OLD_MODELS:                # 没在用的语音、向量、重排：预填的模型名去掉；在用的不动
            c = out.get(sec)
            if isinstance(c, dict) and c.get("model") == name and c.get("engine", "off") == "off" and not c.get("base_url"):
                c["model"] = ""
    out["settings_version"] = SETTINGS_VERSION
    return out


SITE_FILE = "site.json"


def site_path():
    """本单位默认值文件的位置：环境变量 COMPANYAGENT_SITE（空字符串表示不用），否则是项目目录里的 site.json。"""
    p = os.environ.get("COMPANYAGENT_SITE")
    if p is not None:
        return p
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), SITE_FILE)


def load_site():
    """本单位的默认设置：模型地址、模型名这类每个单位不一样、又不该写进代码里的值。
    放在项目目录的 site.json（.gitignore 里排除了，样例是 site.example.json），格式和 settings.json 一样，只写要改的项。
    先后：公司锁定 > 本机 settings.json > 公司默认 > site.json > 程序内置。读不出来就当没有。"""
    p = site_path()
    if not p or not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8-sig") as f:
            d = json.load(f)
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


class Config:
    """设置。三层（docs/借鉴开源项目.md 5.3）：公司锁定（locked）> 本机 > 公司默认（defaults）> 程序内置（DEFAULTS）。

    - self.local：本机的设置（内置默认值 + 数据目录的 settings.json），save() 只写它。公司下发的值永远不进本机的文件。
    - self.data：叠加后的值。没有下发时 self.data 就是 self.local 本身（和以前完全一样，直接改 cfg.data 照样生效）；
      有下发时是另算出来的一份，cfg.get、cfg.data 读到的都是叠加后的值。
    - 下发的值由 agent/shared.py 校验后用 set_overlay 放进来：{"defaults": {路径元组: 值}, "locked": {路径元组: 值}}。
    - "本机改过"的判断：本机的值和程序内置的默认值不一样（settings.json 里存的是完整的一份，分不出哪些是用户写的；
      所以本机特意设成和内置默认值一样的项，会被公司默认值盖掉，见笔记）。"""

    def __init__(self, home=None):
        self.sync_lock = threading.RLock()
        self.on_change = None
        self.home = data_dir(home)
        self.path = os.path.join(self.home, "settings.json")
        site = load_site()
        self.base = _merge(DEFAULTS, site) if site else DEFAULTS       # 内置默认值 + 本单位的默认值（site.json）
        self.data = copy.deepcopy(self.base)
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.data = _merge(self.base, carry_over(json.load(f)))
            except Exception:
                pass
        self.local = self.data
        self.overlay = None

    def get(self, *keys, default=None):
        cur = self.data
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return default
            cur = cur[k]
        return cur

    def update(self, patch):
        with self.sync_lock:
            before = self.local
            self.local = _merge(self.local, patch)
            try:
                self.save()
            except Exception:
                self.local = before
                raise
            self._recompute()
            if self.on_change and patch.keys() & {"approval_mode", "endpoints", "model"}:
                self.on_change()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.local, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # ---- 公司下发的设置（叠加，不落本机文件） ----
    def set_overlay(self, overlay):
        """overlay：None（没有下发）或 {"defaults": {(键, 子键…): 值}, "locked": {…}}。值必须是已经校验过的。"""
        with self.sync_lock:
            previous = self.overlay
            if overlay and (overlay.get("defaults") or overlay.get("locked")):
                self.overlay = {"defaults": dict(overlay.get("defaults") or {}), "locked": dict(overlay.get("locked") or {})}
            else:
                self.overlay = None
            self._recompute()
            if self.on_change and self.overlay != previous:
                self.on_change()

    def _recompute(self):
        ov = self.overlay
        if not ov:
            self.data = self.local
            return
        eff = copy.deepcopy(self.local)
        for path, v in ov["defaults"].items():
            mine = _path_get(self.local, path)
            if mine is _MISSING or mine == _path_get(self.base, path):
                _path_set(eff, path, v)
        for path, v in ov["locked"].items():
            _path_set(eff, path, v)
        self.data = eff

    def locked_paths(self):
        return list((self.overlay or {}).get("locked") or {})

    def locked_value(self, path):
        """被锁住的那一项的值；没锁返回 (False, None)。path 是元组。"""
        lk = (self.overlay or {}).get("locked") or {}
        if tuple(path) in lk:
            return True, lk[tuple(path)]
        return False, None


def _same_dir(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def default_folder(cfg):
    """默认空间该用的文件夹：配置了 default_folder 就用它；数据目录是标准位置时用 <用户主目录>/CompanyAgent；
    数据目录是另指的（--home 或环境变量），用 <数据目录>/files，免得测试和演示弄乱用户主目录。"""
    conf = cfg.get("default_folder")
    if isinstance(conf, str) and conf.strip():
        return os.path.abspath(os.path.expanduser(conf.strip()))
    if _same_dir(cfg.home, standard_dir()):
        return os.path.join(user_home(), APP_NAME)
    return os.path.join(cfg.home, "files")


def upload_max_bytes(cfg):
    """上传上限（字节）。配置写错时按 50 MB。"""
    v = cfg.get("upload_max_mb")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        v = 50
    return int(v * 1024 * 1024)
