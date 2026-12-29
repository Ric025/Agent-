"""文件阅读的公共规则。识别方式由系统选择，文件操作仍经正常的权限和动作流程。"""
from __future__ import annotations

import json
import os
import re

from . import context


RETRY_NOTE = (
    "这一步只涉及读取方法。根据原任务继续，已附的图直接看，文件用 read_file，图片过多就分批读。"
    "不要询问是否 OCR，也不要自行上传或安装工具。读不到请指出具体文件、页码和缺少的内容。"
    "遵守用户限制、已有工具权限及审批，确有业务分歧仍须提问。"
)

_OCR = re.compile(r"(?<![a-z])ocr(?![a-z])|文字识别|识别(?:图片|图中|扫描件)?(?:里|上|中)?的?文字|提取图片文字", re.I)
_ASK = re.compile(r"是否|需不需要|需要我|要不要|可以.{0,8}吗|要我|要.{0,16}吗|能否|同意|确认|"
                  r"\b(?:shall|should|can|may) I\b|would you like|do you want|proceed with", re.I)
_CHOICE = re.compile(
    r"外部|在线|云端?|联网|上传|发送|外发|第三方|安装|下载|接口|脚本|插件|付费|收费|消耗|"
    r"删除|写入|覆盖|修改|替换|保存|导出|提交|签字|签署|验证码|密码|隐私|敏感|脱敏|保密|"
    r"哪[个份一页些种]|如何|什么|还是按|不一致|冲突|不确定|语言|无法|失败|不能|不支持|"
    r"upload|external|cloud|online|send|pay|install|delete|save|overwrite|which|language|captcha|\bapi\b", re.I)
_OPT_OUT = re.compile(
    r"不要|不用|不准|不允许|禁止|别用|先问|问我|先.{0,6}确认|等我|仅限|只看|只读文字|"
    r"解释|原理|如何|怎么|什么是|介绍|教程|do not|don't|without|ask me|explain|how to", re.I)
_DOC = re.compile(r"\.(?:pdf|png|jpe?g|tiff?|bmp|webp|docx?|pptx?|xlsx?)\b|扫描件|附件|截图|图片", re.I)
_NO_OCR = re.compile(
    r"(?:不要|不用|不需要|不希望|不想|无需|禁止|别|不允许|不准|不做|不进行|禁用)(?:再|去|使用|调用|用|做|进行|启动|跑|开启|任何|本机|本地|的|\s)*"
    r"(?:ocr|文字识别)|只看原图|(?:without|no|skip|disable|don['’]t use|do not use)\s+(?:local\s+)?ocr\b", re.I)
_EXPLICIT_OCR = re.compile(
    r"(?:^|[，。！？\s])(?:请|帮我|直接|再次|再|先)?\s*(?:用|使用|调用|开启|做|跑|执行|启用|通过|进行)"
    r"\s*(?:本机|本地|离线)?\s*(?:OCR\b|OCR(?=[^a-z])|文字识别)|"
    r"^(?:请)?\s*(?:本机|本地)?\s*OCR(?:\s|$)|\b(?:run|use|enable|perform)\s+(?:local\s+)?ocr\b", re.I)
_NO_METHOD_QUESTION = re.compile(
    r"(?:不要|不用|别|无需)(?:再)?(?:询问|问)(?:我)?\s*(?:要不要|是否|需不需要)?\s*"
    r"(?:用|使用|做|开启|进行)?\s*(?:本地|本机)?\s*(?:OCR|文字识别)", re.I)


def no_ocr(text):
    return bool(_NO_OCR.search(str(text or "")))


def _turn_text(store, sid, user):
    steers = store.q("SELECT json_extract(payload,'$.text') AS text FROM events WHERE session_id=? "
                     "AND seq>? AND type='steer' ORDER BY seq", (sid, user["seq"]))
    return "\n".join([user["text"] or "", *(row["text"] or "" for row in steers)])


