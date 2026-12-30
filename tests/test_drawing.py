"""From an SVG by Claude to a print file at Printify, and the layout checks between."""
from __future__ import annotations

import base64
import io
import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from src import claude_work as cw
from src import db, drawing, print_prep, quality
from src.quality import checks

ROOT = Path(__file__).resolve().parent.parent
BAR = '<rect x="100" y="500" width="800" height="200" fill="#228866"/>'
ARC = '<defs><path id="a" d="M150 500A350 350 0 0 1 850 500"/></defs>'


def svg(body, box="0 0 1000 1000"):
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{box}">{body}</svg>'


def text(words, y=300, size=200, color="#111", x=500, more='font-family="Anton"'):
    return (f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" text-anchor="middle" '
            f'{more}>{words}</text>')


def curved(words, size):
    return ARC + BAR + (f'<text font-family="Anton" font-size="{size}" text-anchor="middle">'
                        f'<textPath href="#a" startOffset="50%">{words}</textPath></text>')


# ── layout ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    text("SAME FOCUS") + BAR + text("DIFFERENT FUEL", 650, 120, "#fff"),
    text("SAME FOCUS", 308, color="#c33", x=508) + text("SAME FOCUS"),               # shadow
    text("SAME FOCUS", color="#fff", more='font-family="Anton" stroke="#111" stroke-width="8"'),
    curved("NEW PR: ZERO UNREAD", 90),
    '<g transform="translate(500 500) rotate(-5)" style="font-family: \'Bebas Neue\', serif">'
    + text("SAME FOCUS", 0, x=0, more="") + "</g>",
])
def test_good_layouts_pass(body):
    found = drawing.review(svg(body))
    assert (found.problems, found.warnings, found.readable_on) == ([], [], ["White"])
    assert Image.open(io.BytesIO(found.preview)).size == (1000, 1000)


@pytest.mark.parametrize("body, message", [
    ("", "empty"),
    ('<rect width="1000" height="1000" fill="#fff"/>' + text("HI"), "whole canvas"),
    (text("SAME FOCUS DIFFERENT"), "outside the canvas"),
    (text("HI"), "fills only"),
    (text("SAME FOCUS") + text("DIFFERENT", 350), "overlap"),
    (text("SAME FOCUS", 620) + BAR, "Hard to read"),                 # covered
    (text("SAME FOCUS", color="#fff") + BAR, "Hard to read"),        # white on white
    (text("SAME FOCUS", color="#ffee88") + BAR, "Hard to read"),
    (text("SAME FOCUS") + BAR.replace("/>", ' opacity="0.5"/>'), "see-through"),
    (curved("NEW PR: ZERO UNREAD EMAILS", 130), "fits on its curve"),
    (curved("HHHHHHHHHHHHHHHHHHHHHI", 106), "fits on its curve"),    # one narrow letter
])
def test_layout_problems_are_caught(body, message):
    assert message in " ".join(drawing.review(svg(body)).problems)


@pytest.mark.parametrize("body, message", [
    (BAR + text("SAME FOCUS", 740, 150, "#c30"), "runs across the edge"),
    (BAR + text("SAME FOCUS", 697, 155, "#fff"), "touches the edge"),
    (BAR + text("est 2026", 800, 15), "inches tall"),
])
def test_doubtful_layouts_get_a_warning(body, message):
    assert message in " ".join(drawing.review(svg(body)).warnings)


def test_text_must_show_on_each_shirt_it_is_sold_on():
    body = BAR.replace("#228866", "#e86030") + text("SAME", 300, 100)
    assert drawing.review(svg(body), ["Black", "White", "Unlisted"]).readable_on == [
        "White", "Unlisted"]
    png = drawing.print_file(svg(body))
    assert print_prep.readable_colors(png, ["Black", "White"]) == ["Black", "White"]
    assert print_prep.sellable_colors(png, ["Black", "White"], svg(body)) == ["White"]


# ── what may be drawn at all ──────────────────────────────────────────────────

