"""Tests for the policy and quality checks (src/quality, migration 0007)."""
from __future__ import annotations

import importlib.util
import io
import json
from contextlib import nullcontext
from pathlib import Path

import pytest
from PIL import Image

from src import db, quality
from src.quality import checks as c
from src.quality.panel import render_checks

PROMPT = "Flat vector barbell, bold text reads 'INBOX: OVERLOAD / BENCH: RELOAD', two colors"
TAGS = [f"gym tag {i}" for i in range(13)]


def image(size=3600, background=(0, 0, 0, 0), fmt="PNG") -> bytes:
    img = Image.new("RGBA", (size, size), background)
    img.paste((230, 90, 60, 255), (size // 4, size // 4, size // 2, size // 2))
    out = io.BytesIO()
    (img if fmt == "PNG" else img.convert("RGB")).save(out, fmt)
    return out.getvalue()


GOOD_IMAGE = image()


def vision(text="INBOX OVERLOAD BENCH RELOAD", **extra) -> dict:
    return {"text_seen": text, "brands": [], "phrase_risk": "", "print_problems": [], **extra}


def one(findings):
    assert len(findings) == 1
    return findings[0]


# ── disclosures ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    c.AI_DISCLOSURE,
    "The art was created with AI and checked by us.",
    "Features an AI-generated design.",
    "Artwork made using artificial intelligence tools.",
])
def test_ai_disclosure_accepted(text):
    assert one(c.check_ai_disclosure(text)).severity == c.PASS


@pytest.mark.parametrize("text", [
    "", "A funny shirt.", "Said it loud and paid for it.",
    "A design for people who work with AI all day.",
    "This design pokes fun at AI meetings.",
    "AI-generated excuses for skipping leg day.",
    "This art was not made with AI.",
    f"{c.AI_DISCLOSURE} Our shop is AI-free.",
])
def test_ai_disclosure_missing_or_denied(text):
    assert one(c.check_ai_disclosure(text)).severity == c.FAIL


def test_with_disclosures_adds_only_what_is_missing():
    text = c.with_disclosures("A funny shirt.")
    assert text.startswith("A funny shirt.")
    assert one(c.check_ai_disclosure(text)).severity == c.PASS
    assert one(c.check_partner_text(text)).severity == c.PASS
    assert c.with_disclosures(text) == text


def test_partner_setup_blocks_until_confirmed():
    assert one(c.check_partner_setup(False)).severity == c.FAIL
    assert one(c.check_partner_setup(True)).severity == c.PASS


# ── title and tags ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title,severity", [
    ("Inbox Overload Bench Reload Shirt, Funny Gym Tee", c.PASS),
    ("Gym Tee | Office & Lifting Humor", c.PASS),
    ("a" * 140, c.PASS),
    ("a" * 141, c.FAIL),
    ("", c.FAIL),
    ("Gym & Office & Lifting Tee", c.FAIL),
    ("Gym Tee 💪", c.FAIL),
    ("Gym Tee $20", c.FAIL),
    ("FUNNY OFFICE GYM SHIRT", c.WARN),
    (" ".join(["word"] * 14), c.PASS),
    (" ".join(["word"] * 15), c.WARN),
])
def test_title(title, severity):
    assert one(c.check_title(title)).severity == severity


@pytest.mark.parametrize("tags,severity", [
    (TAGS, c.PASS),
    (TAGS[:5], c.WARN),
    (TAGS[:12] + ["GYM TAG 0"], c.WARN),
    ([], c.FAIL),
    (TAGS + ["extra"], c.FAIL),
    (["a" * 20], c.WARN),
    (["a" * 21], c.FAIL),
    (["gym & office"], c.FAIL),
    (["-gym"], c.FAIL),
    (["lifter's gift"], c.WARN),
])
def test_tags(tags, severity):
    assert one(c.check_tags(tags)).severity == severity


def test_cleaning_never_cuts_words():
    title = c.clean_title("Funny gym shirt " * 12)
    assert len(title) <= 140 and title.split()[-1] in {"Funny", "gym", "shirt"}
    assert c.clean_tags(["gym tee", "Gym Tee", "x" * 21, "a & b", "", "ok"]) == ["gym tee", "ok"]


