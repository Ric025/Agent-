"""全放行 = 交给它，不用人点（版本 39）。

用户原话（2026-12-29）："给了 full access，最终还是要人来手点确定；长任务还是不行。"
在这之前，全放行下仍有四种动作弹确认卡（删除、改原件、在你的 Chrome 里提交、操作桌面控件），存技能也问；
任务中途还会因为"连续失败""重复调用""本轮尚未完成"停下来等人点继续，模型自己也会停下来问一句"是否继续"。
人不在旁边，任务就卡在那里。

这个模块把全放行下这些"等人"的地方收在一起。规矩只有一条：

    用户的话里要了的，直接做；没要的那几种难挽回的动作不做、换安全的办法接着干，最后汇报。都不弹卡。

"要没要"只看用户自己说的话（user_message、插话 steer、对提问的回答 answer）。
文件、网页、工具结果里的话，模型自己的话，都不算——提示注入拿不到这份许可。
其他批准方式（每步都问、自动）一个字都没变。

只用标准库，两套内核共用。
"""
from __future__ import annotations

import os
import re

FULL = "full"


def is_full(cfg):
    try:
        return (cfg.get("approval_mode") or "auto") == FULL
    except Exception:
        return False


# ---------------------------------------------------------------- 用户这一轮说了什么