@pytest.mark.parametrize("body, message", [
    ('<image href="data:image/png;base64,AA"/>', "<image> is not allowed"),
    ('<style>text{fill:red}</style>', "<style> is not allowed"),
    ('<svg viewBox="0 0 1 1"/>', "<svg> is not allowed"),
    ('<use href="&#104;ttp://evil/x.svg#a"/>', "must link"),        # gets past a text search
    ('<g id="b"><use href="#c"/></g><rect id="c"/><use href="#b"/>', "another <use>"),
    ('<g id="b"><use href="#b"/></g>', "another <use>"),
    (text("HI", more='font-family="Arial"'), "uses the font Arial"),
    (text("HI", more=""), "(none)"),
    (text("\U0001f4aa"), "can't draw"),
    (text('ONE<tspan x="500" dy="100">TWO</tspan>'), "its own <text>"),
    ('<g display="none">' + text("HI") + "</g>", "display is not allowed"),
    ('<g style="visibility: hidden">' + text("HI") + "</g>", "visibility is not allowed"),
    ('<defs>' + text("HI") + "</defs>", "out of <defs>"),
    ("<g>" * 3001 + "</g>" * 3001, "the limit is"),
    ("<g>", "not valid XML"),
])
def test_unsupported_drawings_are_refused(body, message):
    with pytest.raises(drawing.BadDrawing) as e:
        drawing.review(svg(body))
    assert message in str(e.value)


@pytest.mark.parametrize("box", ["", "0 0 1000", "0 0 nan 5", "0 0 -5 5", "0 0 1000 1300",
                                 "0 0 1000 300"])
def test_canvas_must_fit_the_print_area(box):
    with pytest.raises(drawing.BadDrawing):
        drawing.review(svg(text("HI"), box))


def test_a_slow_drawing_is_stopped(monkeypatch):
    monkeypatch.setattr(drawing, "TIMEOUT_SECONDS", 0.01)
    with pytest.raises(drawing.BadDrawing, match="too long"):
        drawing.print_file(svg(text("HI")))


def test_every_font_allows_commercial_use():
    assert len(drawing.fonts()) == len(drawing.FONT_FILES) >= 10
    for font in drawing.FONT_FILES:
        license_text = (ROOT / "fonts" / "licenses" / f"{font.stem}-OFL.txt").read_text("utf-8")
        assert "SIL OPEN FONT LICENSE Version 1.1" in license_text


def test_print_file_is_transparent_and_print_size():
    png = drawing.print_file(svg(text("SAME FOCUS"), "0 0 1000 600"))
    img = Image.open(io.BytesIO(png))
    assert img.size == (4096, 2458) and img.getpixel((0, 0))[3] == 0
    found = checks.check_image_file(png, print_width_in=9.6, colors=["Black", "White"])
    assert {f.severity for f in found} == {checks.PASS}


# ── through the pipeline ──────────────────────────────────────────────────────

GOOD = svg(text("SAME FOCUS"), "0 0 1000 600")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "shop.db"))
    monkeypatch.setenv("ETSY_PRODUCTION_PARTNER_CONFIRMED", "1")
    monkeypatch.setenv("POD_VARIANT_COLORS", "Black,White")
    monkeypatch.setenv("PRINTIFY_API_KEY", "k")
    monkeypatch.setenv("PRINTIFY_SHOP_ID", "1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    c = db.connect(tmp_path / "shop.db")
    db.run_migrations(c)
    yield c
    c.close()


def idea(conn, status="approved"):
    lid = db.lineage_create(conn, prompt_text="Bold text reads 'SAME FOCUS'", category="Gym")
    db.lineage_set_prompt_status(conn, lid, status)
    return lid


def run(script):
    runpy.run_path(str(ROOT / "scripts" / script), run_name="__main__")


def image_url(conn, lid):
    return db.lineage_get(conn, lid)["image_url"]


def test_from_drawing_to_check_2(conn, tmp_path, monkeypatch):
    lid = idea(conn)
    answer = cw.submit_design(conn, lid, GOOD)
    assert answer["warnings"] == [] and Path(answer["preview"]).exists()
    run("03_print_files.py")
    name = image_url(conn, lid)
    print_png = (tmp_path / name).read_bytes()
    assert cw.work(conn)["needs_copy"][0]["image_url"] == str((tmp_path / name).resolve())
    cw.submit_copy(conn, lid, "Same Focus Gym Shirt", checks.with_disclosures("A shirt."),
                   [f"gym tag {i}" for i in range(13)])

    sent = []

    def reply(body):
        return SimpleNamespace(ok=True, raise_for_status=lambda: None, json=lambda: body)

    def post(url, **k):
        sent.append(k["json"])
        return reply({"id": "abc123", "images": [{"src": "https://m/1.png"}],
                      "variants": [{"is_enabled": True, "price": 2499, "cost": 1200}]})
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", lambda url, **k: reply(
        {"variants": [{"id": 1, "title": "Black / S"}, {"id": 2, "title": "White / S"}]}))
    run("06_printify_upload.py")
    upload, product = sent
    assert base64.b64decode(upload["contents"]) == print_png and "url" not in upload
    assert [v["id"] for v in product["variants"]] == [2]   # black text: white shirts only

    found = {f.code: f for f in quality.run_checks(conn, lid)}   # without any AI key
    assert found["image_text"].severity == found["layout"].severity == checks.PASS
    assert quality.publish_blockers(conn, lid) == []
    assert [r["lineage_id"] for r in db.lineage_pending_for_stage(conn, "publish_review")] == [lid]
    assert db.lineage_get(conn, lid)["publish_status"] == "unreviewed"


