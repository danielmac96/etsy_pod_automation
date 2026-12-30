"""Turn a generated design into a print file: transparent background, 4x size.

Runs locally and costs nothing. It suits this shop's flat, bold art on a light
background, and works like screen printing: whatever is the color of the
background becomes bare shirt, including the inside of letters.

Upscaling makes edges smooth at print size. It can't add detail that the
generator did not draw.
"""
from __future__ import annotations

import io

import numpy as np
from PIL import Image

TARGET_PIXELS = 4096
# Difference from the background (0-255) where ink starts and is fully solid.
_INK_START, _INK_SOLID = 24, 80


class CannotPrepare(ValueError):
    """The image has no plain light background to remove."""


def _background(rgb: np.ndarray) -> np.ndarray:
    """Estimate the background at every pixel. Generated "white" is often a soft
    gray vignette, so fit a smooth surface instead of assuming one color."""
    step = max(1, rgb.shape[0] // 256)
    small = rgb[::step, ::step]
    h, w, _ = small.shape

    def terms(rows, cols):
        y, x = np.meshgrid(np.linspace(-1, 1, rows), np.linspace(-1, 1, cols), indexing="ij")
        return np.stack([x**i * y**j for i in range(5) for j in range(5 - i)], axis=-1)

    basis = terms(h, w).reshape(-1, 15)
    pixels = small.reshape(-1, 3)
    edge = np.zeros((h, w), bool)
    margin = max(2, h // 40)
    edge[:margin] = edge[-margin:] = edge[:, :margin] = edge[:, -margin:] = True

    light = (pixels.min(axis=1) > 150) & (np.ptp(pixels, axis=1) < 24)
    if light[edge.ravel()].mean() < 0.9:
        raise CannotPrepare("the edges of the image are not a plain light background")
    keep = light
    for _ in range(6):
        fit, *_ = np.linalg.lstsq(basis[keep], pixels[keep], rcond=None)
        keep = light & (np.abs(pixels - basis @ fit).max(axis=1) < 10)
        if keep.mean() < 0.05:
            raise CannotPrepare("no even background was found")
    full = terms(rgb.shape[0], rgb.shape[1]) @ fit
    return np.clip(full, 1, 255).astype(np.float32)


def _drop_smudges(alpha: np.ndarray) -> np.ndarray:
    """Clear faint marks that touch no solid ink, such as a seam left by the
    background. Pale areas inside the artwork touch solid ink and stay."""
    step = max(1, max(alpha.shape) // 512)
    rows, cols = (-(-n // step) for n in alpha.shape)
    padded = np.pad(alpha, ((0, rows * step - alpha.shape[0]), (0, cols * step - alpha.shape[1])))
    peak = padded.reshape(rows, step, cols, step).max(axis=(1, 3))
    marked, kept = peak > 0, peak > 0.9
    while True:
        p = np.pad(kept, 1)
        grown = marked & (p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:])
        if (grown == kept).all():
            break
        kept = grown
    mask = np.repeat(np.repeat(kept, step, axis=0), step, axis=1)
    return alpha * mask[:alpha.shape[0], :alpha.shape[1]]


def _is_cut_out(img: Image.Image) -> bool:
    """True when the generator already left the background transparent."""
    if not img.has_transparency_data:
        return False
    alpha = np.asarray(img.convert("RGBA").getchannel("A"))
    return (alpha < 16).mean() >= 0.01


def _finish_cut_out(img: Image.Image, target: int) -> bytes:
    """Keep the generator's own transparency, so white ink stays white ink."""
    scale = target / max(img.size)
    if scale > 1:
        img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    alpha = _drop_smudges(np.asarray(img.getchannel("A"), np.float32) / 255)
    img.putalpha(Image.fromarray((alpha * 255).round().astype(np.uint8)))
    buffer = io.BytesIO()
    img.save(buffer, "PNG")
    return buffer.getvalue()


def prepare(data: bytes, target: int = TARGET_PIXELS) -> bytes:
    """Return a transparent PNG, target pixels on its longer side."""
    img = Image.open(io.BytesIO(data))
    if _is_cut_out(img):
        return _finish_cut_out(img.convert("RGBA"), target)
    img = img.convert("RGB")
    scale = max(1.0, target / max(img.size))
    size = (round(img.width * scale), round(img.height * scale))

    background = _background(np.asarray(img, np.float32))
    flat = np.asarray(img, np.float32) / background * 255   # even out the vignette
    big = Image.fromarray(np.clip(flat, 0, 255).astype(np.uint8)).resize(size, Image.LANCZOS)
    rgb = np.asarray(big, np.float32)

    ink = 255 - rgb.min(axis=2)
    alpha = np.clip((ink - _INK_START) / (_INK_SOLID - _INK_START), 0, 1)
    alpha = _drop_smudges(alpha)
    # Take the white back out of half-covered edge pixels, so no pale rim is left.
    a = np.maximum(alpha, 0.05)[..., None]
    color = np.clip((rgb - 255 * (1 - a)) / a, 0, 255)

    out = np.dstack([color, alpha * 255]).round().astype(np.uint8)
    out[alpha == 0] = 0
    buffer = io.BytesIO()
    Image.fromarray(out, "RGBA").save(buffer, "PNG")
    return buffer.getvalue()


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


def _luminance(rgb) -> np.ndarray:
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
    art = _luminance(ink)

    def readable(color: str) -> bool:
        rgb = SHIRT_RGB.get(color.lower())
        if rgb is None:
            return True
        shirt = _luminance(rgb)
        contrast = (np.maximum(art, shirt) + 0.05) / (np.minimum(art, shirt) + 0.05)
        return (contrast < MIN_CONTRAST).mean() <= MAX_HIDDEN_SHARE

    return [c for c in colors if readable(c)]
