"""Draws packaging/jarvis.ico: the ring and dot of the app's own logo. Needs Pillow; run again only to change it."""
from pathlib import Path

from PIL import Image, ImageDraw

S = 1024
im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.rounded_rectangle((0, 0, S - 1, S - 1), 220, fill=(26, 26, 24, 255))
d.ellipse((190, 190, S - 190, S - 190), outline=(79, 209, 224, 255), width=80)
d.ellipse((400, 400, S - 400, S - 400), fill=(79, 209, 224, 255))
im.save(Path(__file__).with_name("jarvis.ico"), sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])