# ── protected phrases ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,severity", [
    ("Just do it. Tomorrow.", c.FAIL),
    ("JUST-DO-IT", c.FAIL),
    ("CrossFit dad", c.FAIL),
    ("Pokémon trainer", c.FAIL),
    ("Another zoom call", c.WARN),
    ("Bench press before the meeting", c.PASS),
    ("Legolas lifts", c.PASS),
])
def test_protected_phrases(text, severity):
    assert one(c.check_protected_phrases({"design": text})).severity == severity


# ── image ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("prompt,slogan,labels", [
    (PROMPT, "INBOX: OVERLOAD / BENCH: RELOAD", ""),
    ("bold text reads 'THESE REPS CAN'T.', flat", "THESE REPS CAN'T.", ""),
    ("with bold text 'MY 'ACTIVE LISTENING' POSTURE', flat", "MY 'ACTIVE LISTENING' POSTURE", ""),
    ("text reads 'My 'rest day' is code for 'I need to lie down'', flat",
     "My 'rest day' is code for 'I need to lie down'", ""),
    ('a person\'s desk, text that reads "ADVICE (Aka \'Coaching\')". Flat', "ADVICE (Aka 'Coaching')", ""),
    ("a stack of 'TO-DO' papers, text reads 'DELOAD WEEK', flat", "DELOAD WEEK", "TO-DO"),
    ("a split design, 'WORK' beside 'GYM LIFE'", "GYM LIFE", "WORK"),
])
def test_expected_text(prompt, slogan, labels):
    assert c.expected_text(prompt) == c.Expected(slogan, labels)


def test_expected_text_falls_back_to_the_headline():
    assert c.expected_text("a barbell", "Lift More") == c.Expected("Lift More")
    assert c.expected_text("a barbell") is None


@pytest.mark.parametrize("seen,severity", [
    ("Inbox overload bench reload", c.PASS),
    ("IN BOX OVERLOAD BENCH RELOAD", c.WARN),
    ("INBOX OVERLAOD BENCH RELOAD", c.FAIL),
    ("INBOX OVERLOAD BENCH", c.FAIL),
    ("", c.FAIL),
    ("INBOX OVERLOAD BENCH RELOAD EST 1999", c.WARN),
])
def test_image_text(seen, severity):
    expected = c.Expected("INBOX: OVERLOAD / BENCH: RELOAD")
    assert one(c.check_image_text(expected, seen)).severity == severity


@pytest.mark.parametrize("seen,severity", [
    ("SAME FOCUS DIFFERENT FUEL PRE-WORKOUT PRE-DEADLINE", c.PASS),
    ("SAME FOCUS DIFFERENT FUEL PRE WOROUT PRE-DEADLINE", c.FAIL),  # a real design
    ("SAME FOCUS DIFFERENT FUEL", c.WARN),
])
def test_image_labels(seen, severity):
    expected = c.Expected("SAME FOCUS, DIFFERENT FUEL", "PRE-WORKOUT / PRE-DEADLINE")
    assert one(c.check_image_text(expected, seen)).severity == severity


def file_severities(data, colors=("Black", "White"), width=9.6):
    return {f.code: f.severity
            for f in c.check_image_file(data, print_width_in=width, colors=list(colors))}


def test_good_image_passes():
    assert set(file_severities(GOOD_IMAGE).values()) == {c.PASS}


def test_resolution_levels():
    assert file_severities(image(1024))["resolution"] == c.WARN   # today's Ideogram size
    assert file_severities(image(500))["resolution"] == c.FAIL


def test_opaque_background_depends_on_shirt_color():
    white = image(background=(255, 255, 255, 255))
    assert file_severities(white)["transparency"] == c.FAIL
    assert file_severities(white, colors=["White"])["transparency"] == c.WARN


def test_bad_files():
    assert file_severities(b"not an image")["image_file"] == c.FAIL
    assert file_severities(image(1200, fmt="GIF"))["image_file"] == c.FAIL


# ── stored results and the publish gate ───────────────────────────────────────