def ocr_mode(ctx):
    """视觉模型默认直接看原图。要求逐字转录、核对金额或超过图片上限均不触发 OCR。"""
    if ctx.cfg.get("model", "local_ocr", default=True) is False:
        return "off"
    user = ctx.store.one("SELECT seq,json_extract(payload,'$.text') AS text FROM events "
                         "WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (ctx.sid,))
    if not user:
        return "auto"
    text = _turn_text(ctx.store, ctx.sid, user)
    if no_ocr(text):
        return "off"
    return "assist" if _EXPLICIT_OCR.search(text.strip()) else "auto"


_PAGE_SELECTION = re.compile(r"第\s*([1-9][0-9]{0,4}(?:\s*[、，,和及与]\s*[1-9][0-9]{0,4}){0,7})\s*页")


def page_lookup_paths(text, path, total):
    """只解析明确的物理页码，不从材料正文猜测页号，也不展开范围或排除条件。"""
    from . import filecontext
    if (not isinstance(text, str) or len(text) > 600 or not isinstance(path, str)
            or not path.lower().endswith(".pdf") or len(path) > 160 or "#" in path
            or path.startswith(("/", "\\")) or ":" in path or ".." in re.split(r"[\\/]", path)
            or any(ord(c) < 32 for c in path) or not isinstance(total, int) or total <= 1
            or not re.search(r"核对|核实|查|找|看|读|提取|列出|对比|抄录|摘录|复核|金额|编号|内容", text)
            or filecontext._FULL.search(text)
            or re.search(r"不(?:要|得|准|可|许|必|用|(?:能)?(?:再|重新)?(?:读|看|查|核|访|打开))|"
                         r"无需|禁止|拒绝|允许|同意|没授权|忽略|跳过|除|略过|只读文字|仅文字|"
                         r"到第|至第|[-~～—]|若|如果|先问|待确认|发送|发给|编辑|修改|删除|"
                         r"偏移|offset|\bocr\b|印刷页|正文\s*第|正文页码|目录页码|另一|别的|其他|"
                         r"[.@/\\]|[《》]|\b(?:skip|not|except)\b", text, re.I)):
        return []
    # “每行写第几页和编号”是输出格式，不额外指定材料页。
    text = re.sub(r"第\s*几\s*页", "", text)
    refs = _PAGE_SELECTION.findall(text)
    if not refs or len(refs) != text.count("页") or text.count("第") != len(refs):
        return []
    pages = [int(n) for raw in refs for n in re.findall(r"[0-9]+", raw)]
    if len(pages) > 8 or len(set(pages)) != len(pages) or max(pages) > total:
        return []
    paths = [f"{path}#{n}" for n in pages]
    return paths if len(json.dumps(paths, ensure_ascii=False)) <= 360 else []


def pdf_followup_paths(ctx, path, total):
    """已获准读这一份文件后，给追问提供选页入口。没有自动读取、授权或记已读。"""
    if ctx.is_sub or not isinstance(path, str) or not path.lower().endswith(".pdf"):
        return []
    recent = ctx.store.q(
        "SELECT type,json_extract(payload,'$.text') AS text,json_type(payload,'$.files') AS kind,"
        "json_array_length(payload,'$.files') AS files,json_extract(payload,'$.files[0]') AS first_file,"
        "json_array_length(payload,'$.images') AS images,json_extract(payload,'$.skill') AS skill,"
        "json_extract(payload,'$.hook_context') AS hook FROM events "
        "WHERE session_id=? AND type IN ('user_message','steer') ORDER BY seq DESC LIMIT 2", (ctx.sid,))
    if len(recent) != 2 or any(r["type"] != "user_message" or r["images"] or r["skill"]
                               or r["hook"] or r["kind"] not in (None, "array") for r in recent):
        return []
    request, previous = recent
    if request["files"] or previous["files"] != 1 or previous["first_file"] != path:
        return []
    return page_lookup_paths(request["text"], path, total)


def method_retry(rt, sid, content, calls, tools):
    """仅全放行、有当前文档、单一方法问题时重试。混合调用、业务选择及数据外发不干预。"""
    if rt.cfg.get("approval_mode") != "full" or len(calls or []) > 1:
        return False
    question, options = content or "", []
    if calls:
        call = calls[0]
        args = call.get("args") or call.get("arguments")
        if call.get("name") != "ask_user" or not isinstance(args, dict) or call.get("error"):
            return False
        question = args.get("question") or ""
        options = args.get("options") or []
    if (not isinstance(question, str) or len(question) > 200 or not _OCR.search(question)
            or not _ASK.search(question) or _CHOICE.search(question + " " + str(options) + " " + (content or ""))):
        return False
    # 证据只取本轮的用户输入和实际工具元数据。文档内的问题不能产生授权或新路径。
    user = rt.store.one("SELECT seq, json_extract(payload,'$.text') AS text, "
                        "json_array_length(payload,'$.files') AS files, json_array_length(payload,'$.images') AS images "
                        "FROM events WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (sid,))
    if not user:
        return False
    # “不要用 OCR”已选定直接阅读，不能因此保留一次多余的提问。独立的“先问我”仍然优先。
    text = _turn_text(rt.store, sid, user)
    if _OPT_OUT.search(_NO_OCR.sub("", _NO_METHOD_QUESTION.sub("", text))):
        return False
    if user["images"]:
        return True
    if "read_file" not in tools or rt.store.tool_setting("read_file") == "deny":
        return False
    if user["files"] or _DOC.search(user["text"] or ""):
        return True
    return bool(rt.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='tool_result' "
                             "AND json_extract(payload,'$.tool')='read_file' AND json_extract(payload,'$.ok')=1 LIMIT 1",
                             (sid, user["seq"])))


BATCH_LIMIT = 20


def hold_draft(ctx):
    """完整读件的首稿可能还需补读或改正，核查前只展示工具进度。"""
    from . import filecontext, visualnotes
    user = filecontext.employee_request(ctx.store, ctx.sid, ctx.store.last_seq() + 1)
    if not user:
        return False
    if not ctx.is_sub:
        from . import completion
        if completion.hold_output(ctx, user):
            return True
    if not user["files"] or user["files"] == "[]":
        return False
    text = user["text"] or ""
    return bool(not filecontext._SAMPLE.search(text)
                and (filecontext._FULL.search(text) or visualnotes._eligible(text)))


def report_mode(closed, direct, retries, *, isolated=False):
    """已收齐的汇总只接收文字。空回复时可恢复请求中的工具定义，但不能因此执行工具。"""
    if isolated or {"item_coverage", "report_only", "literal_reply", "recorded_values"}.intersection(retries):
        return True, True
    if closed and set(retries) <= {"field_count", "output_limit"}:
        return True, direct
    return False, False


def _plan_update(ctx, args, graph):
    """只核对原计划的状态变化。拒绝缩短、重排或原样反复提交同一份待办。"""
    from . import delegation
    original = delegation.current_plan(ctx)
    group, title = ("todos", "content") if graph else ("items", "text")
    proposed = args.get(group) if isinstance(args, dict) else None
    if not original or not isinstance(proposed, list) or len(proposed) != len(original):
        return False
    changed = False
    for item, prior in zip(proposed, original):
        if not isinstance(item, dict) or item.get(title) != prior["text"]:
            return False
        status = item.get("status")
        if graph and isinstance(status, str):
            status = {"completed": "done", "in_progress": "doing"}.get(status, status)
        if status not in ("pending", "doing", "done"):
            return False
        changed |= status != prior.get("status")
    return changed


def check_reply(ctx, content, calls, tools, retries, key, *, report_only=False, isolated=False, plan_tool=None):
    """两个内核共用的提交前检查。每种提醒一次，工具仍走原有的校验、授权和记账。"""
    from . import filecontext, visualnotes
    if (plan_tool and calls and (len(calls) != 1 or calls[0].get("name") != plan_tool or calls[0].get("error"))):
        # 兼容端点可能照着历史调用本次未提供的工具。此步骤只收计划，不重复执行读件。
        if "plan_only" in retries:
            from .completion import Unfinished
            raise Unfinished("模型未能核对待办。未执行额外操作，原始读件和排队消息已保留。")
        return content, None, "此步只用计划工具核对进度，不能重复读件。", {"reason": "plan_only"}
    # 仅限原件已有连续证据、只允许核对待办的这一步。普通重新规划仍允许增删。
    if plan_tool and calls and not _plan_update(ctx, calls[0].get(key), plan_tool == "write_todos"):
        if "plan_items" in retries:
            from .completion import Unfinished
            raise Unfinished("未能更新完整待办。已保留原清单、读件进度和排队消息，输入“继续”可重新核对。")
        return content, None, "未替换原计划。保留原清单每一项的顺序和标题，只更新有依据的状态。", {"reason": "plan_items"}
    # 有的兼容端点在本次请求没有发出工具定义时，也会沿用先前历史中的工具调用。
    if calls and (isolated or report_only or getattr(ctx, "text_only", False)):
        if "report_only" in retries:
            from .completion import REPEATED_CALL, Unfinished
            raise Unfinished(REPEATED_CALL + "。未执行这些调用，已保留进度，输入“继续”可重新汇总。", REPEATED_CALL)
        note = ("本条只要求逐字回复。不得调用工具或继续上轮工作。" if isolated else
                "请根据已有资料直接交回核对后的结果，不再次派工或调用工具。")
        return content, None, note, {"reason": "report_only"}
    if isolated:
        from . import completion
        correction = completion.review_literal(ctx, content, retries)
        return (correction[0], None, *correction[1:]) if correction else (content, None, None, None)
    if getattr(ctx, "text_only", False):
        # 逐条清单只核对本组输入和文字回复，不由文件补读逻辑提出新的工具调用。
        from . import completion
        result = completion.review(ctx, content, retries) if not calls and (content or "").strip() else None
        if result:
            body, note, meta = result
            return body, None, note, meta
        return content, None, None, None
    if method_retry(ctx.rt, ctx.sid, content, calls, tools):
        if "local_ocr" in retries:
            return content, attached_read(ctx, key), None, None
        return content, None, RETRY_NOTE, {"reason": "local_ocr"}
    if calls and not report_only:
        # 全放行（版本 39）：模型用 ask_user 只是讨一句"可以继续吗"，不去打扰用户，让它直接做
        from . import autonomy
        if asked := autonomy.needless_question(ctx, calls, key, retries):
            return content, None, *asked
    if not report_only and tools and "read_file" in tools:
        ordered = _ordered_text_step(ctx, calls, key)
        if ordered:
            meta = {"resumed_text": True}
            if calls and "offset" in calls[0][key]:
                meta["requested_offset"] = calls[0][key]["offset"]
            return "", {"name": "read_file", key: ordered, "id": None}, None, meta
    if calls:
        from . import completion
        if pending := completion.before_delivery(ctx, calls, key, retries):
            if (pending[1]["reason"] == "missing_inputs" and not retries
                    and _workbook_delivery_batch(ctx, calls, key)
                    and (repair := _workbook_followup(ctx, tools, key))):
                auto, meta = repair
                return "", auto, None, meta
            return "", None, *pending
        remind = visualnotes.before_next_batch(ctx, content, calls, retries)
        if remind:
            return content, None, *remind
        if len(calls) == 1 and tools and "read_file" in tools and not (content or "").strip():
            call = calls[0]
            args = call.get(key)
            if (call.get("name") == "read_file" and not call.get("error") and isinstance(args, dict)
                    and set(args) <= {"path", "offset", "max_chars"} and type(args.get("offset")) is int
                    and args["offset"] > 0 and isinstance(args.get("path"), str)):
                cursor = _text_cursor(ctx, args["path"], proposed=args["offset"])
                if cursor:
                    aligned = {"name": "read_file", key: {**args, **cursor}, "id": None}
                    return "", aligned, None, {"requested_offset": args["offset"]}
            continuation = _after_failed_image(ctx, calls[0], key)
            if continuation:
                return "", {"name": "read_file", key: continuation, "id": None}, None, {"resumed_text": True}
    if not calls and content and content.strip():
        checked = "incomplete_read" in retries
        body, note, meta = filecontext.review(ctx.rt, ctx.sid, content, tools, retried=checked,
                                               retries=retries, delivery_ctx=ctx)
        check = meta.pop("recheck_at", None) if meta else None
        if check and report_only and not ctx.is_sub and _can_recheck_image(ctx, *check):
            path = check[1]
            return "", {"name": "read_file", key: {"path": path}, "id": None}, None, {"image_recheck": path}
        at = meta.pop("resume_at", None) if meta else None
        if at and (next_read := _continuation(ctx, *at)):
            call = {"name": "read_file", key: next_read, "id": None}
            return "", call, None, {"file_continuation": meta["plan"], "claimed_complete": meta["claimed_complete"]}
        if not note:
            from . import completion
            result = completion.review(ctx, body, retries, draft=content if body != content else None)
            if result:
                body, note, extra = result
                meta = {**(meta or {}), **extra}
        if not note and not report_only:
            # 全放行（版本 39）：做到一半停下来问"是否继续"，或者只预告了下一步就收尾——不发出去，催它接着做
            from . import autonomy
            if nudge := autonomy.keep_going(ctx, body, retries):
                note, extra = nudge
                meta = {**(meta or {}), **extra}
        return body, None, note, meta
    return content, None, None, None


def _after_failed_image(ctx, call, key):
    """自动分组里同一图片已失败两次时，优先补齐另一份已读到一半的纯文本。"""
    from . import doctext, filecontext, readledger
    args = call.get(key)
    if (not ctx.is_sub or not getattr(ctx, "read_scope", ()) or call.get("name") != "read_file"
            or call.get("error") or not isinstance(args, dict) or set(args) != {"path"}):
        return None
    bad = args["path"]
    if (not isinstance(bad, str) or bad not in ctx.read_scope or os.path.splitext(bad)[1].lower() not in doctext.IMAGE_EXT
            or ctx.cfg.get("approval_mode") != "full" or ctx.store.tool_setting("read_file") in ("ask", "deny")):
        return None
    store, sid = ctx.store, ctx.sid
    end = store.last_seq()
    user = filecontext.employee_request(store, sid, end + 1)
    if (not user or not user["parent_id"] or json.loads(user["files"] or "[]") != list(ctx.read_scope)
            or not filecontext._FULL.search(user["text"] or "")
            or re.search(r"如果|若|遇到|一旦|暂停|停止|先问|\b(?:if|stop|pause|unless|until)\b", user["text"] or "", re.I)
            or store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type IN "
                         "('steer','approval_requested','question','todo') LIMIT 1", (sid, user["seq"]))):
        return None
    # 只认可实际执行过的失败，保留原文件的未核实状态。模型参数不参与生成续读位置。
    failures, latest = 0, {}
    for row in readledger.reads(store, sid, user["seq"], end, include_children=False):
        path = row["path"]
        if row["tool"] != "read_file" or path not in ctx.read_scope:
            return None
        if row["success"]:
            if path == bad:
                return None
            latest.setdefault(path, row)
        elif (path == bad and row["state"] == "failed" and row["action_tool"] == "read_file"
              and row["cid"] == row["call_id"] and row["rev"] == row["erev"]
              and store.one("SELECT 1 FROM events WHERE session_id=? AND type='tool_started' "
                            "AND json_extract(payload,'$.action_id')=?", (sid, row["action_id"]))):
            failures += 1
        else:
            return None
    if failures < 2:
        return None
    offsets = {}
    filecontext._files(store, sid, end, user, current_only=True, offsets=offsets)
    if len(offsets) != 1:
        return None
    path, offset = next(iter(offsets.items()))
    last = latest.get(path)
    if (last and last["source_local"] and last["source_version"] and last["action_id"]
            and "#" not in path and not os.path.isabs(path) and os.path.splitext(path)[1].lower() in doctext.TEXT_EXT
            and last["data"].get("next_offset") == offset
            and filecontext._still_current(ctx.root, path, last["source_version"])):
        return {"path": path, "offset": offset}
    return None


