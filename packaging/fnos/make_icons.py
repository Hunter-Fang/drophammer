"""生成 FPK 图标（先画 1024 再缩到 256/64，边缘更干净）。"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent / "assets"
OUT.mkdir(parents=True, exist_ok=True)

S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 圆角底：竖向渐变蓝
top, bottom = (59, 130, 246), (29, 78, 216)
grad = Image.new("RGBA", (S, S), (0, 0, 0, 0))
gd = ImageDraw.Draw(grad)
for y in range(S):
    t = y / (S - 1)
    c = tuple(int(top[i] * (1 - t) + bottom[i] * t) for i in range(3)) + (255,)
    gd.line([(0, y), (S, y)], fill=c)
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=230, fill=255)
img.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(img)

# 白色「追」字
font = None
for fp in (r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
    try:
        font = ImageFont.truetype(fp, 600)
        break
    except Exception:
        continue
if font is None:
    font = ImageFont.load_default()
d.text((S // 2, S // 2 - 40), "追", font=font, fill=(255, 255, 255, 255), anchor="mm")

# 右下角绿色圆点（追新）
cx, cy, r = 800, 800, 96
d.ellipse([cx - r - 18, cy - r - 18, cx + r + 18, cy + r + 18], fill=(30, 58, 138, 255))
d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(52, 211, 153, 255))

for size, name in ((256, "icon_256.png"), (64, "icon_64.png")):
    img.resize((size, size), Image.LANCZOS).save(OUT / name, "PNG")
    print("wrote", OUT / name)
