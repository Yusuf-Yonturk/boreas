#!/usr/bin/env python3
"""Draw the theme pictures under docs/ from real screenshots of the window.

    tools/theme-art.py [OUTDIR] [fan] [slices] [wall]

With no picture named, all three are drawn. OUTDIR defaults to docs/.
The screenshots come from tools/theme-preview.py (sample data, no service needed),
so a new theme appears in the pictures the next time this runs.
The texts, the themes each picture uses and the sizes are the constants below.

Needs Pillow and numpy besides PySide6 (not needed to run Boreas itself).
"""

import argparse
import json
import math
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FONTS = Path("/usr/share/fonts/noto")  # Noto Sans, the font of the window itself

# The texts on the pictures.
NAME = "Boreas"
FAN_LINE = "60 themes"
SLICES_LINE = "One window, 60 themes"
# The wall is the picture the README shows, so it has its text in each README language:
# headline lines, then the lines under it. docs/themes-wall.jpg is "en", the others themes-wall.<language>.jpg.
WALL_TEXT = {
    "en": (("60 themes", "for one small", "window."),
           ("Control your ASUS ROG or TUF laptop on Linux.", "Free and open source.")),
    "tr": (("Tek küçük", "pencereye", "60 tema."),
           ("ASUS ROG ya da TUF dizüstünüzü", "Linux'ta yönetin. Özgür ve açık kaynak.")),
}
WALL_LINK = "yusufyonturk.com/boreas"

# The themes on the fan, left to right, and in the sliced window, top to bottom.
# The sliced window needs themes whose window has the same height: the rows must meet at the cuts.
FAN_THEMES = ("paper", "mint", "glacier", "aurora", "pine", "tokyo-night", "rog", "mountain-dusk",
              "synthwave", "cyberpunk", "coral")
SLICE_THEMES = ("tokyo-night", "mint", "glacier", "mountain-dusk", "coral", "synthwave", "aurora", "cyberpunk")

INK, DIM, LINK = "#e9edf7", "#8f9ab3", "#7fb2ff"
NIGHT = (10, 13, 19)


def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    path = FONTS / f"NotoSans-{weight}.ttf"
    if not path.is_file():
        sys.exit(f"{path} is missing: install Noto Sans (noto-fonts) or point FONTS at it")
    return ImageFont.truetype(str(path), size)


def screenshots(folder: Path) -> None:
    """Every theme at 2x. The offscreen screen is made tall enough for the whole window:
    on the default one a 2x window is cut to half its height."""
    screen = folder / "screen.json"
    screen.write_text(json.dumps({"screens": [{"name": "art", "x": 0, "y": 0, "width": 1920, "height": 2400,
                                               "logicalDpi": 96, "logicalBaseDpi": 96, "dpr": 1}]}))
    env = dict(os.environ, QT_QPA_PLATFORM=f"offscreen:configfile={screen}", QT_SCALE_FACTOR="2")
    subprocess.run([sys.executable, str(ROOT / "tools/theme-preview.py"), str(folder)], env=env, check=True,
                   stdout=subprocess.DEVNULL)


def logo(size: int) -> Image.Image:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer
    app = QGuiApplication.instance() or QGuiApplication([])
    image = QImage(size, size, QImage.Format.Format_RGBA8888)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    QSvgRenderer(str(ROOT / "data/boreas.svg")).render(painter)
    painter.end()
    picture = Image.frombytes("RGBA", (size, size), bytes(image.constBits())[:size * size * 4])
    del app
    return picture


