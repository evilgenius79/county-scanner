"""Make the picture shown when a link to the site is shared (1200x630), with the site's own name on it.

    python tools/make_share_image.py                 # name, subtitle and address come from config.yaml
    python tools/make_share_image.py --out data/share.png

Needs Pillow (pip install pillow). Then point config.yaml at the file:  server.share_image: "data/share.png"
"""
import argparse
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scanner_server.config import load_config  # noqa: E402

FONTS = {  # bold, regular: first one found is used
    True: ("C:/Windows/Fonts/segoeuib.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
           "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    False: ("C:/Windows/Fonts/segoeui.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf"),
}


def font(size: int, bold: bool = False):
    from PIL import ImageFont
    for path in FONTS[bold]:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def draw(title_top: str, title_bottom: str, subtitle: str, address: str):
    from PIL import Image, ImageDraw
    w, h, s = 1200, 630, 2                              # drawn at twice the size, then reduced, for smooth edges
    im = Image.new("RGB", (w * s, h * s), "#0b0f14")
    d = ImageDraw.Draw(im)
    for x in range(0, w * s, 4):                         # a soft glow behind the mark
        t = max(0.0, 1 - x / (w * s * 0.75))
        d.rectangle([x, 0, x + 4, h * s], fill=(int(11 + 9 * t), int(15 + 22 * t), int(20 + 34 * t)))
    cx, cy = 250 * s, 315 * s
    for r, colour in ((70, "#4fc3f7"), (118, "#3aa0d0"), (166, "#ffb74d")):
        for a0 in (-52, 128):
            d.arc([cx - r * s, cy - r * s, cx + r * s, cy + r * s], a0, a0 + 104, fill=colour, width=12 * s)
            for a in (a0, a0 + 104):                     # round ends
                m = (r - 6) * s                          # the stroke is drawn inward from the radius
                ex, ey = cx + m * math.cos(math.radians(a)), cy + m * math.sin(math.radians(a))
                d.ellipse([ex - 6 * s, ey - 6 * s, ex + 6 * s, ey + 6 * s], fill=colour)
    d.ellipse([cx - 28 * s, cy - 28 * s, cx + 28 * s, cy + 28 * s], fill="#4fc3f7")
    x = 470 * s
    size = 104
    while size > 48 and d.textlength(title_top, font=font(size * s, True)) > (w - 470 - 50) * s:
        size -= 4
    y = 230 * s if title_bottom else 270 * s
    d.text((x, y), title_top, font=font(size * s, True), fill="#eef3f8", anchor="ls")
    if title_bottom:
        d.text((x, y + int(size * 1.08) * s), title_bottom, font=font(size * s, True), fill="#4fc3f7", anchor="ls")
        y += int(size * 1.08) * s
    if subtitle:
        d.text((x, y + 78 * s), subtitle, font=font(30 * s), fill="#93a1b3", anchor="ls")
    if address:
        d.text((x, y + 128 * s), address, font=font(30 * s), fill="#ffb74d", anchor="ls")
    d.rectangle([0, (h - 10) * s, w * s, h * s], fill="#4fc3f7")
    return im.resize((w, h), Image.LANCZOS)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(ROOT / "data" / "share.png"))
    ap.add_argument("--name"); ap.add_argument("--subtitle"); ap.add_argument("--address")
    a = ap.parse_args()
    cfg = load_config(ROOT / "config.yaml")
    name = a.name if a.name is not None else cfg.server.site_name
    words = name.split()
    top, bottom = (" ".join(words[:-1]), words[-1]) if len(words) > 1 else (name, "")
    address = a.address if a.address is not None else cfg.server.public_url.split("://")[-1].rstrip("/")
    try:
        im = draw(top, bottom, a.subtitle if a.subtitle is not None else cfg.server.site_subtitle, address)
    except ImportError:
        raise SystemExit("This needs Pillow:  pip install pillow")
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out, optimize=True)
    print(f"wrote {out}. In config.yaml set  server.share_image: \"{out.relative_to(ROOT).as_posix() if out.is_relative_to(ROOT) else out}\"")


if __name__ == "__main__":
    main()