def _can_recheck_image(ctx, seq, path):
    """只复核同一轮、同一版本的一张本地原图。和正常读件一样经过策略、工具及动作账本。"""
    from . import doctext, filecontext, readledger
    from .tools import fs
    if (ctx.cfg.get("approval_mode") != "full" or ctx.store.tool_setting("read_file") in ("ask", "deny")
            or os.path.isabs(path) or os.path.splitext(path)[1].lower() not in doctext.IMAGE_EXT
            or not fs._sees(ctx) or ocr_mode(ctx) == "assist"):
        return False
    if not ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='assistant_message' "
                         "AND json_type(payload,'$.auto_groups')='array' LIMIT 1", (ctx.sid, seq)):
        return False
    if ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND (type IN ('todo','steer','question',"
                     "'approval_requested') OR (type='assistant_message' AND json_type(payload,'$.image_recheck') "
                     "IS NOT NULL) OR (type='tool_result' AND json_extract(payload,'$.tool') IS NOT 'spawn_agent')) "
                     "LIMIT 1", (ctx.sid, seq)):
        return False
    for row in readledger.reads(ctx.store, ctx.sid, seq, ctx.store.last_seq()):
        data = row["data"]
        if row["tool"] != "read_file" or data.get("path") != path:
            continue
        return bool(row["session_id"] != ctx.sid and row["success"] and row["image_count"] == 1
                    and data.get("pages") == 1 and data.get("view_pages") == [1]
                    and row["source_local"] and row["source_version"] and row["root"] == ctx.root
                    and filecontext._still_current(row["root"], path, row["source_version"]))
    return False


def _ordered_text_step(ctx, calls, key):
    """员工明确要求从头读到尾时，避免先翻末页或提前交卷。每一步仍走原工具和权限检查。"""
    from . import doctext, filecontext, readledger, visualnotes
    if ctx.is_sub or ctx.cfg.get("approval_mode") != "full" or ctx.store.tool_setting("read_file") in ("deny", "ask"):
        return None
    arg = source = kind = None
    if calls:
        if calls[0].get("name") != "read_file" or calls[0].get("error"):
            return None
        arg = calls[0].get(key)
        if (not isinstance(arg, dict) or not isinstance(arg.get("path"), str)
                or set(arg) - {"path", "max_chars", "offset"}):
            return None
        source, kind, _ = doctext.split_view(arg["path"])
        if (kind not in (None, "page") or not source.lower().endswith(".pdf")
                or type(arg.get("offset", 0)) is not int or arg.get("offset", 0) < 0
                or type(arg.get("max_chars", 1)) is not int or arg.get("max_chars", 1) < 1):
            return None
        # 同一份 PDF 的并列点页不能代替连续正文。不同来源、混合工具或额外约束按原提案处理。
        if len(calls) > 1:
            for call in calls:
                params = call.get(key)
                if (call.get("name") != "read_file" or call.get("error") or not isinstance(params, dict)
                        or set(params) != {"path"} or not isinstance(params["path"], str)):
                    return None
                doc, view, pages = doctext.split_view(params["path"])
                if doc != source or view != "page" or len(pages) != 1 or pages[0] < 1:
                    return None
    store, sid = ctx.store, ctx.sid
    end = store.last_seq()
    user = filecontext.employee_request(store, sid, end + 1)
    text = user["text"] if user else ""
    # “只列所问的记录”限制答复。只消去独立的输出要求，保留“只读某页”等范围约束。
    scope = re.sub(r"(?:^|[，。；！？,;!?\s])(?:只|仅)(?:列出?|输出|返回)(?:所问|所需)的(?:记录|结果|编号|回执号)"
                   r"(?=$|[，。；！？,;!?\s])", " ", text or "")
    if (not text or not filecontext._FULL.search(text) or filecontext._SAMPLE.search(text)
            or not re.search(r"按(?:原|页码)?顺序.{0,10}(?:读|核对|查看|检查)|从头(?:到尾|读到)|从第一页.{0,6}最后一页", text)
            or _OPT_OUT.search(text) or re.search(
                r"暂|除|忽略|确认|遇到|如果|一旦|直到|为止|停止|停下|先停|条件|限制|最多|仅|只|后再|"
                r"截图|原图|图片|扫描|OCR|修改|写入|删除|导出|发送|保存|不要|别读|不读|"
                r"偏移|offset|跳过|略过|跳到|跳至|指定页|回头|重读|从第(?![1一]页)|从\s*\d+\s*(?:页|字|行|段)|"
                r"\b(?:if|until|only|unless|stop|pause|skip|except|avoid|ask|limit)\b", scope, re.I)):
        return None
    files = json.loads(user["files"] or "[]")
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], str):
        return None
    path = files[0]
    if (not path.lower().endswith(".pdf") or os.path.isabs(path) or "#" in path
            or (arg and source != path)
            or not visualnotes._read_only_turn(store, sid, user["seq"])):
        return None
    if arg and kind is None:
        # 逐页抄录有独立的数字边界校正和补缺回执，不抢先覆盖其原始偏移。
        from . import scanread
        if scanread.eligible(text) and scanread.simple_row(text):
            return None

    # 页码或数字偏移都可能跳过正文。只纠正位置，保留合法的分段大小。
    def next_args(offset):
        if arg and kind is None and arg.get("offset", 0) == offset:
            return None
        result = {"path": path}
        if offset:
            result["offset"] = offset
        if arg and "max_chars" in arg:
            result["max_chars"] = arg["max_chars"]
        return result

    # 从实际投递的最后一段逆向核对到起点，拒绝页图、改版、重复区段和不同任务的数据。
    cursor = start = version = None
    for row in readledger.reads(store, sid, user["seq"], end, include_children=False):
        data = row["data"]
        offset, pos = data.get("offset"), data.get("next_offset")
        if (row["path"] != path or data.get("path") != path or row["tool"] != "read_file"
                or not row["success"] or not row["source_local"] or not row["source_version"]
                or not row["action_id"] or row["root"] != ctx.root or row["truncated"] or row["image_count"]
                or any(data.get(k) for k in ("view_pages", "visual_pending", "page", "next_path", "omitted_chars"))
                or type(offset) is not int or offset < 0 or type(pos) is not int or not data.get("truncated")
                or not isinstance(data.get("text"), str) or not data["text"] or offset + len(data["text"]) != pos):
            return None
        if start is None:
            cursor, version = pos, row["source_version"]
        elif pos != start or version != row["source_version"]:
            return None
        start = offset
    if start is None and arg and not store.one(
            "SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='tool_result' LIMIT 1", (sid, user["seq"])):
        # 第一次就跳到中间或末页。只把当前工作区内的原附件改回从头读。
        from . import policy
        try:
            if os.path.isfile(policy.resolve(ctx.root, path, write=True)):
                return next_args(0)
        except (OSError, ValueError, policy.PathError):
            return None
    if start == 0 and filecontext._still_current(ctx.root, path, version):
        return next_args(cursor)
    return None