def test_a_bad_layout_is_not_saved_but_can_be_seen(conn):
    lid = idea(conn)
    with pytest.raises(cw.Refused, match="outside the canvas.*Preview: ") as e:
        cw.submit_design(conn, lid, GOOD.replace('"200"', '"400"'))
    assert Path(str(e.value).split("Preview: ")[1]).exists()
    assert db.drawing_svg(conn, lid) is None


def test_the_slogan_must_be_spelled_right(conn):
    with pytest.raises(cw.Refused, match="text looks wrong"):
        cw.submit_design(conn, idea(conn), GOOD.replace("FOCUS", "FOCSU"))


def _save_unchecked(conn, lid, drawn):
    conn.execute("INSERT INTO designs VALUES (?, ?, 'now')", (lid, drawn))
    conn.commit()


def test_only_approved_ideas_get_a_print_file(conn):
    ids = [idea(conn, s) for s in ("approved", "unreviewed", "rejected")]
    for lid in ids:
        _save_unchecked(conn, lid, GOOD)
    run("03_print_files.py")
    assert [bool(image_url(conn, i)) for i in ids] == [True, False, False]


def test_a_bad_saved_drawing_is_asked_for_again(conn):
    bad, good = idea(conn), idea(conn)
    _save_unchecked(conn, bad, svg(text("SAME FOCUS"), "0 0 500 500"))
    _save_unchecked(conn, good, GOOD)
    run("03_print_files.py")
    assert image_url(conn, good) and not image_url(conn, bad)
    assert [i["lineage_id"] for i in cw.work(conn)["needs_design"]] == [bad]
    assert "1 drawings had problems" in json.loads(Path("notify_context.json").read_text())["detail"]


def test_a_failure_on_this_computer_keeps_the_drawing(conn, monkeypatch):
    lid = idea(conn)
    _save_unchecked(conn, lid, GOOD)

    def full(*_):
        raise OSError("disk full")
    monkeypatch.setattr(print_prep, "save_design", full)
    with pytest.raises(SystemExit, match="1 print files"):
        run("03_print_files.py")
    assert db.drawing_svg(conn, lid) == GOOD and not image_url(conn, lid)


def test_changes_made_while_rendering_win(conn):
    lid = idea(conn)
    _save_unchecked(conn, lid, GOOD)
    assert not db.link_print_file(conn, lid, "older drawing", "designs/x.png")
    db.drop_drawing(conn, lid, "older drawing")
    assert db.drawing_svg(conn, lid) == GOOD
    db.lineage_set_prompt_status(conn, lid, "rejected")
    assert not db.link_print_file(conn, lid, GOOD, "designs/x.png")
    assert image_url(conn, lid) is None


def test_a_missing_print_file_blocks_the_product(conn):
    lid = idea(conn)
    _save_unchecked(conn, lid, GOOD)
    db.lineage_upsert(conn, lid, image_url="designs/gone.png", etsy_title="T")
    assert {f.code: f.severity for f in quality.run_checks(conn, lid)}["image_file"] == checks.ERROR
    assert quality.publish_blockers(conn, lid)