@pytest.fixture
def conn(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ETSY_PRODUCTION_PARTNER_CONFIRMED", "1")
    for name in ("POD_VARIANT_COLORS", "POD_PRINT_SCALE", "POD_PRINT_WIDTH_IN"):
        monkeypatch.delenv(name, raising=False)
    connection = db.connect(tmp_path / "test.db")
    db.run_migrations(connection)
    yield connection
    connection.close()


def product(conn, **fields) -> str:
    lid = db.lineage_create(conn, prompt_text=PROMPT, category="Gym")
    db.lineage_set_prompt_status(conn, lid, "approved")
    db.lineage_upsert(conn, lid, **{
        "image_url": "https://img.test/a.png",
        "etsy_title": "Inbox Overload Bench Reload Shirt",
        "etsy_description": c.with_disclosures("A funny shirt."),
        "etsy_tags_json": json.dumps(TAGS), **fields})
    return lid


def run(conn, lid, *, data=GOOD_IMAGE, seen=None):
    return {f.code: f for f in quality.run_checks(
        conn, lid, fetch=lambda _: data, read=lambda _: seen or vision())}


def raising(error):
    def f(*_):
        raise error
    return f


def test_clean_product_may_publish(conn):
    lid = product(conn)
    assert {f.severity for f in run(conn, lid).values()} == {c.PASS}
    assert quality.publish_blockers(conn, lid) == []


def test_unchecked_and_changed_products_are_blocked(conn):
    lid = product(conn)
    assert quality.publish_blockers(conn, lid)
    run(conn, lid)
    db.lineage_upsert(conn, lid, etsy_title="Another Shirt")
    assert quality.publish_blockers(conn, lid)
    run(conn, lid)
    assert quality.publish_blockers(conn, lid) == []


def test_warnings_do_not_block_but_failures_do(conn):
    lid = product(conn)
    run(conn, lid, seen=vision(phrase_risk="Quote from a film.", print_problems=["gradient"]))
    assert quality.publish_blockers(conn, lid) == []
    run(conn, lid, seen=vision("INBOX OVERLAOD BENCH RELOAD"))
    assert len(quality.publish_blockers(conn, lid)) == 1


def test_brand_seen_only_in_the_image_blocks(conn):
    found = run(conn, product(conn), seen=vision(brands=["Nike"]))
    assert found["protected_phrases"].severity == c.FAIL


def test_checks_that_cannot_run_block_and_hide_error_details(conn, monkeypatch):
    lid = product(conn)
    found = {f.code: f for f in quality.run_checks(
        conn, lid, fetch=lambda _: GOOD_IMAGE, read=raising(RuntimeError("secret-key")))}
    assert found["image_text"].severity == c.ERROR
    assert "secret-key" not in found["image_text"].message
    assert quality.publish_blockers(conn, lid)

    quality.run_checks(conn, lid, fetch=raising(OSError("down")), read=lambda _: vision())
    assert quality.publish_blockers(conn, lid)
    assert quality.products_to_check(conn) == [lid]   # retried on the next run


def test_products_to_check_skips_checked_and_finished(conn):
    done, new = product(conn), product(conn)
    db.lineage_set_publish_status(conn, product(conn), "rejected")
    product(conn, image_status="rejected")
    run(conn, done)
    assert quality.products_to_check(conn) == [new]
    assert set(quality.products_to_check(conn, recheck=True)) == {done, new}


def test_script_records_results(conn, tmp_path, monkeypatch, capsys):
    lid = product(conn)
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr("src.quality.service.fetch_image", lambda _: GOOD_IMAGE)
    monkeypatch.setattr("src.quality.service.read_image", lambda _: vision("WRONG"))
    path = Path(__file__).parent.parent / "scripts" / "09_quality_checks.py"
    spec = importlib.util.spec_from_file_location("quality_script", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    script.main([])
    assert "1 checked, 1 blocked" in capsys.readouterr().out
    assert quality.publish_blockers(conn, lid)


# ── dashboard panel ───────────────────────────────────────────────────────────

class FakeStreamlit:
    def __init__(self):
        self.shown = []

    def __getattr__(self, name):
        def call(text="", **_):
            self.shown.append((name, text))
            return nullcontext() if name in ("expander", "spinner") else False
        return call


def test_panel_shows_state(conn):
    lid = product(conn)

    def shown():
        st = FakeStreamlit()
        render_checks(st, conn, lid)
        return st.shown

    assert shown()[0][0] == "error"
    run(conn, lid, seen=vision("WRONG"))
    assert any(k == "text" and "WRONG" in t for k, t in shown())
    run(conn, lid)
    assert shown()[0] == ("success", "All checks passed")
