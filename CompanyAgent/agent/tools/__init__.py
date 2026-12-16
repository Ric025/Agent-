"""工具注册表。每个工具有：名字、说明、参数格式、风险级别、处理函数。"""
from __future__ import annotations
import json

REGISTRY = {}


class ToolError(Exception):
    """预期内的失败：原样告诉模型，让它换个做法。"""

    def __init__(self, *args, code="tool_error"):
        super().__init__(*args)
        self.code = code


class Tool:
    def __init__(self, name, desc, props, required, handler, risk, sub_ok, enabled):
        self.name, self.desc, self.props, self.required = name, desc, props, required
        self.handler, self.risk, self.sub_ok, self.enabled = handler, risk, sub_ok, enabled
        self.parallel_key = None  # 默认独占。返回相同文件标识或 None 的操作不在一批里并发。
        self.output_schema = None  # 可选的原始值校验，不能用裁剪后的模型文本代替
        self.timeout = None        # 可协作停止且没有外部副作用的操作才声明期限（秒）
        self.display = None       # display(ctx, args) -> 给界面的 {"kind", "title", …}（docs/操控电脑.md 2.4），没有就 None
        self.variant = None       # variant(ctx, tool) -> 这次任务里实际给模型的版本（例如按能力多一个参数）
        self.fix = None           # fix(args) -> 校正后的参数：模型按别家的习惯写的参数名、动作名换成我们的（只认明确的同义词）

    def with_parameters(self, props, required=None):
        """按模型能力调整可见参数。保留原来的执行函数、风险、回执与时间限制。"""
        from copy import copy
        variant = copy(self)
        variant.props = props
        variant.required = list(self.required if required is None else required)
        variant.variant = None
        return variant

    def schema(self):
        obj = {"type": "object", "properties": self.props}
        if self.required:
            obj["required"] = self.required
        return obj

    def spec(self):
        return {"type": "function", "function": {"name": self.name, "description": self.desc, "parameters": self.schema()}}

    def risk_of(self, ctx, args):
        return self.risk(ctx, args) if callable(self.risk) else self.risk

    def display_of(self, ctx, args):
        """给界面用的 display；没有或出错时 None（事件里就不带这个字段）。"""
        if not callable(self.display):
            return None
        try:
            d = self.display(ctx, args if isinstance(args, dict) else {})
            return d if isinstance(d, dict) else None
        except Exception:
            return None


class WithImage(str):
    """带图片的工具结果（例如网页截图、扫描件的几页）：文字照常给模型，图片记在 tool_result 里
    （image 是第一张；不止一张时 images 是全部，版本 34）。image 可以给一张（字符串），也可以给一个列表。"""

    def __new__(cls, text, image):
        o = str.__new__(cls, text)
        imgs = [i for i in (image if isinstance(image, (list, tuple)) else [image]) if i]
        o.images = imgs
        o.image = imgs[0] if imgs else None
        return o


class WithData(str):
    """带结构化数据的工具结果（例如 kb_search 的 hits、display）：文字照常给模型，extra 里的键并进 tool_result 的 payload。"""

    def __new__(cls, text, extra):
        o = str.__new__(cls, text)
        o.extra = dict(extra or {})
        return o


def tool(name, desc, props=None, required=None, risk="read", sub_ok=False, enabled=None, display=None, variant=None, fix=None,
         parallel_key=None, output=None, timeout=None):
    props = props or {}

    def deco(fn):
        t = Tool(name, desc, props, list(props) if required is None else required, fn, risk, sub_ok, enabled)
        t.display, t.variant, t.fix = display, variant, fix
        t.parallel_key = parallel_key
        t.output_schema, t.timeout = output, timeout
        REGISTRY[name] = t
        return fn
    return deco


def fix_args(name, args):
    """两个内核在记下模型的调用之前调用：按工具自己的 fix 校正参数。不是我们的工具、参数不是对象、校正出错：原样返回。"""
    t = REGISTRY.get(name)
    if t is None or not callable(t.fix) or not isinstance(args, dict):
        return args
    try:
        out = t.fix(dict(args))
        return out if isinstance(out, dict) else args
    except Exception:
        return args


