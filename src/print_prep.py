"""Print files on this computer, and which shirt colors suit a design."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

import numpy as np
from PIL import Image

from src import db

# ── files ─────────────────────────────────────────────────────────────────────
# lineage.image_url holds "designs/<name>.png", next to the shop database, so the
# folder can be moved. Older products hold a web address instead.

def is_web(image: str) -> bool:
    return image.startswith(("https://", "http://"))


def design_location(image: str) -> str:
    """The web address, or the full path on this computer."""
    return image if is_web(image) else str((db.shop_path().parent / image).resolve())


def _write(name: str, data: bytes) -> Path:
    path = Path(design_location(f"designs/{name}"))
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_bytes(data)
    part.replace(path)      # never leave half a file under the final name
    return path


def save_design(lineage_id: str, data: bytes) -> str:
    """Store a print file and return what goes in image_url. A different picture
    gets a different name, so results of earlier checks can't apply to it."""
    name = f"{lineage_id}-{hashlib.sha256(data).hexdigest()[:12]}.png"
    _write(name, data)
    return f"designs/{name}"


def save_preview(lineage_id: str, data: bytes) -> Path:
    return _write(f"{lineage_id}-preview.png", data)


def load_design(image: str) -> bytes:
    if not is_web(image):
        return Path(design_location(image)).read_bytes()
    import requests

    r = requests.get(image, timeout=60)
    r.raise_for_status()
    return r.content


def on_white(data: bytes, size: int = 1536) -> bytes:
    """A copy on white, for anything that would show transparency as black."""
    img = Image.open(io.BytesIO(data)).convert("RGBA")
    img.thumbnail((size, size), Image.LANCZOS)
    flat = Image.new("RGBA", img.size, "white")
    flat.alpha_composite(img)
    buffer = io.BytesIO()
    flat.convert("RGB").save(buffer, "PNG")
    return buffer.getvalue()


# ── shirt colors ──────────────────────────────────────────────────────────────

# Approximate fabric colors. A color that is not listed is never dropped.
SHIRT_RGB = {
    "white": (255, 255, 255), "black": (20, 20, 20), "navy": (32, 42, 68),
    "dark heather": (66, 67, 72), "charcoal": (77, 77, 79), "forest green": (34, 62, 45),
    "maroon": (91, 32, 48), "royal": (30, 77, 160), "red": (200, 16, 46),
    "military green": (94, 98, 72), "sport grey": (151, 153, 155), "ash": (209, 211, 212),
    "sand": (202, 192, 177), "natural": (231, 222, 203), "light blue": (164, 200, 225),
    "light pink": (228, 198, 212),
}
MIN_CONTRAST = 1.5        # below this ratio, ink and fabric look the same
MAX_HIDDEN_SHARE = 0.15   # share of the ink that may disappear


def luminance(rgb) -> np.ndarray:
    c = np.asarray(rgb, np.float64) / 255
    c = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return c @ np.array([0.2126, 0.7152, 0.0722])


def readable_colors(data: bytes, colors: list[str]) -> list[str]:
    """The shirt colors on which this design can be seen. Black lettering, for
    example, disappears on a black shirt once its background is gone."""
    colors = [c.strip() for c in colors if c.strip()]
    img = Image.open(io.BytesIO(data)).convert("RGBA").resize((512, 512), Image.NEAREST)
    pixels = np.asarray(img).reshape(-1, 4)
    ink = pixels[pixels[:, 3] > 128][:, :3]
    if len(ink) == 0 or len(ink) == len(pixels):
        return colors  # blank, or still has its background: judged elsewhere
    art = luminance(ink)

    def readable(color: str) -> bool:
        rgb = SHIRT_RGB.get(color.lower())
        if rgb is None:
            return True
        shirt = luminance(rgb)
        contrast = (np.maximum(art, shirt) + 0.05) / (np.minimum(art, shirt) + 0.05)
        return (contrast < MIN_CONTRAST).mean() <= MAX_HIDDEN_SHARE

    return [c for c in colors if readable(c)]


def sellable_colors(data: bytes, colors: list[str], svg: str | None = None) -> list[str]:
    """The shirt colors to offer. With the drawing at hand, every line of text must be
    readable too: a small black line can vanish from an otherwise visible design."""
    fits = readable_colors(data, colors)
    if not svg or not fits:
        return fits
    from src import drawing

    return drawing.review(svg, fits).readable_on