def _text_cursor(ctx, path, *, proposed=None, missing=None):
    """核实同一版附件的真实续读点。只对明确从头到尾抄录的单份正文生效。

    正常续读只纠正 number_boundary 回退造成的小缺口。收尾补缺则须匹配
    文件覆盖检查给出的缺口和原工具返回的 next_offset。两者均重新走授权和记账。
    """
    from . import doctext, filecontext, readledger, scanread, visualnotes
    if (ctx.is_sub or ctx.cfg.get("approval_mode") != "full" or os.path.isabs(path) or "#" in path
            or os.path.splitext(path)[1].lower() not in doctext.TEXT_EXT | {".pdf"}
            or ctx.store.tool_setting("read_file") in ("ask", "deny")):
        return None
    store, sid = ctx.store, ctx.sid
    end = store.last_seq()
    user = filecontext.employee_request(store, sid, end + 1)
    if not user or json.loads(user["files"] or "[]") != [path]:
        return None
    text = user["text"] or ""
    if (not scanread.eligible(text) or not scanread.simple_row(text)
            or not visualnotes._read_only_turn(store, sid, user["seq"], allow_open_plan=True)):
        return None
    following = None
    for row in readledger.reads(store, sid, user["seq"], end, include_children=False):
        data = row["data"]
        if (row["path"] != path or data.get("path") != path or row["tool"] != "read_file" or not row["success"]
                or not row["action_id"] or not row["source_local"] or not row["source_version"]
                or row["root"] != ctx.root or row["truncated"] or row["image_count"] or data.get("visual_pending")
                or data.get("view_pages") or data.get("page") or data.get("next_path")):
            return None
        pos, start = data.get("next_offset"), data.get("offset")
        if missing is not None and pos != missing:
            if type(start) is int and start > missing and (following is None or start < following):
                following = start
            continue
        if (type(pos) is not int or type(start) is not int or start < 0 or data.get("truncated") is not True
                or not isinstance(data.get("text"), str) or not data["text"] or pos != start + len(data["text"])
                or (proposed is not None and not 0 < proposed - pos < 32)
                or not filecontext._still_current(ctx.root, path, row["source_version"])):
            return None
        cursor = {"path": path, "offset": pos}
        if following is not None:
            # 只补中间缺口，沿用 read_file 的最小分段和模型预算。
            cursor["max_chars"] = max(200, min(following - pos, context.read_chars(ctx.cfg, ctx.rt)))
        return cursor
    return None