def unknown_args_text(tool, extra):
    """参数里有不认识的名字时给模型的话：说清楚哪些不认识、能用的是哪几个。"""
    names = list(getattr(tool, "props", None) or {})
    return "参数有误：不认识的参数 %s。%s 能用的参数只有：%s。" % ("、".join(extra), tool.name, "、".join(names) or "（没有参数）")


# 参数格式的简写
def S(d, enum=None):
    o = {"type": "string"}
    if d:
        o["description"] = d
    if enum:
        o["enum"] = enum
    return o


def I(d):
    return {"type": "integer", "description": d}


def A(d, items):
    return {"type": "array", "items": items, **({"description": d} if d else {})}


def O(props, required=None):
    return {"type": "object", "properties": props, "required": list(props) if required is None else required}


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict,
          "null": type(None)}


def validate(schema, value, path="参数"):
    """最小的 JSON Schema 校验：类型、必填、枚举、数组元素、嵌套对象。返回错误信息或 None。"""
    t = schema.get("type")
    if isinstance(t, list):
        # 联合类型（如 ["number", "null"]，连接器的参数格式里常见）：满足其一即可
        if isinstance(value, list) and "array" in t:
            return validate(dict(schema, type="array"), value, path)
        if isinstance(value, dict) and "object" in t:
            return validate(dict(schema, type="object"), value, path)
        if not t or any(validate(dict(schema, type=x), value, path) is None for x in t):
            return None
        return "%s 应该是 %s" % (path, " 或 ".join(map(str, t)))
    if t:
        py = _TYPES.get(t)
        if t == "integer" and isinstance(value, float) and value.is_integer():
            value = int(value)
        if py and (not isinstance(value, py) or (t in ("integer", "number") and isinstance(value, bool))):
            return "%s 应该是 %s" % (path, t)
    if "enum" in schema and value not in schema["enum"]:
        return "%s 只能是 %s 之一" % (path, "、".join(map(str, schema["enum"])))
    if t == "array":
        if "minItems" in schema and len(value) < schema["minItems"]:
            return "%s 至少需要 %d 项" % (path, schema["minItems"])
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return "%s 最多允许 %d 项" % (path, schema["maxItems"])
    if t == "object":
        for r in schema.get("required", []):
            if r not in value:
                return "%s 缺少必填字段 %s" % (path, r)
        for k, v in value.items():
            if k in schema.get("properties", {}):
                err = validate(schema["properties"][k], v, "%s.%s" % (path, k))
                if err:
                    return err
    if t == "array" and "items" in schema:
        for i, v in enumerate(value):
            err = validate(schema["items"], v, "%s[%d]" % (path, i))
            if err:
                return err
    return None


def allowed_connectors(store, tools):
    """与内置工具一样，禁用项不加入模型的工具表。仍保留原连接器配置以便恢复。"""
    return [t for t in tools if store.tool_setting(t.name) != "deny"]


def available(ctx, sub=False):
    """这次任务里模型能看到的工具。一次任务中保持不变。按对话的模式过滤（agent/modes.py）。"""
    from .. import delegation, modes
    if sub and getattr(ctx, "text_only", False):
        return []
    scoped = delegation.readers(ctx.read_scope) if sub and getattr(ctx, "read_scope", ()) else None
    mode = modes.of_ctx(ctx)
    out = []
    for t in REGISTRY.values():
        if sub and not t.sub_ok:
            continue
        if scoped and t.name not in scoped:
            continue
        if not modes.tool_allowed(mode, t.name):
            continue
        if t.enabled and not t.enabled(ctx):
            continue
        if ctx.store.tool_setting(t.name) == "deny":
            continue
        if callable(t.variant):
            t = t.variant(ctx, t)
        out.append(t)
    if not sub and ctx.rt and modes.mcp_allowed(mode):
        out.extend(allowed_connectors(ctx.store, ctx.rt.mcp_tools(ctx)))
    return out


def to_text(result, limit):
    """把工具结果变成给模型看的文字，并限制长度。返回 (文字, 是否截断)。"""
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def load_all():
    from . import fs, office, kb, compute, misc, web, history, browser, desktop, desktop_office, system  # noqa: F401
    from . import ptc, document  # noqa: F401
