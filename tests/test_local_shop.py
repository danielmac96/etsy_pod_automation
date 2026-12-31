"""The database on the owner's computer, and what Claude's tasks may add to it."""
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from src import claude_work as cw
from src import db, publishing
from src.quality import checks

ROOT = Path(__file__).resolve().parent.parent
IDEA = {
    "headline": "SAME FOCUS", "theme": "Desk lifters", "category": "Corporate Grind",
    "visual_concept": "Two stacked words", "target_buyer": "Lifters with desk jobs",
    "why_different": "No drawing, just type", "design_prompt": "Bold text 'SAME FOCUS'",
    "research": "No evidence found; this is a guess.",
}
SVG = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 600"><text x="500" y="350" '
       'text-anchor="middle" font-family="Anton" font-size="200" fill="#111">SAME FOCUS</text></svg>')


# ── where the database lives ──────────────────────────────────────────────────

@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("POD_DB_PATH", raising=False)
    shutil.copy(ROOT / "pod.db", tmp_path / "pod.db")
    return tmp_path


def _rows(path):
    with sqlite3.connect(path) as c:
        return c.execute("SELECT lineage_id, prompt_status, image_status, publish_status "
                         "FROM lineage ORDER BY 1").fetchall()


def test_first_use_copies_pod_db_and_leaves_it_alone(root):
    before = (root / "pod.db").read_bytes()
    path = db.shop_path(root)
    assert path == root / "data" / "shop.db"
    assert len(_rows(path)) == 50 and _rows(path) == _rows(root / "pod.db")
    conn = db.connect(path)
    db.run_migrations(conn)
    db.lineage_create(conn, prompt_text="new")
    conn.close()
    assert (root / "pod.db").read_bytes() == before
    assert len(_rows(db.shop_path(root))) == 51  # not copied over again


def test_daily_backup_includes_changes_still_in_use(root):
    conn = db.connect(db.shop_path(root))
    db.run_migrations(conn)
    db.lineage_create(conn, prompt_text="new")
    for f in (root / "data" / "backups").iterdir():
        f.unlink()
    db.shop_path(root)  # while conn is still open
    (backup,) = (root / "data" / "backups").iterdir()
    assert len(_rows(backup)) == 51
    conn.close()


def test_old_backups_are_removed(root):
    backups = root / "data" / "backups"
    db.shop_path(root)
    next(backups.iterdir()).unlink()
    for day in range(1, 32):
        (backups / f"shop-2020-01-{day:02}.db").touch()
    db.shop_path(root)
    left = sorted(f.name for f in backups.iterdir())
    assert len(left) == db.BACKUPS_KEPT and left[0] == "shop-2020-01-03.db"


def test_a_lost_database_is_not_silently_replaced(root):
    db.shop_path(root).unlink()
    with pytest.raises(RuntimeError, match="restore"):
        db.shop_path(root)


def test_database_is_kept_out_of_git():
    for name in ("data/shop.db", "data/shop.db-wal", "data/backups/shop-2026-12-30.db"):
        assert subprocess.run(["git", "check-ignore", "-q", name], cwd=ROOT).returncode == 0


# ── what Claude's tasks may do ────────────────────────────────────────────────

@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "shop.db"))
    c = db.connect(tmp_path / "shop.db")
    db.run_migrations(c)
    yield c
    c.close()


def _idea(conn, status="approved"):
    lid = cw.submit_ideas(conn, [IDEA])["created"][0]["lineage_id"]
    db.lineage_set_prompt_status(conn, lid, status)
    return lid


def test_from_idea_to_listing_text(conn):
    lid = _idea(conn, "unreviewed")
    assert db.lineage_research_context(conn, lid)["target_buyer"] == IDEA["target_buyer"]
    assert cw.designs_to_draw(conn)["items"] == []
    db.lineage_set_prompt_status(conn, lid, "approved")
    assert cw.designs_to_draw(conn)["items"][0]["slogan"] == "SAME FOCUS"
    cw.submit_design(conn, lid, SVG)
    assert cw.designs_to_draw(conn)["items"][0]["drawing_saved"]
    cw.finish_design(conn, lid)
    assert cw.designs_to_draw(conn)["total_waiting"] == 0
    with pytest.raises(cw.Refused, match="no saved drawing"):
        cw.finish_design(conn, lid)
    assert cw.text_to_write(conn)["items"][0]["target_buyer"] == IDEA["target_buyer"]
    assert cw.submit_copy(conn, lid, "Title", "Description", ["gym", "café"])["warnings"] == [
        "Tags: 2 of 13 used."]
    row = db.lineage_get(conn, lid)
    assert row["etsy_description"] == checks.with_disclosures("Description") != "Description"
    assert json.loads(row["etsy_tags_json"]) == ["gym", "café"]
    assert row["publish_status"] == "unreviewed"