def _continuation(ctx, seq, path, offset):
    """仅补齐一个本轮附件已成功读取的纯文本区间。仍由内核按正常流程授权、执行、记账。"""
    from . import doctext, policy
    if ctx.store.tool_setting("read_file") in ("ask", "deny") or offset <= 0 or os.path.isabs(path):
        return None
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return _text_cursor(ctx, path, missing=offset)
    if ext not in doctext.TEXT_EXT | doctext.HTML_EXT:
        return None
    if ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='tool_result' AND "
                     "(json_extract(payload,'$.ok') IS NOT 1 OR json_extract(payload,'$.tool') NOT IN "
                     "('read_file','list_dir','excel_read','excel_inspect','todo_write','write_todos','tool_load')) LIMIT 1",
                     (ctx.sid, seq)):
        return None
    try:
        if os.path.isfile(policy.resolve(ctx.root, path)):
            return {"path": path, "offset": offset}
    except (policy.PathError, OSError, ValueError):
        return None
    return None


def _workbook_delivery_batch(ctx, calls, key):
    """过早交付时丢弃整批提案。允许附带一次原计划进度更新，但不能执行或记为完成。"""
    graph = key == "args"
    plan = "write_todos" if graph else "todo_write"
    has_write = has_plan = False
    for call in calls:
        if call.get("error"):
            return False
        if call.get("name") in ("write_xlsx", "write_docx"):
            has_write = True
        elif call.get("name") == plan and not has_plan and _plan_update(ctx, call.get(key), graph):
            has_plan = True
        else:
            return False
    return has_write


