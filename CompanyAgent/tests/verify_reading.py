"""手工跑真实本机 OCR。只用临时生成的图和文件，不请求模型服务。

在项目根目录执行 python tests/verify_reading.py。使用 --zh 测中文。输出不含模型推理。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from unittest.mock import patch

from helpers import Env
from agent import ocr
from agent.loop import Runner
from agent.tools import REGISTRY


def page(line, zh):
    from PIL import Image, ImageDraw, ImageFont
    faces = ("msyh.ttc", "simhei.ttf", "/System/Library/Fonts/STHeiti Light.ttc",
             "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc") if zh else (
                 "Arial.ttf", "arial.ttf", "DejaVuSans.ttf")
    for face in faces:
        try:
            font = ImageFont.truetype(face, 48)
            break
        except OSError:
            continue
    else:
        if zh:
            raise SystemExit("没有找到可用的中文字体。请安装微软雅黑、黑体或 Noto Sans CJK 后重新运行。")
        font = ImageFont.load_default(size=48)
    im = Image.new("RGB", (950, 440), "white")
    ImageDraw.Draw(im).text((30, 70), line, fill="black", font=font)
    return im


def run(zh=False):
    env = Env([], mode="full", model={"context_window": 32768, "caps": {"vision": True}})
    try:
        ocr.CACHE_DIR = os.path.join(env.home, "cache", "ocr")
        ocr.reset()
        sid = env.new_session()
        ctx = Runner(env.rt, sid, env.mock).ctx
        lines = ("发票编号 362719", "价税合计 85966 元") if zh else ("INVOICE 362719", "TOTAL 85966")
        first, second = (page(line, zh) for line in lines)
        first.save(os.path.join(env.root, "receipt.png"))
        first.save(os.path.join(env.root, "receipt.pdf"), "PDF", save_all=True, append_images=[second], resolution=144)
        for request, required in (("看原图并描述版面", 0), ("按原件逐项核对金额和编号", 0),
                                  ("请使用本机 OCR 核对金额", 3), ("再次使用 OCR 核对金额", 0)):
            env.rt.emit(sid, "user_message", {"text": request})
            with patch.object(ocr, "recognize", wraps=ocr.recognize) as counter:
                start = time.monotonic()
                for name, expected in (("receipt.png", lines[:1]), ("receipt.pdf", lines)):
                    result = REGISTRY["read_file"].handler(ctx, path=name)
                    assert len(result.images) == len(expected), name
                    text = json.loads(str(result)).get("text", "")
                    if "OCR" in request:
                        for line in expected:
                            assert "".join(line.split()) in "".join(text.split()), (name, text)
                elapsed = time.monotonic() - start
                print("%s  OCR %d 次  %.3f 秒" % (request, counter.call_count, elapsed), flush=True)
                assert counter.call_count == required, (request, counter.call_count)
        assert not env.mock.calls
    finally:
        env.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zh", action="store_true", help="用中文票据核对文字和数字")
    run(parser.parse_args().zh)
