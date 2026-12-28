"""生成 FPK 图标：吉祥物「锤锤」（与 app/static/index.html 里的 SVG 同一套几何）。

画法：1024 画布 → 缩到 256/64（边缘更干净）。需要 Pillow：pip install pillow
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent / "assets"
OUT.mkdir(parents=True, exist_ok=True)

S = 1024
SCALE = S / 130.0            # 吉祥物 viewBox 是 120 单位，留一点边距
CX, CY = S / 2, S / 2
BODY_DY = -16                # 与前端 svgMarkup 的 translate(0 -16) 一致

PAPER = (246, 247, 249, 255)
BORDER = (230, 232, 236, 255)
ACCENT = (226, 86, 15, 255)


def pt(x: float, y: float) -> tuple[float, float]:
    """身体坐标（锤头中心为原点）→ 画布坐标。"""
    return (CX + x * SCALE, CY + (y + BODY_DY) * SCALE)


def rounded_rect(draw: ImageDraw.ImageDraw, cx: float, cy: float, hw: float, hh: float, r: float, fill):
    x0, y0 = pt(cx - hw, cy - hh)
    x1, y1 = pt(cx + hw, cy + hh)
    draw.rounded_rectangle([x0, y0, x1, y1], radius=r * SCALE, fill=fill)


def quad(p0, p1, p2, n: int = 24):
    out = []
    for i in range(n + 1):
        t = i / n
        a, b, c = (1 - t) ** 2, 2 * (1 - t) * t, t * t
        out.append((a * p0[0] + b * p1[0] + c * p2[0], a * p0[1] + b * p1[1] + c * p2[1]))
    return out


def eye_polygon(w: float, top: float, bottom: float, x: float, y: float, rot_deg: float):
    """叶形眼睛：上下两条二次曲线围成，与前端 eyePath() 相同。"""
    pts = quad((-w / 2, 0), (0, top), (w / 2, 0)) + quad((w / 2, 0), (0, bottom), (-w / 2, 0))
    a = math.radians(rot_deg)
    ca, sa = math.cos(a), math.sin(a)
    return [pt(x + px * ca - py * sa, y + px * sa + py * ca) for px, py in pts]


img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 底：纸色圆角方块 + 细边（浅色桌面上也有轮廓）
d.rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 0.22), fill=PAPER, outline=BORDER, width=6)

# 身体：锤头 ∪ 锤柄
rounded_rect(d, 0, 0, 44, 27, 13, ACCENT)
rounded_rect(d, 0, 43, 10, 17, 9, ACCENT)

# 眼睛：镂空成纸色（前端是 mask 上的洞，这里直接画成纸色）
for side in (-1, 1):
    d.polygon(eye_polygon(11, -22, 22, side * 17, -4, side * 8), fill=PAPER)

for size, name in ((256, "icon_256.png"), (64, "icon_64.png")):
    img.resize((size, size), Image.LANCZOS).save(OUT / name, "PNG")
    print("wrote", OUT / name)