def night(w: int, h: int, wind: bool = True) -> Image.Image:
    """The dark behind every picture: a little lighter at the top, with thin streaks of wind."""
    bg = Image.new("RGB", (w, h), "#0c0f15")
    top = Image.linear_gradient("L").resize((w, h)).point(lambda v: 255 - v)
    bg = Image.composite(Image.new("RGB", (w, h), "#171d2a"), bg, top.point(lambda v: v * 0.8))
    if wind:
        rng = random.Random(7)
        streaks = Image.new("L", (w, h), 0)
        draw = ImageDraw.Draw(streaks)
        for _ in range(90):
            x, y, length = rng.uniform(-400, w), rng.uniform(-100, h), rng.uniform(300, 1300)
            draw.line((x, y, x + length, y + length * 0.16), fill=rng.randint(30, 110), width=rng.choice((1, 1, 2, 3)))
        streaks = streaks.filter(ImageFilter.GaussianBlur(2.2))
        fade = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h))
        streaks = ImageChops.multiply(streaks, fade.point(lambda v: 60 + v * 0.75))
        bg = Image.composite(Image.new("RGB", (w, h), "#9fb4d8"), bg, streaks.point(lambda v: v * 0.42))
    return bg


def pane(shot: Image.Image, w: int, h: int, radius: int, rim: int = 64) -> Image.Image:
    """A screenshot as a rounded pane with a thin light edge."""
    card = shot.convert("RGBA").resize((w, h), Image.LANCZOS)
    s = 4
    mask = Image.new("L", (w * s, h * s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * s - 1, h * s - 1), radius * s, fill=255)
    edge = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
    ImageDraw.Draw(edge).rounded_rectangle((s, s, w * s - s - 1, h * s - s - 1), (radius - 1) * s,
                                           outline=(255, 255, 255, rim), width=2 * s)
    card.alpha_composite(edge.resize((w, h), Image.LANCZOS))
    card.putalpha(mask.resize((w, h), Image.LANCZOS))
    return card


def fan(shots: Path, plain: bool) -> Image.Image:
    """The windows held like a hand of cards, each one over the one to its left."""
    w, h = 3200, 2000
    cards = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    colours = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    pivot, radius, spread, width, pad = (w / 2, 2010), 1700, 112, 470, 160
    for i, name in enumerate(FAN_THEMES):
        angle = -spread / 2 + spread * i / (len(FAN_THEMES) - 1)
        shot = Image.open(shots / f"{name}.png")
        height = round(shot.height * width / shot.width)
        tile = Image.new("RGBA", (width + 2 * pad, height + 2 * pad), (0, 0, 0, 0))
        tile.alpha_composite(pane(shot, width, height, 30, 70), (pad, pad))
        shade = Image.new("L", tile.size, 0)
        ImageDraw.Draw(shade).rounded_rectangle((pad - 4, pad + 24, pad + width + 4, pad + height + 44), 34, fill=200)
        shadow = Image.new("RGBA", tile.size, (2, 4, 10, 255))
        shadow.putalpha(shade.filter(ImageFilter.GaussianBlur(40)))
        r = math.radians(angle)
        cx = pivot[0] + (radius - height / 2) * math.sin(r)
        cy = pivot[1] - (radius - height / 2) * math.cos(r)
        for layer, piece in ((cards, shadow), (cards, tile), (colours, tile)):
            turned = piece.rotate(-angle, resample=Image.BICUBIC, expand=True)
            layer.alpha_composite(turned, (round(cx - turned.width / 2), round(cy - turned.height / 2)))
    spill = colours.filter(ImageFilter.GaussianBlur(150))  # each theme's colour in the dark around it
    spill.putalpha(spill.getchannel("A").point(lambda v: v * 0.55))
    canvas = night(w, h).convert("RGBA")
    canvas.alpha_composite(spill, (0, 70))
    canvas.alpha_composite(cards)
    if not plain:
        draw = ImageDraw.Draw(canvas)
        draw.text((w / 2, 1800), NAME, font=font("Bold", 132), fill=INK, anchor="ms")
        draw.text((w / 2, 1885), FAN_LINE, font=font("Regular", 52), fill=DIM, anchor="ms")
    return canvas.convert("RGB")


