"""Tests for the shirt color choice and the files on this computer."""
from __future__ import annotations

import io

import pytest
from PIL import Image, ImageDraw

from src import print_prep
from src.print_prep import on_white, readable_colors
from src.quality import checks as c


def ring(ink, background=(0, 0, 0, 0)) -> bytes:
    img = Image.new("RGBA", (512, 512), background)
    ImageDraw.Draw(img).ellipse((156, 156, 356, 356), outline=ink, width=40)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def test_on_white_has_no_transparency():
    img = Image.open(io.BytesIO(on_white(ring("black"))))
    assert img.mode == "RGB" and img.getpixel((5, 5)) == (255, 255, 255)


def test_files_live_next_to_the_database(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "shop.db"))
    name = print_prep.save_design("abc", b"one")
    assert (tmp_path / name).read_bytes() == b"one" == print_prep.load_design(name)
    assert print_prep.save_design("abc", b"two") != name   # so old check results go stale
    assert print_prep.design_location("https://i.ibb.co/x.png") == "https://i.ibb.co/x.png"


def test_readable_colors():
    dark, orange = ring((10, 10, 10)), ring((230, 90, 60))
    assert readable_colors(dark, ["Black", " White"]) == ["White"]
    assert readable_colors(orange, ["Black", "White"]) == ["Black", "White"]
    assert readable_colors(dark, ["Black", "Unlisted Color"]) == ["Unlisted Color"]
    assert readable_colors(ring("black", "white"), ["Black", "White"]) == ["Black", "White"]


@pytest.mark.parametrize("readable,severity", [
    (["Black", "White"], c.PASS), (["White"], c.WARN), ([], c.FAIL)])
def test_check_shirt_colors(readable, severity):
    assert c.check_shirt_colors(["Black", "White"], readable)[0].severity == severity
