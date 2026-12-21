"""生成应用图标 assets/app.ico + assets/app.png。

设计：小红书风格的正红色圆角方块 + 白色下箭头（下载）。
纯 PIL 绘制，无外部素材，改色/改形状后重跑本脚本即可。

用法：
    python tools/make_icon.py
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

BASE = 1024          # 逻辑尺寸
SS = 3               # 超采样倍数（抗锯齿）
S = BASE * SS

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "assets"

RED_TOP = (255, 59, 90)
RED_BOTTOM = (222, 16, 48)
WHITE = (255, 255, 255, 255)


def _lerp(a: int, b: int, t: float) -> int:
    return int(round(a + (b - a) * t))


def _gradient(size: int) -> Image.Image:
    """竖直线性渐变。"""
    img = Image.new("RGB", (1, size))
    px = img.load()
    for y in range(size):
        t = y / max(1, size - 1)
        px[0, y] = (
            _lerp(RED_TOP[0], RED_BOTTOM[0], t),
            _lerp(RED_TOP[1], RED_BOTTOM[1], t),
            _lerp(RED_TOP[2], RED_BOTTOM[2], t),
        )
    return img.resize((size, size), Image.BICUBIC)


def _rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size - 1, size - 1), radius=radius, fill=255
    )
    return mask


def build_icon() -> Image.Image:
    canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    mask = _rounded_mask(S, int(S * 0.225))

    bg = _gradient(S).convert("RGBA")
    canvas.paste(bg, (0, 0), mask)

    draw = ImageDraw.Draw(canvas)

    # 白色下载箭头：竖杆 + 三角头 + 底托
    stem_w = int(S * 0.135)
    stem_x0 = (S - stem_w) // 2
    stem_y0 = int(S * 0.215)
    stem_y1 = int(S * 0.505)
    draw.rounded_rectangle(
        (stem_x0, stem_y0, stem_x0 + stem_w, stem_y1),
        radius=int(stem_w * 0.30),
        fill=WHITE,
    )

    head_y = int(S * 0.455)
    draw.polygon(
        [
            (int(S * 0.285), head_y),
            (int(S * 0.715), head_y),
            (int(S * 0.5), int(S * 0.685)),
        ],
        fill=WHITE,
    )

    bar_y0 = int(S * 0.745)
    bar_y1 = int(S * 0.805)
    draw.rounded_rectangle(
        (int(S * 0.285), bar_y0, int(S * 0.715), bar_y1),
        radius=int((bar_y1 - bar_y0) / 2),
        fill=WHITE,
    )

    # 小尺寸下箭头偏细，整体再放大一点点视觉重量
    canvas = canvas.resize((BASE, BASE), Image.LANCZOS)
    return canvas


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    icon = build_icon()

    png_path = OUT_DIR / "app.png"
    icon.save(png_path, format="PNG")

    base256 = icon.resize((256, 256), Image.LANCZOS)
    ico_path = OUT_DIR / "app.ico"
    base256.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )

    print(f"PNG -> {png_path} ({png_path.stat().st_size} bytes)")
    print(f"ICO -> {ico_path} ({ico_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