def slices(shots: Path, plain: bool) -> Image.Image:
    """One window cut into slanted bands, each band in another theme."""
    w, h = 3200, 2000
    pictures = [Image.open(shots / f"{name}.png").convert("RGB") for name in SLICE_THEMES]
    if len({picture.size for picture in pictures}) != 1:
        sys.exit("The themes in SLICE_THEMES do not all have the same window size: " +
                 ", ".join(f"{name} {picture.size}" for name, picture in zip(SLICE_THEMES, pictures)))
    sw, sh = pictures[0].size
    window = Image.new("RGB", (sw, sh))
    slope = -0.16
    lift = abs(slope) * sw / 2
    count = len(pictures)
    cuts = [(-lift - 1) + (sh + 2 * lift + 2) * i / count for i in range(count + 1)]
    seams = Image.new("L", (sw, sh), 0)
    for i, picture in enumerate(pictures):
        top, bottom = cuts[i], cuts[i + 1]
        band = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(band).polygon([(0, top - slope * sw / 2), (sw, top + slope * sw / 2),
                                      (sw, bottom + slope * sw / 2), (0, bottom - slope * sw / 2)], fill=255)
        window.paste(picture, (0, 0), band)
        if i:
            ImageDraw.Draw(seams).line((0, top - slope * sw / 2, sw, top + slope * sw / 2), fill=255, width=3)
    window = Image.composite(Image.new("RGB", (sw, sh), "#ffffff"), window,
                             seams.filter(ImageFilter.GaussianBlur(0.8)).point(lambda v: v * 0.55))
    ww, wh = round(sw * 1.16), round(sh * 1.16)
    x, y = ((w - ww) // 2 if plain else 1820), (h - wh) // 2
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    layer.alpha_composite(pane(window, ww, wh, 34), (x, y))
    canvas = night(w, h).convert("RGBA")
    spill = layer.filter(ImageFilter.GaussianBlur(170))
    spill.putalpha(spill.getchannel("A").point(lambda v: v * 0.6))
    canvas.alpha_composite(spill)
    shade = Image.new("L", (w, h), 0)
    ImageDraw.Draw(shade).rounded_rectangle((x - 6, y + 30, x + ww + 6, y + wh + 56), 40, fill=210)
    shadow = Image.new("RGBA", (w, h), (2, 4, 10, 255))
    shadow.putalpha(shade.filter(ImageFilter.GaussianBlur(46)))
    canvas.alpha_composite(shadow)
    canvas.alpha_composite(layer)
    if not plain:
        draw = ImageDraw.Draw(canvas)
        draw.text((340, 1010), NAME, font=font("Bold", 250), fill=INK, anchor="ls")
        draw.text((352, 1130), SLICES_LINE, font=font("Regular", 74), fill=DIM, anchor="ls")
    return canvas.convert("RGB")


def wall(shots: Path, plain: bool, language: str = "en") -> Image.Image:
    """Every theme on one wall that runs back into the dark, with the advertisement text on the left."""
    w, h, oversample = 3200, 1800, 1.5
    cw, ch = round(w * oversample), round(h * oversample)
    names = sorted(path.stem for path in shots.glob("*.png") if path.stem not in ("light", "dark"))
    random.Random(11).shuffle(names)
    tw, th, gap, columns, rows = 445, 742, 44, 13, 7
    ww, wh = columns * (tw + gap), rows * (th + gap) + (th + gap) // 2
    flat = Image.new("RGBA", (ww, wh), (0, 0, 0, 0))
    k = 0
    for column in range(columns):
        for row in range(-1, rows + 1):
            tile = pane(Image.open(shots / f"{names[k % len(names)]}.png"), tw, th, 22, 60)
            k += 1
            flat.paste(tile, (column * (tw + gap), row * (th + gap) + (column % 2) * (th + gap) // 2), tile)

    def seen(x, y):
        """Where a point of the wall lands: the wall is turned, laid back and looked at from the front."""
        x, y = x - ww / 2, y - wh / 2
        turn = math.radians(-27)
        x, y = x * math.cos(turn) - y * math.sin(turn), x * math.sin(turn) + y * math.cos(turn)
        lean = math.radians(52)
        y, z = y * math.cos(lean), y * math.sin(lean)
        scale = 2650 * oversample / (6200 - z)
        return cw * (0.72 if not plain else 0.5) + x * scale, ch * 0.44 + y * scale

    corners = [(0, 0), (ww, 0), (ww, wh), (0, wh)]
    a, b = [], []
    for (x, y), (sx, sy) in zip((seen(*corner) for corner in corners), corners):  # Pillow maps output to input
        a += [[x, y, 1, 0, 0, 0, -sx * x, -sx * y], [0, 0, 0, x, y, 1, -sy * x, -sy * y]]
        b += [sx, sy]
    plane = flat.transform((cw, ch), Image.PERSPECTIVE, tuple(np.linalg.solve(np.array(a, float), np.array(b, float))),
                           Image.BICUBIC).resize((w, h), Image.LANCZOS)
    canvas = Image.new("RGBA", (w, h), NIGHT + (255,))
    glow = plane.filter(ImageFilter.GaussianBlur(90))
    glow.putalpha(glow.getchannel("A").point(lambda v: v * 0.5))
    canvas.alpha_composite(glow)
    far = Image.linear_gradient("L").resize((w, h)).point(lambda v: max(0, 255 - v * 2.6))  # the far tiles go soft
    canvas.alpha_composite(Image.composite(plane.filter(ImageFilter.GaussianBlur(5)), plane, far))
    dark = Image.linear_gradient("L").resize((w, h)).point(lambda v: max(0, 150 - v * 3))
    dark = ImageChops.lighter(dark, Image.linear_gradient("L").resize((w, h)).point(lambda v: max(0, (v - 205) * 4)))
    if not plain:  # the dark the text stands in
        left = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h))
        dark = ImageChops.lighter(dark, left.point(
            lambda v: 255 if v < 92 else (0 if v > 168 else int(255 * (1 - (v - 92) / 76) ** 1.6))))
    canvas = Image.composite(Image.new("RGBA", (w, h), NIGHT + (255,)), canvas, dark)
    if not plain:
        draw = ImageDraw.Draw(canvas)
        x = 200
        canvas.alpha_composite(logo(104), (x, 232))
        draw.text((x + 132, 306), NAME, font=font("Bold", 70), fill=INK, anchor="ls")
        headline, body = WALL_TEXT[language]
        for i, line in enumerate(headline):
            draw.text((x - 8, 720 + i * 208), line, font=font("Black", 196), fill="#f3f5fb", anchor="ls")
        for i, line in enumerate(body):
            draw.text((x, 1290 + i * 82), line, font=font("Regular", 58), fill="#a9b3c9", anchor="ls")
        draw.text((x, 1560), WALL_LINK, font=font("Medium", 50), fill=LINK, anchor="ls")
    return canvas.convert("RGB")


PICTURES = {"fan": fan, "slices": slices, "wall": wall}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("outdir", type=Path, nargs="?", default=ROOT / "docs", metavar="OUTDIR")
    parser.add_argument("pictures", nargs="*", choices=[*PICTURES, []], metavar="picture")
    args = parser.parse_args()
    if str(args.outdir) in PICTURES:  # "theme-art.py wall": the first word is a picture, not a folder
        args.pictures.insert(0, str(args.outdir))
        args.outdir = ROOT / "docs"
    args.outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="boreas-theme-art-") as scratch:
        shots = Path(scratch)
        screenshots(shots)
        for name in args.pictures or PICTURES:
            for plain in (False, True):
                path = args.outdir / f"themes-{name}{'-plain' if plain else ''}.jpg"
                PICTURES[name](shots, plain).save(path, quality=90)
                print(path)
            if name == "wall":
                for language in WALL_TEXT:
                    if language != "en":
                        path = args.outdir / f"themes-wall.{language}.jpg"
                        wall(shots, False, language).save(path, quality=90)
                        print(path)


if __name__ == "__main__":
    main()