@pytest.mark.parametrize("status", ["unreviewed", "rejected"])
def test_unapproved_ideas_get_no_design_or_text(conn, status):
    lid = _idea(conn, status)
    with pytest.raises(cw.Refused, match="not waiting for a design"):
        cw.submit_design(conn, lid, SVG)
    with pytest.raises(cw.Refused, match="not waiting for listing text"):
        cw.submit_copy(conn, lid, "t", "d", ["a"])


def test_finished_text_cannot_be_replaced(conn):
    lid = _idea(conn)
    db.lineage_upsert(conn, lid, image_url="https://img/1.png", etsy_title="Dan's title")
    with pytest.raises(cw.Refused):
        cw.submit_copy(conn, lid, "t", "d", ["a"])
    with pytest.raises(cw.Refused):
        cw.submit_design(conn, lid, SVG)


def test_a_new_prompt_drops_the_old_drawing(conn):
    lid = _idea(conn)
    cw.submit_design(conn, lid, SVG)
    db.lineage_upsert(conn, lid, prompt_text="different")
    assert conn.execute("SELECT COUNT(*) FROM designs").fetchone()[0] == 0


def test_repeats_are_skipped_and_bad_lists_save_nothing(conn):
    _idea(conn)
    assert cw.submit_ideas(conn, [IDEA | {"headline": "same focus"}]) == {
        "created": [], "skipped": ["same focus"]}
    for bad in ([IDEA | {"headline": "B"}, IDEA | {"headline": "C", "theme": " "}],
                [], [IDEA] * 21, "x", ["x"], [IDEA | {"headline": "x" * 121}]):
        with pytest.raises(cw.Refused):
            cw.submit_ideas(conn, bad)
    assert conn.execute("SELECT COUNT(*) FROM lineage").fetchone()[0] == 1


def test_waiting_ideas_are_limited(conn):
    for batch in range(3):
        cw.submit_ideas(conn, [IDEA | {"headline": f"{batch}-{i}"} for i in range(20)])
    with pytest.raises(cw.Refused, match="already waiting"):
        cw.submit_ideas(conn, [IDEA])


def test_nothing_given_to_claude_holds_etsy_numbers(conn):
    lid = _product(conn)
    db.record_stats(conn, lid, 98765, 43210)
    text = json.dumps([f(conn) for f in (cw.ideas_so_far, cw.designs_to_draw, cw.text_to_write,
                                         cw.products_to_review, cw.report_facts)])
    assert "SAME FOCUS" in text and "98765" not in text and "43210" not in text


@pytest.mark.parametrize("change, message", [
    ({"research": "Sells well on Etsy"}, "Etsy"), ({"research": ""}, "research is missing"),
    ({"headline": "Just do it Monday"}, "trademark"),
    ({"design_prompt": "The Nike swoosh and 'SAME FOCUS'"}, "trademark"),
])
def test_ideas_with_etsy_data_or_brands_are_refused(conn, change, message):
    with pytest.raises(cw.Refused, match=message):
        cw.submit_ideas(conn, [IDEA | {"headline": "Fine"}, IDEA | change])
    assert conn.execute("SELECT COUNT(*) FROM lineage").fetchone()[0] == 0


def _product(conn):
    lid = _idea(conn)
    cw.submit_design(conn, lid, SVG)
    cw.finish_design(conn, lid)
    cw.submit_copy(conn, lid, "Same Focus Gym Shirt", "A shirt.", ["gym"])
    return lid


