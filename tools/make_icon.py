#!/usr/bin/env python3
"""Regenerate the 250 x 120 BeamNG app-picker thumbnail (requires Pillow)."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "mod/ui/modules/apps/UniversalMinimap/app.png"
SCALE = 3


def font(size: int):
    for candidate in ("C:/Windows/Fonts/segoeuib.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(candidate, size * SCALE)
        except OSError:
            pass
    return ImageFont.load_default()


def main():
    canvas = Image.new("RGB", (250 * SCALE, 120 * SCALE), "#101b23")
    draw = ImageDraw.Draw(canvas)

    def points(values):
        return [(round(x * SCALE), round(y * SCALE)) for x, y in values]

    def line(values, color, width):
        draw.line(points(values), fill=color, width=round(width * SCALE), joint="curve")

    for x in range(-30, 280, 30):
        line([(x, 0), (x + 48, 96)], "#20333d", 1)
    for y in range(0, 100, 24):
        line([(0, y), (250, y)], "#20333d", 1)

    roads = [
        [(-5, 68), (40, 68), (68, 39), (130, 39), (165, 10), (255, 10)],
        [(27, -5), (61, 27), (61, 71), (93, 102)],
        [(155, -5), (155, 62), (184, 84), (255, 84)],
        [(-5, 30), (48, 30), (79, 58), (132, 58), (168, 37), (255, 37)],
        [(115, -5), (115, 100)],
    ]
    for road in roads:
        line(road, "#0a131b", 7)
        line(road, "#4c6471", 4)

    route = [(124, 78), (124, 58), (132, 58), (168, 37), (210, 37)]
    line(route, "#12506a", 11)
    line(route, "#5bd6e8", 5)
    draw.ellipse((204 * SCALE, 31 * SCALE, 216 * SCALE, 43 * SCALE), fill="#5bd6e8")
    draw.ellipse((208 * SCALE, 35 * SCALE, 212 * SCALE, 39 * SCALE), fill="#18323f")

    arrow = [(124, 60), (114, 83), (124, 78), (134, 83)]
    draw.polygon(points(arrow), fill="#edfaff")
    line(arrow + [arrow[0]], "#164157", 1)

    draw.rounded_rectangle((9 * SCALE, 8 * SCALE, 53 * SCALE, 25 * SCALE), radius=5 * SCALE, fill="#0c202a")
    draw.ellipse((15 * SCALE, 14 * SCALE, 20 * SCALE, 19 * SCALE), fill="#63e2af")
    draw.text((25 * SCALE, 10 * SCALE), "LIVE", font=font(9), fill="#c1e5e9")
    draw.text((231 * SCALE, 10 * SCALE), "N", font=font(11), fill="#dcebf0")
    line([(235, 29), (235, 23)], "#dcebf0", 1)

    draw.rectangle((0, 96 * SCALE, 250 * SCALE, 120 * SCALE), fill="#0c151d")
    draw.rectangle((0, 96 * SCALE, 250 * SCALE, 97 * SCALE), fill="#304854")
    label_font = font(12)
    label = "UNIVERSAL MINIMAP"
    bbox = draw.textbbox((0, 0), label, font=label_font)
    label_width = bbox[2] - bbox[0]
    draw.text(((250 * SCALE - label_width) // 2, 100 * SCALE), label, font=label_font, fill="#e1f1f5")

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.resize((250, 120), Image.Resampling.LANCZOS).save(OUTPUT, optimize=True)
    print(f"Created {OUTPUT} (250 x 120)")


if __name__ == "__main__":
    main()
