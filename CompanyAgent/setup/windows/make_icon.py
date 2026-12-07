"""画安装包和快捷方式用的图标（app.ico）。图形和界面的页面图标（ui/index.html 里那个）是同一个：深色圆角方块里一个 A。

用法：python setup/windows/make_icon.py        重新生成 setup/windows/app.ico（要装 Pillow；平时不用运行，图标已经在仓库里）
"""
from __future__ import annotations
import os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
BG, FG = (0x18, 0x18, 0x1A, 255), (255, 255, 255, 255)
# 页面图标的路径（32×32 的格子）：M9 21.5 16 9l7 12.5 M11.6 17h8.8，线宽 2.4，圆头
LINES = (((9, 21.5), (16, 9), (23, 21.5)), ((11.6, 17), (20.4, 17)))
STROKE, RADIUS, GRID = 2.4, 8, 32


def draw(size, scale=8):
    """先放大 scale 倍画，再缩小，边缘才平滑。小尺寸的线加粗一点，不然 16 像素时看不清。"""
    from PIL import Image, ImageDraw
    n = size * scale
    k = n / GRID
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, n - 1, n - 1), radius=RADIUS * k, fill=BG)
    w = STROKE * (1.35 if size <= 20 else 1.15 if size <= 32 else 1.0) * k
    for line in LINES:
        pts = [(x * k, y * k) for x, y in line]
        d.line(pts, fill=FG, width=round(w), joint="curve")
        for x, y in pts:                      # 圆头、圆角
            d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=FG)
    return img.resize((size, size), Image.LANCZOS)


def main(out=None):
    out = out or os.path.join(HERE, "app.ico")
    imgs = [draw(s) for s in SIZES]
    imgs[-1].save(out, format="ICO", sizes=[(s, s) for s in SIZES], append_images=imgs[:-1])
    return out


if __name__ == "__main__":
    print(main(sys.argv[1] if len(sys.argv) > 1 else None))