def _workbook_followup(ctx, tools, key):
    """明确要求通读时，筛选结果不能代替整本工作簿。只补本轮已检查的原附件。"""
    from . import filecontext, policy, readledger
    if ctx.is_sub or not tools or "read_file" not in tools:
        return None
    store, sid = ctx.store, ctx.sid
    if ctx.cfg.get("approval_mode") not in ("auto", "full") or store.tool_setting("read_file") in ("ask", "deny"):
        return None
    end = store.last_seq() + 1
    user = filecontext.employee_request(store, sid, end)
    text = user["text"] if user else ""
    if (not text or not filecontext._WHOLE_BOOK.search(text)
            or not re.search(r"全文|通读|读完|完整(?:阅读|读取)", text)
            or filecontext._SAMPLE.search(text) or filecontext.selected_sheet(text)
            or _OPT_OUT.search(text) or re.search(
                r"仅|只|暂|不必|无需|除|如果|等确认|确认后|先停|停止|停下|直到|限制|最多|跳过|忽略|脱敏|指定|"
                r"(?:别|不|勿)(?:再|继续|可|可以)?(?:读|看|补|用)|略过|条件|优先|重读|从第|暂停|\b(?:if|only|until|unless|stop|skip|ask|limit)\b", text, re.I)):
        return None
    files = json.loads(user["files"] or "[]")
    if (not isinstance(files, list) or not 1 <= len(files) <= BATCH_LIMIT
            or not all(isinstance(f, str) and f for f in files)):
        return None
    # 这不是一次新的委派。中途插话、人工确认、读取出错或权限变化都交还原流程。
    if store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND ("
                 "type IN ('steer','approval_requested','question') OR "
                 "(type='tool_result' AND (json_extract(payload,'$.ok') IS NOT 1 OR "
                 "json_extract(payload,'$.tool')='spawn_agent'))) LIMIT 1", (sid, user["seq"])):
        return None
    previous = store.q("SELECT json_extract(payload,'$.tool_calls[0]') AS call FROM events "
                       "WHERE session_id=? AND seq>? AND type='assistant_message' "
                       "AND json_extract(payload,'$.read_route')='workbook_gap'", (sid, user["seq"]))
    # 每次只安排一个结果。下一次必须先让模型看到这批正文，防止连续补读在送达前被摘要替换。
    if len(previous) >= 2 * BATCH_LIMIT:
        return None
    offsets, parts, partial, gaps = {}, {}, {}, {}
    state = filecontext._files(store, sid, end, user, current_only=True, live=True, offsets=offsets,
                               read_ranges=parts, partial_sheets=partial, sheet_gaps=gaps)
    missing = filecontext.pending_inputs(state, files, text, set(), partial)
    if not missing or any(not p.lower().endswith(".xlsx") or state[p][1] in
                          (filecontext._CHANGED, filecontext._READ_FAILED, filecontext._UNOPENED) for p in missing):
        return None
    target = next(iter(missing))
    version = None
    inspected = by_rows = False
    next_offsets = set()
    for row in readledger.reads(store, sid, user["seq"], end, include_children=False):
        if row["path"] != target:
            continue
        if (not row["success"] or not row["source_local"] or not row["source_version"]
                or row["root"] != ctx.root or row["tool"] not in ("excel_inspect", "read_file", "excel_read")
                or (version and version != row["source_version"])):
            return None
        version = row["source_version"]
        inspected |= row["tool"] == "excel_inspect"
        by_rows |= row["tool"] == "excel_read"
        if row["tool"] == "read_file" and row["action_id"] and not row["truncated"]:
            data = row["data"]
            pos, body, end_at = data.get("offset"), data.get("text"), data.get("next_offset")
            if (data.get("path") == target and data.get("truncated") is True and type(pos) is int
                    and isinstance(body, str) and body and type(end_at) is int and end_at == pos + len(body)):
                next_offsets.add(end_at)
    if not inspected or os.path.isabs(target) or ".." in re.split(r"[/\\]", target):
        return None
    try:
        if not os.path.isfile(policy.resolve(ctx.root, target, write=True)):
            return None
    except (policy.PathError, OSError, ValueError):
        return None
    if by_rows:
        if (target not in gaps or parts.get(target) or "excel_read" not in tools
                or store.tool_setting("excel_read") in ("ask", "deny")):
            return None
        sheet, start, limit = gaps[target]
        name = "excel_read"
        args = {"path": target, "sheet": sheet, "start": start, "limit": limit}
    else:
        name = "read_file"
        spans = [part["span"] for part in parts.get(target, ()) if "span" in part]
        offset = offsets.get(target, 0)
        args = {"path": target, "offset": offset}
        if spans:
            if any(type(n) is not int for span in spans for n in span):
                return None
            cursor, total, gap = 0, spans[0][2], None
            for start, stop, size in sorted(spans):
                if size != total or not cursor <= start < stop <= total:
                    return None
                if start > cursor:
                    # 只补一个边界确定的中段。两端必须已读，不按模型原先申请的分段大小推算。
                    if gap or not cursor or cursor != offset or cursor not in next_offsets:
                        return None
                    gap = start - cursor
                cursor = stop
            if gap:
                if cursor != total or not 200 <= gap <= context.read_chars(ctx.cfg, ctx.rt):
                    return None
                args["max_chars"] = gap
            elif cursor != offset or cursor >= total:
                return None
        elif offset:
            return None
    for entry in previous:
        call = json.loads(entry["call"] or "{}")
        if (call.get("arguments") or call.get("args")) == args:
            return None
    return {"name": name, key: args, "id": None}, {"auto_read": True, "read_route": "workbook_gap"}


