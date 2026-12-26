#!/usr/bin/env python3
"""Generate the Discord Rich Presence art for the Bionic bridge.

Produces (upload these to your Discord application under
Rich Presence -> Art Assets, using the file names without ".png"):

    bionic.png  1024x1024  large image
    cloud.png    512x512   small badge for cloud models
    local.png    512x512   small badge for local (GGUF) models

Requires Pillow and numpy:  pip install pillow numpy
"""

import os

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
SS = 2048  # supersampling size

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\seguibl.ttf",
    r"C:\Windows\Fonts\ariblk.ttf",
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]


def find_font(size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def diagonal_gradient(size: int, color_a, color_b, angle: float = 0.35) -> Image.Image:
    xs = np.linspace(0, 1, size)
    ys = np.linspace(0, 1, size)
    x, y = np.meshgrid(xs, ys)
    t = np.clip(x * (1 - angle) + y * angle, 0, 1)[..., None]
    a = np.array(color_a, dtype=np.float64)
    b = np.array(color_b, dtype=np.float64)
    return Image.fromarray((a * (1 - t) + b * t).astype(np.uint8), "RGB")


def rounded_mask(size: int, radius: int, inset: int = 0) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [inset, inset, size - 1 - inset, size - 1 - inset], radius=radius, fill=255
    )
    return mask


def circle_mask(size: int, inset: int = 0) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse([inset, inset, size - 1 - inset, size - 1 - inset], fill=255)
    return mask


def spark(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, color) -> None:
    k = 0.16
    draw.polygon(
        [
            (cx, cy - r),
            (cx + k * r, cy - k * r),
            (cx + r, cy),
            (cx + k * r, cy + k * r),
            (cx, cy + r),
            (cx - k * r, cy + k * r),
            (cx - r, cy),
            (cx - k * r, cy - k * r),
        ],
        fill=color,
    )


def make_large() -> Image.Image:
    base = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    gradient = diagonal_gradient(SS, (109, 40, 217), (8, 145, 178))  # violet -> cyan
    base.paste(gradient, (0, 0), rounded_mask(SS, 430))

    sheen = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    ImageDraw.Draw(sheen).ellipse(
        [-SS * 0.35, -SS * 0.55, SS * 0.75, SS * 0.35], fill=(255, 255, 255, 40)
    )
    base.alpha_composite(sheen.filter(ImageFilter.GaussianBlur(90)))

    font = find_font(1300)
    shadow = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).text(
        (SS // 2, SS // 2 + 46), "B", font=font, fill=(0, 0, 0, 130), anchor="mm"
    )
    base.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(38)))
    ImageDraw.Draw(base).text(
        (SS // 2, SS // 2 + 24), "B", font=font, fill=(255, 255, 255, 255), anchor="mm"
    )

    glow = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    spark(ImageDraw.Draw(glow), SS * 0.80, SS * 0.20, 165, (167, 243, 208, 255))
    base.alpha_composite(glow.filter(ImageFilter.GaussianBlur(30)))
    spark(ImageDraw.Draw(base), SS * 0.80, SS * 0.20, 110, (167, 243, 208, 255))

    return base.resize((1024, 1024), Image.LANCZOS)


def make_badge(path: str, color_a, color_b, glyph: str) -> None:
    size = 1024
    base = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gradient = diagonal_gradient(size, color_a, color_b, angle=0.4)
    base.paste(gradient, (0, 0), circle_mask(size, 40))
    d = ImageDraw.Draw(base)
    d.ellipse([40, 40, size - 41, size - 41], outline=(255, 255, 255, 70), width=10)

    glyph_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    g = ImageDraw.Draw(glyph_layer)
    white = (255, 255, 255, 255)
    if glyph == "cloud":
        g.ellipse([250, 420, 520, 690], fill=white)
        g.ellipse([390, 300, 700, 610], fill=white)
        g.ellipse([540, 400, 790, 650], fill=white)
        g.rounded_rectangle([250, 520, 790, 700], radius=90, fill=white)
    else:  # chip
        body = [350, 350, 674, 674]
        for pos in (440, 560):
            g.rounded_rectangle([pos, 270, pos + 44, 360], radius=14, fill=white)
            g.rounded_rectangle([pos, 664, pos + 44, 754], radius=14, fill=white)
            g.rounded_rectangle([270, pos, 360, pos + 44], radius=14, fill=white)
            g.rounded_rectangle([664, pos, 754, pos + 44], radius=14, fill=white)
        g.rounded_rectangle(body, radius=70, fill=white)
        g.rounded_rectangle([420, 420, 604, 604], radius=30, fill=(0, 0, 0, 0))
        g.rounded_rectangle([420, 420, 604, 604], radius=30, outline=white, width=30)

    shadow = glyph_layer.filter(ImageFilter.GaussianBlur(14))
    shadow.putalpha(shadow.getchannel("A").point(lambda a: int(a * 0.35)))
    base.alpha_composite(shadow, (0, 6))
    base.alpha_composite(glyph_layer)

    base.resize((512, 512), Image.LANCZOS).save(path)


def main() -> None:
    make_large().save(os.path.join(HERE, "bionic.png"))
    make_badge(os.path.join(HERE, "cloud.png"), (56, 189, 248), (37, 99, 235), "cloud")
    make_badge(os.path.join(HERE, "local.png"), (52, 211, 153), (5, 150, 105), "chip")
    print("Wrote bionic.png, cloud.png, local.png to", HERE)


if __name__ == "__main__":
    main()