@pytest.mark.parametrize("title, description, tags, message", [
    ("Gym Shirt 50% off 100% fun", "A shirt.", ["gym"], "only once"),
    ("Gym Shirt", "Made without AI.", ["gym"], "AI was not used"),
    ("Gym Shirt", "A shirt.", ["gymshark"], "trademark"),
    ("Gym Shirt", "A shirt.", ["gym!"], "contains !"),
])
def test_listing_text_that_would_be_blocked_is_refused(conn, title, description, tags, message):
    lid = _idea(conn)
    db.lineage_upsert(conn, lid, image_url="https://img/1.png")
    with pytest.raises(cw.Refused, match=message):
        cw.submit_copy(conn, lid, title, description, tags)
    assert db.lineage_get(conn, lid)["etsy_title"] is None


def test_review_covers_each_version_once_and_decides_nothing(conn):
    lid = _product(conn)
    before = tuple(db.lineage_get(conn, lid))
    (item,) = cw.products_to_review(conn)["items"]
    with pytest.raises(cw.Refused, match="review it again"):
        cw.submit_review(conn, lid, "older", [])
    cw.submit_review(conn, lid, item["version"], ["The cup looks like a bucket."])
    assert cw.products_to_review(conn)["items"] == []
    assert tuple(db.lineage_get(conn, lid)) == before
    db.lineage_upsert(conn, lid, etsy_title="Dan's title")
    assert cw.products_to_review(conn)["items"][0]["version"] != item["version"]
    db.lineage_set_publish_status(conn, lid, "rejected")
    assert cw.products_to_review(conn)["items"] == []
    with pytest.raises(cw.Refused, match="not waiting for a review"):
        cw.submit_review(conn, lid, item["version"], [])


def test_old_products_without_a_drawing_are_not_reviewed(conn):
    lid = _idea(conn)
    db.lineage_upsert(conn, lid, image_url="https://img/1.png", etsy_title="T")
    assert cw.products_to_review(conn)["total_waiting"] == 0


def test_report_facts_and_report(conn):
    lid = _product(conn)
    db.lineage_upsert(conn, lid, printify_draft_url="https://p/1")
    db.lineage_set_draft_status(conn, lid, "drafted")
    publishing._record_failure(conn, db.lineage_get(conn, lid), "p1", "no stock", permanent=True)
    (item,) = cw.products_to_review(conn)["items"]
    cw.submit_review(conn, lid, item["version"], ["Too small."])
    facts = cw.report_facts(conn)
    assert facts["waiting_now"]["products_for_the_owner"] == 1
    assert facts["ideas_added_in_the_last_7_days_by_category_and_decision"] == {
        "Corporate Grind": {"idea approved": 1}}
    assert facts["publishing_problems"][0]["message"] == "no stock"
    assert facts["products_that_can_not_be_published_yet"][0]["reasons"]
    assert facts["claude_review_concerns"][0]["concerns"] == ["Too small."]
    assert facts["previous_report"] is None
    cw.submit_report(conn, "All fine.")
    assert cw.report_facts(conn)["previous_report"]["text"] == "All fine."


def test_long_lists_are_cut(conn):
    for i in range(10):
        lid = cw.submit_ideas(conn, [IDEA | {"headline": f"idea {i}"}])["created"][0]["lineage_id"]
        db.lineage_set_prompt_status(conn, lid, "approved")
    listed = cw.designs_to_draw(conn)
    assert (listed["total_waiting"], len(listed["items"])) == (10, cw.MAX_ITEMS_PER_LIST)


@pytest.mark.parametrize("bad", [
    "not svg", "<svg>", "<svg><script>x</script></svg>", '<svg onload="x()"></svg>',
    '<svg><image href="https://evil/x.png"/></svg>', '<svg><image href=" https://evil"/></svg>',
    '<svg><style>@import "x";</style></svg>', '<svg><rect fill="url( http://evil)"/></svg>',
    "<!DOCTYPE svg><svg></svg>", '<svg><image xlink:href="data:image/svg+xml;base64,AA"/></svg>',
])
def test_unsafe_drawings_are_refused(conn, bad):
    with pytest.raises(cw.Refused):
        cw.submit_design(conn, _idea(conn), bad)


def test_drawings_may_use_their_own_parts(conn):
    parts = ('<linearGradient id="g"><stop stop-color="red"/></linearGradient>'
             '<path id="a" d="M100 450H400V500H100z"/><use href="#a" x="500" fill="url(#g)"/>')
    svg = '<?xml version="1.0"?>\n' + SVG.replace("</svg>", parts + "</svg>\n")
    assert cw.submit_design(conn, _idea(conn), svg)["warnings"] == []