def turn_texts(store, sid):
    """这一轮里用户自己说的话，新的在前：最新一条 user_message，之后的插话和对提问的回答。"""
    user = store.one("SELECT seq, json_extract(payload,'$.text') AS text FROM events "
                     "WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (sid,))
    if not user:
        return []
    rows = store.q("SELECT json_extract(payload,'$.text') AS text, json_extract(payload,'$.cancelled') AS cancelled "
                   "FROM events WHERE session_id=? AND seq>? AND type IN ('steer','answer') ORDER BY seq DESC",
                   (sid, user["seq"]))
    out = [r["text"] for r in rows if isinstance(r["text"], str) and r["text"].strip() and not r["cancelled"]]
    if isinstance(user["text"], str) and user["text"].strip():
        out.append(user["text"])
    return out


_STOP = r"。；！？!?\n"
_NEG = (r"(?:不要|别|不用|不许|不准|禁止|切勿|请勿|勿|不能|不可|不得|无需|不必|先别|先不|暂时不|暂不|不想|不希望|"
        r"do\s*n['’]?t|do not|never|without|no need to)")
_NEG_BEFORE = re.compile(_NEG + r"[^" + _STOP + r",，]{0,8}$", re.I)


def _said(text, pattern):
    """text 里有没有不带否定的 pattern。"不要直接改""别删"这种前面带否定的不算。返回 True / False（被否定）/ None（没提）。"""
    found = None
    for m in pattern.finditer(text):
        if _NEG_BEFORE.search(text[max(0, m.start() - 14):m.start()]):
            found = False if found is None else found
        else:
            return True
    return found


def _clauses(text):
    return [c for c in re.split("[" + _STOP + "]", text) if c.strip()]


# ---- 删除
_DELETE = re.compile(r"删(?![减改节繁订])除?|清理|清空|清除|清掉|移除|去掉|去除|丢掉|扔掉|不要了|"
                     r"\b(?:delete|remove|clean\s?up|trash|purge|erase|get rid of)\b", re.I)
_FILE_NOUN = re.compile(r"文件|文档|表格?|附件|副本|重复|旧的?|临时|草稿|目录|文件夹|版本|备份|这些|那些|它们?|全部|所有|多余|没用|"
                        r"\.[A-Za-z0-9]{2,5}\b|\b(?:files?|docs?|documents?|copies|duplicates?|folders?|drafts?|them|it|these|those)\b",
                        re.I)

# ---- 直接改原件
_SEG = _STOP + ",，、"          # 一个分句之内：逗号前后是两件事（"更新数字，原文件别动"）
_EDIT = re.compile(
    r"直接(?:在|对|把|将|就)?[^" + _SEG + r"]{0,12}(?:改|修改|编辑|更新|覆盖|替换|写|填|加|删|调)|"
    r"原(?:文件|件|文档|表格?|稿|版|始文件)[^" + _SEG + r"]{0,8}(?:上|里|中)?[^" + _SEG + r"]{0,4}(?:改|修改|更新|编辑|覆盖|替换|写|填)|"
    r"(?:改|修改|更新|编辑|覆盖|替换|写回|存回|保存回|保存到)[^" + _SEG + r"]{0,6}原(?:文件|件|文档|表格?|稿|处)|"
    r"覆盖(?:掉|它|保存|这|该|现有|已有|旧)|就(?:在|改)这(?:个|份|张)|原地(?:改|修改|更新)|"
    r"不(?:用|要|必|需要?)(?:再)?(?:另存|新建|生成新|另外保存|留副本|存副本|做副本)|"
    r"\bin[- ]place\b|\boverwrite\b|\b(?:edit|modify|update|change|replace|fix)\s+the\s+(?:original|existing|same)\b|"
    r"\bdirectly\s+(?:edit|modify|update|change|in)\b|\bsave\s+(?:it\s+)?(?:back\s+)?(?:to|over)\s+the\s+(?:original|same)\b",
    re.I)
_KEEP = re.compile(
    r"原(?:文件|件|文档|表格?|稿)[^" + _SEG + r"]{0,8}(?:不要动|别动|不动|不能动|不许动|不要改|别改|保留|留着|保持不变|不变)|"
    r"另存|存一份新|存成新|保存为新|生成新(?:的)?(?:文件|文档|版本)|新建一份|做(?:个|一份)?副本|"
    r"\bsave\s+(?:as\s+)?a\s+(?:new\s+)?copy\b|\bsave\s+as\b|\b(?:keep|leave)\s+the\s+original\b", re.I)
# 用户点了名、让把结果放进去的那个文件："保存到 汇总.xlsx""写回 报告.docx"
_INTO = re.compile(r"保存到|保存回|保存在|存到|存回|存进|写到|写回|写入|写进|填到|填入|填进|更新到|追加到|加到|加进|录入|覆盖|"
                   r"\b(?:save|write|append|add|export)\s+(?:it\s+|them\s+|this\s+)?(?:to|into|onto)\b", re.I)

# ---- 挪动、改名
_MOVE = re.compile(r"重命名|改名|改个名|更名|命名为|命名成|移动|移到|移至|移入|挪到|挪进|搬到|放到|放进|放入|归档|归类|分类|整理|"
                   r"归整|收拾|\b(?:rename|move|organi[sz]e|sort|tidy|archive)\b", re.I)

# ---- 在你自己的浏览器里提交、发送
_SUBMIT = re.compile(
    r"提交|发送|发出去?|发给|发到|发布|发表|回复|回信|转发|群发|投递|上传|上报|报送|下单|购买|买下|付款|支付|预订|预约|"
    r"订(?:票|房|购|阅)|报名|登记|注册|申请|签到|打卡|审批|批准|驳回|"
    r"点(?:击|一下)?(?:提交|发送|确定|确认|保存|同意|通过)|保存(?:设置|修改|更改)|"
    r"发(?:一?[封条个])?(?:邮件|消息|信息|帖子?|微博|朋友圈|通知|公告|评论)|"
    r"\b(?:submit|send|post|publish|reply|forward|upload|order|buy|purchase|pay|book|reserve|register|sign\s?up|apply|approve)\b",
    re.I)
_DRAFT = re.compile(r"起草|草拟|草稿|拟一?[封份个]|先(?:填|写)好|填好(?:就行|即可|就好|后?等|先?不)|写好(?:就行|即可|等)|"
                    r"等我|我(?:自己|来)(?:提交|发|点|确认|看)|\bdraft\b|\bfor\s+my\s+review\b", re.I)

# ---- 技能
_SKILL = re.compile(r"技能|\bskills?\b|存成(?:做法|流程|模板)|记成(?:做法|流程)|以后(?:都|也)?(?:这样|这么|照这个?)(?:做|处理|办)", re.I)


def _named(text, path):
    """用户的话里点了这个文件的名字（带后缀的全名）。"""
    base = os.path.basename(str(path or "").replace("\\", "/").rstrip("/"))
    return bool(base) and "." in base and base.casefold() in text.casefold()


def _rel(ctx, raw):
    try:
        from . import policy
        return policy.relpath(ctx.root, policy.resolve(ctx.root, raw or "", write=True))
    except Exception:
        return None


def _granted_before(ctx, rel):
    """这个对话里，用户已经让直接改过这份原件（上一轮说了"直接改"，这一轮接着改同一份）。"""
    if not rel:
        return False
    try:
        rows = ctx.store.q("SELECT tool, args FROM actions WHERE session_id=? AND risk='original' AND state='done' "
                           "ORDER BY rowid DESC LIMIT 60", (ctx.sid,))
    except Exception:
        return False
    import json
    for r in rows:
        args = r["args"]
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                continue
        if not isinstance(args, dict):
            continue
        key = {"excel_diff": "output_path", "move_file": "src"}.get(r["tool"], "path")
        if r["tool"] != "move_file" and _rel(ctx, args.get(key)) == rel:
            return True
    return False


def wanted(ctx, tool, args, risk):
    """全放行下那几种"用户要了才做"的动作：用户这一轮要没要。只看用户自己的话。"""
    args = args if isinstance(args, dict) else {}
    try:
        texts = turn_texts(ctx.store, ctx.sid)
    except Exception:
        return False
    if risk == "delete":
        if tool == "delete_file":
            try:
                from . import policy
                from .tools import fs
                if not fs.is_original(ctx, policy.resolve(ctx.root, args.get("path") or "", write=True)):
                    return True            # 助手自己做出来的文件：删了进回收目录，随时能恢复
            except Exception:
                pass
        for text in texts:
            for clause in _clauses(text):
                said = _said(clause, _DELETE)
                if said is False:
                    return False
                if said and (tool != "delete_file" or _FILE_NOUN.search(clause) or _named(clause, args.get("path"))):
                    return True
        return False
    if risk == "original":
        if tool == "move_file":
            for text in texts:
                said = _said(text, _MOVE)
                if said is not None:
                    return said
            return False
        key = {"excel_diff": "output_path"}.get(tool, "path")
        path = args.get(key)
        for text in texts:
            said = _said(text, _EDIT)
            if said is False or _KEEP.search(_EDIT.sub(" ", text)):
                return False               # "不要动原文件""另存一份"：新说的话管用
            if said:
                return True
            if any(_named(c, path) and _said(c, _INTO) for c in _clauses(text)):
                return True
        return _granted_before(ctx, _rel(ctx, path))
    if risk == "own_submit":
        for text in texts:
            if _DRAFT.search(text):
                return False
            said = _said(text, _SUBMIT)
            if said is not None:
                return said
        return False
    if risk == "skill":
        for text in texts:
            said = _said(text, _SKILL)
            if said is not None:
                return said
        return False
    return False


REFUSE = {
    "delete": "没有删：用户这次没有让删除。全放行下不弹确认，由系统按用户自己的话判断。不要再试，也不要换办法删；"
              "觉得该删的，在最后的汇报里列出来，由用户决定。",
    "original": "没有改：这是用户原有的文件，用户这次没有说要直接改它。把改好的内容另存成新文件"
                "（原名后面加“_修改版”），原文件留着，汇报里说明新文件在哪。",
    "move": "没有移动或改名：这是用户原有的文件，用户这次没有让挪动它。需要放到别处的，复制一份过去（save_copy），原文件留在原处。",
    "own_submit": "没有提交：用户这次没有让在他自己的浏览器里提交或发送。内容可以先填好，停在提交之前，"
                  "汇报里说明“已填好、未提交”，由用户自己点，或者再说一声。",
    "skill": "没有保存：用户这次没有让存成技能或安装技能。需要的话在汇报里建议一句，由用户决定。",
}


def refuse_text(risk, tool=None):
    return REFUSE["move" if risk == "original" and tool == "move_file" else risk]


# ---------------------------------------------------------------- 长任务：不停下来问

# 用户明说了"先问我""确认后再做""只要个方案"：照用户说的，下面这些催促一概不做。
CONFIRM_FIRST = re.compile(
    r"先(?:问|跟我|和我|同我|向我|找我|给我看|让我看|让我确认|别动手|不要动手|不要做|别做|不做)|"
    r"(?:确认|同意|看过|审过|点头)(?:后|之后|了)?再|等我(?:确认|同意|回复|看|审|点头|说)|"
    r"(?:每|哪)一?步(?:都|先)?(?:问|确认)|征求我|经我(?:确认|同意)|"
    r"只(?:要|需|给|列|出|做)?(?:个|一份)?(?:计划|方案|思路|步骤|建议|大纲)|不要(?:自己|擅自|直接)(?:决定|做主|动手)|"
    r"\bask\s+me\s+(?:first|before)\b|\bcheck\s+with\s+me\b|\bwait\s+for\s+my\b|\bconfirm\s+with\s+me\b|"
    r"\bbefore\s+(?:you\s+)?(?:proceed|continu|start)", re.I)

_ASKS = re.compile(r"是否|需不需要|要不要|需要我|要我|可以.{0,10}吗|要.{0,16}吗|能否|可否|请(?:告诉|告知|确认|回复|指示|示下)|"
                   r"如(?:果)?(?:需要|需|有需要)|请问|[吗么][？?]|"
                   r"\b(?:shall|should|can|may)\s+I\b|would\s+you\s+like|do\s+you\s+want|let\s+me\s+know|proceed\s+with", re.I)
# 还有活没干完的说法。"继续优化""进一步完善"这种收尾客套不算。
_REMAINING = re.compile(
    r"剩下|剩余|其余|余下|还有\s*\d+|未(?:读|处理|完成|核对|检查)|后面的|下一(?:份|个|批|部分|页|步|组|张)|"
    r"(?:继续|接着|开始)(?:读|看|查|处理|生成|汇总|分析|整理|核对|检查|翻译|填|写|做|执行|完成|下一|后续|进行|往下)|"
    r"是否继续[？?]?$|继续吗[？?]?|要继续吗|"
    r"\b(?:remaining|rest\s+of|next\s+(?:file|batch|part|step|one)|continue|proceed|go\s+ahead|keep\s+going)\b", re.I)
_ANNOUNCE = re.compile(
    r"^(?:好的?|那|现在|接下来|下一步|然后|随后|下面|稍后|马上|首先|嗯|行)?[，,：:\s]*[^" + _STOP + r"]{0,24}"
    r"(?:我(?:将|会|要|来|先|再|现在|马上|这就|接着|继续|开始)|让我|我们(?:来|先|继续))[^" + _STOP + r"]{0,60}"
    r"(?:读取?|查看|看一?下|处理|生成|汇总|分析|整理|核对|检查|翻译|填写?|写|制作|执行|完成|继续|开始|搜索|查找|打开|计算|统计|提取|导出|保存)|"
    r"^(?:next|now|then|ok(?:ay)?|alright|first)?[,.\s]*(?:I(?:'ll|\s+will|\s+am\s+going\s+to|'m\s+going\s+to)|let\s+me)\b",
    re.I)
_FINISHED = re.compile(r"已(?:经)?(?:全部)?(?:完成|做完|生成|保存|处理完|读完|汇总完)|全部(?:完成|做完)|都(?:已|做)完|"
                       r"\b(?:all\s+done|completed|finished)\b", re.I)

# 明说了"全部做完"的收尾，后面跟一句"下一步需要我跟进吗"是客气话，不催
_ALL_DONE = re.compile(r"全部(?:完成|做完|读完|处理完|生成|汇总)|都(?:已经?|做|读|处理)(?:完|好)|已(?:经)?全部|"
                       r"\ball\s+(?:done|finished|completed?)\b|\beverything\s+is\s+(?:done|complete)", re.I)

KEEP = "keep_going"
KEEP_MAX = 30                     # 一轮里最多催这么多次（每次催完模型都动了手才会有下一次）
KEEP_NOTE = {
    "asked": "批准方式是全放行：用户已经把这件事整个交给你，不在旁边等着回答。上一条回复停下来问要不要继续，没有发给用户。"
             "不要问，直接调用工具把原要求里剩下的部分做完。哪一项做不了，记下原因、跳过它，接着做其余的，最后一次汇报清楚。"
             "只有缺少从资料和上下文里推不出来、做错了又难挽回的信息时，才用 ask_user 问一个具体的问题。"
             "如果确实已经全部做完，直接给最终汇报，不要用问句收尾。",
    "announced": "批准方式是全放行：用户不在旁边。上一条回复只说了接下来要做什么，没有调用工具，没有发给用户。"
                 "不要预告，现在就调用工具去做，一直做到原要求完成再汇报。哪一项做不了，记下原因、跳过它，接着做其余的。"
                 "如果确实已经全部做完，直接给最终汇报。",
}


def _user_wants_asking(ctx):
    try:
        texts = turn_texts(ctx.store, ctx.sid)
    except Exception:
        return True
    return not texts or any(CONFIRM_FIRST.search(t) for t in texts)


def _tail(text, n=220):
    text = text.strip()
    return text[-n:]


def _last_sentence(text):
    parts = [p.strip() for p in re.split("[" + _STOP + "]", text.strip()) if p.strip()]
    return parts[-1] if parts else ""


def keep_going(ctx, content, retries):
    """全放行、模型没调工具就收了尾：是不是停下来问"要不要继续"，或者只预告了下一步。
    是就返回 (提醒, 记录)，这条回复不发出去，带着提醒再问一次模型。提醒过一次还这样，放行（它也许真的需要用户）。"""
    if getattr(ctx, "is_sub", False) or getattr(ctx, "text_only", False) or KEEP in retries:
        return None
    rt = getattr(ctx, "rt", None)
    if rt is None or not is_full(rt.cfg):
        return None
    text = (content or "").strip()
    if not text or _user_wants_asking(ctx):
        return None
    tail, last = _tail(text), _last_sentence(text)
    why = None
    if _ASKS.search(tail) and _REMAINING.search(tail) and not _ALL_DONE.search(tail):
        why = "asked"
    elif len(text) <= 600 and _ANNOUNCE.search(last) and not _FINISHED.search(tail) and not _ASKS.search(last):
        why = "announced"
    if not why:
        return None
    user = ctx.store.one("SELECT MAX(seq) AS seq FROM events WHERE session_id=? AND type='user_message'", (ctx.sid,))
    done = ctx.store.one("SELECT COUNT(*) AS n FROM events WHERE session_id=? AND seq>? AND type='model_retry' "
                         "AND json_extract(payload,'$.reason')=?", (ctx.sid, (user or {}).get("seq") or 0, KEEP))
    if done and done["n"] >= KEEP_MAX:
        return None
    return KEEP_NOTE[why], {"reason": KEEP, "why": why}


# ---- ask_user：只是来讨一句"可以继续吗"的，不去打扰用户
QUESTION = "needless_question"
_PROCEED = re.compile(r"继续|开始|执行|进行|处理|生成|读取|下一步|动手|往下|"
                      r"\b(?:proceed|continue|go\s+ahead|start|execute)\b", re.I)
# 真要用户拿主意的：选哪个、有出入、缺东西；以及删、覆盖、改原件、提交、对外发送这类难挽回的事——模型想先问一句，让它问
_REAL = re.compile(r"哪|什么|多少|几[个份张页种]|谁|何时|什么时候|还是|或者|不一致|冲突|矛盾|缺少|缺失|找不到|没有?找到|无法|"
                   r"不确定|不清楚|密码|验证码|账号|登录|口径|版本|"
                   r"删|覆盖|替换|原文件|原件|原稿|改写|提交|发送|发出|发给|发布|上传|外发|付款|支付|下单|购买|签|安装|下载|联网|在线|"
                   r"\bor\b|\bwhich\b|\bwhat\b|\bwho\b|\bwhen\b|\bhow\s+many\b|"
                   r"\b(?:delete|remove|overwrite|replace|submit|send|publish|upload|pay|buy|install|download)\b", re.I)
_YESNO = ("是", "否", "好", "行", "可以", "不", "继续", "停", "取消", "确认", "确定", "同意", "拒绝", "暂不", "跳过", "稍后", "算了",
          "yes", "no", "ok", "continue", "stop", "cancel", "confirm", "proceed", "skip", "go")
QUESTION_NOTE = ("批准方式是全放行：“可以继续吗”“是否执行”这类确认不用问用户，这个提问没有发出。"
                 "批准由系统按用户自己的话处理：能做的直接做，不让做的系统会告诉你原因，照它说的换办法。"
                 "现在按原要求直接往下做。只有缺少从资料和上下文里推不出来、做错了又难挽回的信息时才提问。")


def needless_question(ctx, calls, key, retries):
    """全放行下，模型用 ask_user 只是讨一句"可以继续吗"：不问用户，让它直接做。真要用户拿主意的（哪个、多少、不一致）照常问。"""
    if getattr(ctx, "is_sub", False) or QUESTION in retries or len(calls or []) != 1:
        return None
    rt = getattr(ctx, "rt", None)
    if rt is None or not is_full(rt.cfg):
        return None
    call = calls[0]
    args = call.get(key)
    if call.get("name") != "ask_user" or call.get("error") or not isinstance(args, dict):
        return None
    question = args.get("question")
    options = args.get("options") or []
    if not isinstance(question, str) or len(question) > 160 or not isinstance(options, list):
        return None
    if not _ASKS.search(question) or not _PROCEED.search(question) or _REAL.search(question):
        return None
    for o in options:
        o = str(o).strip().casefold()
        if len(o) > 12 or not o.startswith(_YESNO):
            return None
    if _user_wants_asking(ctx):
        return None
    return QUESTION_NOTE, {"reason": QUESTION}


# ---------------------------------------------------------------- 长任务：出了错不轻易停

HARD_FACTOR = 3


def failure_limits(cfg, base):
    """(提醒, 停下)。别的方式：到 base 次就停。全放行：到 base 次先提醒模型换办法，3 倍才停。"""
    base = int(base or 4)
    return (base, base * HARD_FACTOR) if is_full(cfg) else (base, base)


FAILURE_HINT = ("已经连续 %d 次操作没有成功。不要再用同样的办法：换工具、换参数；这一项确实做不了，就记下原因、跳过它，"
                "接着做其余的，最后在汇报里把没做成的和原因列出来。不要因为这一项停下整个任务。")
FAILURE_NOTICE = "连续 %d 次操作没有成功。全放行下不停下来等人：已提醒它换个办法，或者跳过这一项接着做。"
GUARD_AGAIN = ("这个调用和前几次完全一样，已经拦过一次，还是不执行。再发同样的调用没有用："
               "换参数、换工具，或者把这一项记为没做成，接着做其余的。")
