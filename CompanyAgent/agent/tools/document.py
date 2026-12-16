"""按需加载 Office 复核工具。版式预览不能替代逐页读取的证据。"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path

from . import A, I, O, S, ToolError, WithImage, tool
from . import fs
from .. import cancellation, capability, doctext, policy, versions
from ..native import conversion


def _office_available(ctx):
    return bool(getattr(ctx, "root", None) and conversion.engine(ctx))


def _render_available(ctx):
    return all(importlib.util.find_spec(name) for name in ("pypdfium2", "pypdf", "PIL"))


def _previews(ctx, pages):
    caps = capability.get(ctx.rt)
    ep = caps.visual_endpoint()
    if not ep or caps.info(ep).get("vision") is not True:
        raise ToolError("版式预览需确认模型支持图像输入。读取正文请用 read_file。", code="vision_required")
    if (not isinstance(pages, list) or not 1 <= len(pages) <= 20
            or any(type(p) is not int or p < 1 for p in pages) or len(set(pages)) != len(pages)):
        raise ToolError("请指定 1 到 20 个不同的正整数页码。", code="invalid_input")
    count = min(20, fs._view_count(ctx), caps.batch_images(ep))
    if not count:
        raise ToolError("这一轮已没有图片额度，请在下一轮单独查看版式。", code="image_budget")
    return pages[:count]


@tool("document_render", "按页预览 PDF/DOCX/PPTX/XLSX 版式，读正文用 read_file。Office 需 LibreOffice。",
      {"path":S("工作区文件"), "pages":dict(A("页码，默认1", I("")), minItems=1, maxItems=20),
       "sheet":S("工作表名"), "cell_range":S("如 A1:D20，须指定表")}, required=["path"],
      enabled=_render_available, timeout=180,
      output=O({"path":S(""), "pages":A("", I("")), "total_pages":I("")}))
def render(ctx, path, pages=None, sheet=None, cell_range=None):
    from .. import ocr
    pages = [1] if pages is None else pages
    selected = _previews(ctx, pages)
    ext = Path(path).suffix.lower()
    if (sheet or cell_range) and ext != ".xlsx":
        raise ToolError("只有 XLSX 可指定工作表和打印范围。", code="invalid_input")
    exe = conversion.require_engine(ctx) if ext != ".pdf" else None
    with conversion.private_input(ctx, path, pdf=True) as (src, verify):
        if sheet or cell_range:
            conversion.worksheet(src, sheet, cell_range)
        pdf = conversion.convert(exe, src, ".pdf") if exe else src
        total = conversion.validate_export(pdf)["pages"]
        if max(pages) > total:
            raise ToolError("文档共有 %d 页，指定页码超出范围。" % total, code="invalid_input")
        urls = []
        for n in selected:
            cancellation.checkpoint()
            image = ocr.render_pdf_page(str(pdf), n-1)
            if image is None:
                raise ToolError("第 %d 页无法渲染，未返回残缺的预览。" % n, code="office_invalid_output")
            try:
                urls.append(doctext.view_url(image))
            finally:
                image.close()
            if sum(map(len, urls)) > 16 * 1024 * 1024:
                raise ToolError("预览超过图片额度，请减少页数。", code="office_output_too_large")
        verify()
    result = {"path":path, "pages":selected, "total_pages":total,
              "renderer":"LibreOffice + PDFium" if exe else "PDFium", "purpose":"仅核对版式，不代表全文已读"}
    if len(selected) < len(pages):
        result["pending_pages"] = pages[len(selected):]
    if sheet:
        result["sheet"] = sheet
    if cell_range:
        result["cell_range"] = cell_range
    return WithImage(json.dumps(result, ensure_ascii=False, separators=(",", ":")), urls)


def _export(ctx, path, output_path, *, sheet=None, recalculate=False):
    src_ext, target = Path(path).suffix.lower(), Path(output_path).suffix.lower()
    if recalculate:
        if src_ext != ".xlsx" or target != ".xlsx":
            raise ToolError("仅支持将 XLSX 重算到新的 XLSX。", code="office_unsupported_format")
    elif target not in conversion.FORMATS.get(src_ext, ()):
        raise ToolError("该输入和输出格式组合暂不支持。", code="office_unsupported_format")
    if sheet is not None and target != ".csv":
        raise ToolError("仅导出 CSV 时可以指定工作表。", code="invalid_input")
    exe = conversion.require_engine(ctx)
    dst = policy.resolve(ctx.root, output_path, write=True)
    if os.path.lexists(dst):
        raise ToolError("请指定尚不存在的输出文件，原件和已有文件均不会覆盖。", code="destination_exists")
    with conversion.private_input(ctx, path) as (src, verify):
        details = {}
        if target == ".xlsx":
            result, details["formulas"] = conversion.recalculate(exe, src)
        elif target == ".csv":
            refreshed, formulas = conversion.recalculate(exe, src, allow_plain=True)
            result, details = conversion.export_csv(refreshed, sheet)
            details["formulas"] = formulas
        else:
            result = conversion.convert(exe, src, target)
        if not recalculate:
            details.update(conversion.validate_export(result))
        verify()
        digest = fs.file_hash(result)

        def check():
            verify()
            if policy.resolve(ctx.root, output_path, write=True) != dst:
                raise ToolError("输出目录已更改，未交付文件。", code="stale")
            if getattr(ctx, "verify_inputs", None):
                ctx.verify_inputs()

        new_file = copy.copy(ctx)
        new_file.verify_inputs = check
        note = "公式重算副本" if recalculate else "文档格式转换"
        version, _ = fs.save_document(new_file, dst, lambda tmp: versions.copy_to_stage(result, tmp), note,
                                      expected_hash=digest, create_only=True)
        return {"path":policy.relpath(ctx.root, dst), "version":version, "format":target[1:], "source":path,
                "engine":"LibreOffice", **details}


@tool("document_convert", "另存新文件。DOCX→PDF/TXT/ODT，PPTX→PDF/ODP，XLSX→PDF/ODS/CSV。",
      {"path":S("工作区源文档"), "output_path":S("带扩展名的新路径"), "sheet":S("多表转 CSV 必填")},
      required=["path","output_path"], risk="create", enabled=_office_available,
      output=O({"path":S(""), "format":S(""), "version":I("")}))
def convert(ctx, path, output_path, sheet=None):
    return _export(ctx, path, output_path, sheet=sheet)


@tool("document_recalculate", "重算并校验 XLSX 公式，仅保存新副本。",
      {"path":S("源 XLSX"), "output_path":S("新 XLSX")}, risk="create", enabled=_office_available,
      output=O({"path":S(""), "formulas":I(""), "version":I("")}))
def recalculate(ctx, path, output_path):
    return _export(ctx, path, output_path, recalculate=True)
