"""Draw the Universal Minimap app icon at Windows shortcut and launcher sizes."""

from pathlib import Path

from PIL import Image, ImageDraw


def main():
    image = Image.new("RGBA", (256, 256))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((6, 6, 249, 249), radius=53, fill="#0c1825", outline="#375568", width=6)
    draw.rounded_rectangle((24, 24, 231, 231), radius=39, fill="#102535")
    draw.line([(48, 183), (80, 157), (116, 157), (160, 179), (203, 147)],
              fill="#2a5263", width=14, joint="curve")
    draw.line([(51, 108), (84, 108), (114, 74), (157, 74), (201, 42)],
              fill="#3a6878", width=13, joint="curve")
    draw.line([(57, 200), (87, 174), (122, 174), (158, 194), (199, 194)],
              fill="#254454", width=8, joint="curve")
    draw.polygon([(134, 48), (193, 196), (131, 164), (67, 196)], fill="#071520")
    draw.polygon([(134, 55), (183, 184), (131, 158), (77, 184)], fill="#68e2d3")
    draw.polygon([(134, 55), (131, 158), (77, 184)], fill="#b8fff2")
    output = Path(__file__).resolve().parents[1] / "overlay" / "Universal Minimap.ico"
    image.save(output, sizes=[(size, size) for size in (16, 20, 24, 32, 40, 48, 64, 128, 256)])


if __name__ == "__main__":
    main()