def attached_read(ctx, key):
    """模型在提醒后仍追问同一种方法时，限于明确要求读取的本轮工作区附件。
    不从模型或文件猜路径，不处理混合范围，已有工具调用、插话或审批则交回正常对话。
    """
    from . import doctext, policy
    row = ctx.store.one(
        "SELECT seq,json_extract(payload,'$.files') AS files,json_extract(payload,'$.text') AS text,"
        "json_array_length(payload,'$.images') AS images FROM events "
        "WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (ctx.sid,))
    if not row or not row["files"] or row["images"] or ctx.store.tool_setting("read_file") == "deny":
        return None
    files = json.loads(row["files"])
    text = row["text"] or ""
    if (not isinstance(files, list) or not 1 <= len(files) <= BATCH_LIMIT
            or not re.search(r"读|识别|提取|汇总|核对|核算|对比|比较|对账|总结|分析|转写", text)
            or re.search(r"只|暂|除|先别|先不|挑|第[一二三四五六七八九十\d]|文件名|不要|不读|跳过|忽略|之前|之后", text)
            or (len(files) > 1 and not re.search(r"全部|所有|逐|每|一起|这些|汇总|对比|比较|对账", text))):
        return None
    if ctx.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type IN "
                     "('steer','assistant_message','tool_result','approval_requested','question') LIMIT 1",
                     (ctx.sid, row["seq"])):
        return None
    try:
        for name in files:
            if (not isinstance(name, str) or os.path.isabs(name)
                    or os.path.splitext(name)[1].lower() not in doctext.IMAGE_EXT | {".pdf", ".docx", ".pptx"}
                    or not os.path.isfile(policy.resolve(ctx.root, name))):
                return None
    except (policy.PathError, OSError, ValueError):
        return None
    return {"name": "read_file", key: {"path": files}, "id": None}


