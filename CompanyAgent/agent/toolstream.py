"""只在流结束后解析动作。工具参数必须是无重复键的完整 JSON 对象。"""
from __future__ import annotations

import json
import math
import re


class Invalid(ValueError):
    pass


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise Invalid()
        obj[key] = value
    return obj


def _number(raw):
    n = float(raw)
    if not math.isfinite(n):
        raise Invalid()
    return n


def loads(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_number, parse_float=_number)
        # 半个 UTF-16 代理项也能通过 json.loads，但不能存入 SQLite 的 UTF-8 事件。
        if isinstance(raw, str) and re.search(r"\\u[dD][89a-fA-F]|[\ud800-\udfff]", raw):
            json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except (ValueError, TypeError, RecursionError) as exc:
        raise Invalid() from exc


def arguments(raw):
    # 无参数工具的部分兼容端点只返回空串。必填字段由后续工具 schema 核对。
    value = loads(raw or "{}")
    if not isinstance(value, dict):
        raise Invalid()
    return value


class ToolDeltas:
    """边界以调用序号为准，片段只拼接一次。混入其它调用时整批拒绝。"""

    def __init__(self):
        self.pending = {}

    def add(self, index, cid, name, args):
        if type(index) is not int or index < 0 or any(
                value is not None and not isinstance(value, str) for value in (cid, name, args)):
            raise Invalid()
        item = self.pending.get(index)
        if item is None:
            item = self.pending[index] = {"id": "", "names": [], "parts": []}
        if cid:
            if item["id"] and item["id"] != cid:
                raise Invalid()
            item["id"] = cid
        if name:
            item["names"].append(name)
        if args:
            item["parts"].append(args)

    def complete(self):
        out, ids = [], set()
        for expected, index in enumerate(sorted(self.pending)):
            if index != expected:
                raise Invalid()
            item = self.pending[index]
            name, raw = "".join(item["names"]), "".join(item["parts"])
            if not name or (item["id"] and item["id"] in ids) or re.search(r"[\ud800-\udfff]", name + item["id"]):
                raise Invalid()
            ids.add(item["id"])
            out.append({"id": item["id"], "name": name, "raw": raw, "arguments": arguments(raw), "error": None})
        return out

    def matches(self, message):
        calls = self.complete()
        if message.invalid_tool_calls or len(calls) != len(message.tool_calls):
            return False
        for actual, parsed in zip(calls, message.tool_calls, strict=True):
            if (actual["name"] != parsed.get("name") or (actual["id"] and actual["id"] != parsed.get("id"))
                    or json.dumps(actual["arguments"], sort_keys=True) != json.dumps(parsed.get("args"), sort_keys=True)):
                return False
        return True
