"""Tests for the local background removal, upscaling and shirt color choice."""
from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image, ImageDraw

from src.print_prep import CannotPrepare, on_white, prepare, readable_colors
from src.quality import checks as c


def png(img) -> bytes:
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def design(ink=(10, 10, 10), background=255, vignette=0) -> bytes:
    """A ring (so it has an enclosed hole) on white, or on a soft gray vignette."""
    y, x = np.mgrid[-1:1:512j, -1:1:512j]
    shade = background - vignette * (x**2 + y**2) / 2
    img = Image.fromarray(np.dstack([shade] * 3).astype(np.uint8))
    ImageDraw.Draw(img).ellipse((156, 156, 356, 356), outline=ink, width=40)
    return png(img)


def open_rgba(data):
    return Image.open(io.BytesIO(data)).convert("RGBA")


@pytest.mark.parametrize("vignette", [0, 40])
def test_prepare_removes_background_and_enlarges(vignette):
    img = open_rgba(prepare(design(vignette=vignette), 1024))
    assert img.size == (1024, 1024)
    assert img.getpixel((5, 5))[3] == 0            # corner
    assert img.getpixel((512, 512))[3] == 0      # inside the ring
    r, g, b, a = img.getpixel((512, 176 * 2))     # the ring itself
    assert a == 255 and max(r, g, b) < 40


def test_prepare_drops_faint_seams_but_keeps_pale_art():
    img = Image.open(io.BytesIO(design()))
    draw = ImageDraw.Draw(img)
    draw.line((470, 40, 470, 470), fill=(215, 215, 215), width=2)     # seam
    draw.ellipse((196, 196, 316, 316), fill=(255, 205, 205))          # pale fill in the ring
    out = open_rgba(prepare(png(img), 1024))
    assert out.crop((900, 0, 1024, 1024)).getchannel("A").getextrema() == (0, 0)
    assert out.getpixel((512, 512))[3] > 0


def test_prepared_design_looks_the_same_on_white():
    before = design(ink=(200, 60, 40))
    after = Image.open(io.BytesIO(on_white(prepare(before, 1024), 512)))
    diff = np.abs(np.asarray(after, int) - np.asarray(Image.open(io.BytesIO(before)), int))
    assert diff.mean() < 1.5


def test_prepare_refuses_art_without_a_plain_light_background():
    with pytest.raises(CannotPrepare):
        prepare(design(ink=(255, 255, 255), background=30))


def test_prepared_file_passes_the_print_checks():
    found = c.check_image_file(prepare(design()), print_width_in=9.6, colors=["Black"])
    assert {f.severity for f in found} == {c.PASS}


def test_readable_colors():
    dark, orange = prepare(design(), 1024), prepare(design(ink=(230, 90, 60)), 1024)
    assert readable_colors(dark, ["Black", " White"]) == ["White"]
    assert readable_colors(orange, ["Black", "White"]) == ["Black", "White"]
    assert readable_colors(dark, ["Black", "Unlisted Color"]) == ["Unlisted Color"]
    assert readable_colors(design(), ["Black", "White"]) == ["Black", "White"]  # not prepared


@pytest.mark.parametrize("readable,severity", [
    (["Black", "White"], c.PASS), (["White"], c.WARN), ([], c.FAIL)])
def test_check_shirt_colors(readable, severity):
    assert c.check_shirt_colors(["Black", "White"], readable)[0].severity == severity