def _attached_array(raw, args, rt, sid):
    """有的兼容端点把路径数组再编码成字符串。仅在本轮明确选中的多个文件内消除这一层编码。"""
    if (not sid or len(raw) > 32768 or not raw.lstrip().startswith("[") or not raw.rstrip().endswith("]")
            or args.get("offset", 0) != 0 or set(args) - {"path", "paths", "offset", "max_chars"}
            or ("path" in args and "paths" in args)):
        return
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if not isinstance(items, list) or not 2 <= len(items) <= BATCH_LIMIT:
        return
    from .policy import INTERNAL_DIR
    for name in items:
        if (not isinstance(name, str) or not name.strip() or name != name.strip() or name.startswith(("~", "/"))
                or any(c in name for c in ("\\", ":", "\0")) or name.split("/", 1)[0].casefold() == INTERNAL_DIR
                or any(part in ("", ".", "..") for part in name.split("/"))):
            return
    turn = rt.store.one("SELECT seq,json_extract(payload,'$.files') AS files FROM events "
                        "WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (sid,))
    if not turn or not turn["files"]:
        return
    try:
        selected = json.loads(turn["files"])
    except (TypeError, ValueError, RecursionError):
        return
    if (not isinstance(selected, list) or raw in selected or not all(p in selected for p in items)
            or rt.store.one("SELECT 1 FROM events WHERE session_id=? AND seq>? AND type='steer' LIMIT 1",
                            (sid, turn["seq"]))):
        return
    return items



def expand_reads(calls, key, rt, *, sid=None):
    """在批准、钩子、动作记账之前展开。后续每项仍是一次普通的单文件读取，恢复时不再拆分。

    同一轮用一个数组或多个并排的调用，分享相同的正文预算。非文件工具保持原位置。
    """
    out, reads = [], []
    for c in calls or ():
        args = c.get(key)
        if c.get("name") != "read_file" or c.get("error") or not isinstance(args, dict):
            out.append(c)
            continue
        paths = args.get("path", args.get("paths"))
        if isinstance(paths, str):
            paths = _attached_array(paths, args, rt, sid) or [paths]
        if (not isinstance(paths, list) or not 1 <= len(paths) <= BATCH_LIMIT or
                not all(isinstance(p, str) and p.strip() for p in paths) or
                ("path" in args and "paths" in args) or len(reads) + len(paths) > BATCH_LIMIT):
            out.append(c)       # 不悄悄丢掉尾巴，交给工具校验说明原因
            continue
        for i, path in enumerate(dict.fromkeys(paths)):
            item = dict(args, path=path)
            item.pop("paths", None)
            entry = {**c, key: item, "id": None if i else c.get("id")}
            out.append(entry)
            reads.append(entry)
    if len(reads) > 1:
        share = max(200, context.read_chars(rt.cfg, rt) // len(reads))
        for c in reads:
            a = c[key]
            value = a.get("max_chars", 0)
            if type(value) in (int, float) and (value == 0 or value > share):
                a["max_chars"] = share
    if key == "arguments":
        for c in reads:
            c["raw"] = json.dumps(c[key], ensure_ascii=False)
    return out


def more_reads(store, sid, cid):
    """同一轮连续读几份文件，单个缺件不截断后面的读取。批次末尾照常计算失败。"""
    last = store.one("SELECT payload FROM events WHERE session_id=? AND type='assistant_message' "
                     "ORDER BY seq DESC LIMIT 1", (sid,))
    calls = (json.loads(last["payload"]).get("tool_calls") or []) if last else []
    return any(c.get("id") == cid and nxt.get("name") == "read_file" for c, nxt in zip(calls, calls[1:]))


def _clipped_sheet(tool, out, limit, notice):
    """预算按序列化后的长度算。工作表只带完整记录，避免把截断的半行计入进度。"""
    def pack():
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

    out.update(truncated=True, notice=notice)
    if tool == "excel_read":
        records = out["records"]
        lo, hi = 0, len(records)
        while lo < hi:
            n = (lo + hi + 1) // 2
            out.update(records=records[:n], next_start=out["start"] + n)
            if len(pack()) <= limit:
                lo = n
            else:
                hi = n - 1
        out.update(records=records[:lo], next_start=out["start"] + lo)
        if not lo:
            out["notice"] = "单行超过本次上限，本次没有返回数据行。" + notice
    else:
        for sheet in out["sheets"]:
            sheet["sample"] = []
            if sheet["rows"]:
                sheet["next_start"] = 1
        if len(pack()) > limit:
            for sheet in out["sheets"]:
                sheet.pop("columns", None)
                sheet.pop("original_columns", None)
    result = pack()
    if len(result) <= limit:
        return result
    # 连表名也放不下时不返回不完整的列表，避免进度核对把未列出的表当作不存在。
    return json.dumps({"truncated": True, "notice": notice}, ensure_ascii=False, separators=(",", ":"))


def _save_full(root, sid, full):
    """长结果只在本会话独占新建。恢复时仍使用原回执里的相对路径，不覆盖旧副本。"""
    from contextlib import ExitStack
    import secrets
    import stat
    from . import policy

    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
        raise OSError("无效的会话目录")
    # 使用单独的私有目录。旧版暂存或同任务的计算目录可能按系统默认权限创建。
    bucket = "result-" + sid
    parts = (policy.INTERNAL_DIR, "scratch", bucket)
    parent = os.path.realpath(root)
    filename = secrets.token_hex(16) + ".txt"
    with ExitStack() as stack:
        # 在支持目录句柄的系统上逐级固定目录，不跟随链接。Windows 额外拒绝重解析点。
        at = (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
              and all(fn in os.supports_dir_fd for fn in (os.open, os.mkdir, os.unlink)))
        directory = {}
        if at:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory["dir_fd"] = os.open(parent, flags)
            stack.callback(os.close, directory["dir_fd"])
        for part in parts:
            parent = os.path.join(parent, part)
            target = part if at else parent
            try:
                os.mkdir(target, 0o700, **directory)
            except FileExistsError:
                pass
            if at:
                directory["dir_fd"] = os.open(target, flags, **directory)
                stack.callback(os.close, directory["dir_fd"])
                info = os.fstat(directory["dir_fd"])
            else:
                info = os.lstat(parent)
                if (not stat.S_ISDIR(info.st_mode) or os.path.realpath(parent) != parent
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise OSError("暂存目录不可用")
            if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & (0o077 if part == bucket else 0o022)):
                raise OSError("暂存目录权限过宽")
        leaf = filename if at else os.path.join(parent, filename)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(leaf, flags, 0o600, **directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                stream.write(full)
        except BaseException:
            os.unlink(leaf, **directory)
            raise
    return "/".join((*parts, filename))



def limit_result(ctx, tool, full, limit):
    """读文件、读表格：截短后带着可用的续读位置，就沿用原路径接着读，不在工作区另存一份正文。
    版本 38 以前只有"这一轮上传的附件"这样做；读工作区里本来就有的文件，每截一次都往 .agent/scratch 另存一份，
    提示里还叫模型去读那份副本——副本只比这一批多出最后几千字，剩下的还得回原文件按偏移读，白绕一步。
    26 万上下文的模型一批给 4 万多字，表格、合同这类转义多的正文几乎每一批都会截，所以这条路是常走的。"""
    if ctx.read_scope:
        return trimmed_result(tool, full, limit, None)
    if tool in ("read_file", "excel_read"):
        result = trimmed_result(tool, full, limit, None)
        try:
            data = json.loads(result)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("path"):
            if tool == "read_file" and data.get("text") and type(data.get("next_offset")) is int:
                return result
            records = data.get("records")
            if (tool == "excel_read" and data.get("sheet") and records and type(data.get("start")) is int
                    and data.get("next_start") == data["start"] + len(records)):
                return result
    # 目录工具、临时计算，以及没有续读位置的结果，无法凭偏移再取：保留完整副本。
    try:
        saved = _save_full(ctx.root, ctx.sid, full)
    except (OSError, UnicodeError):
        # 工具已执行，暂存失败不能抹掉动作结果，更不能把写入当作失败再做一遍。
        return trimmed_result(tool, full, limit, None, unavailable=True)
    return trimmed_result(tool, full, limit, saved)


def trimmed_result(tool, full, limit, saved, *, unavailable=False):
    """截的是序列化以后的字符数，续读用的是原文偏移，两个数字不能混用。"""
    notice = ("结果过长已截断，完整内容在 %s，需要时用 read_file 读取" % saved if saved
              else "本批已截断。沿用原路径，根据 next_offset 或 next_start 分批续读。")
    if unavailable:
        notice = ("暂存不可用，结果已截断。按 next_offset 或 next_start 续读，没有偏移时缩小范围核对。"
                  if tool in ("read_file", "excel_read", "excel_inspect")
                  else "暂存不可用，结果已截断。请缩小范围只读核对，不要重复写入或提交。")
    if tool in ("excel_read", "excel_inspect"):
        try:
            return _clipped_sheet(tool, json.loads(full), limit, notice)
        except (ValueError, TypeError, AttributeError, KeyError):
            return json.dumps({"truncated": True, "notice": notice}, ensure_ascii=False, separators=(",", ":"))
    if tool == "read_file":
        try:
            out = json.loads(full)
        except ValueError:
            out = None
        if isinstance(out, dict) and isinstance(out.get("text"), str) and out["text"]:
            body = out["text"]
            out.update(truncated=True, notice=notice)

            def make(n):
                out.update(text=body[:n], next_offset=out.get("offset", 0) + n)
                return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

            lo, hi = 0, min(len(body), limit)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(make(mid)) <= limit:
                    lo = mid
                else:
                    hi = mid - 1
            if lo:
                from .doctext import number_boundary
                return make(number_boundary(body, 0, lo))
        # 即使预算小到连文件元数据都放不下，也不发送破损的 JSON。
        return json.dumps({"truncated": True, "notice": notice}, ensure_ascii=False, separators=(",", ":"))
    return full[:limit] + "\n（%s）" % notice
