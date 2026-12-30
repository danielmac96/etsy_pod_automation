"""The database on the owner's computer, and what Claude's tasks may add to it."""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src import claude_work as cw
from src import db

ROOT = Path(__file__).resolve().parent.parent
IDEA = {
    "headline": "SAME FOCUS", "theme": "Desk lifters", "category": "Corporate Grind",
    "visual_concept": "Two stacked words", "target_buyer": "Lifters with desk jobs",
    "why_different": "No drawing, just type", "design_prompt": "Bold text 'SAME FOCUS'",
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
    assert cw.work(conn)["needs_design"] == []
    db.lineage_set_prompt_status(conn, lid, "approved")
    assert cw.work(conn)["needs_design"][0]["headline"] == "SAME FOCUS"
    cw.submit_design(conn, lid, SVG)
    assert cw.work(conn)["needs_design"] == []
    db.lineage_upsert(conn, lid, image_url="https://img/1.png")
    assert cw.work(conn)["needs_copy"][0]["lineage_id"] == lid
    cw.submit_copy(conn, lid, "Title", "Description", ["gym", "café"])
    row = db.lineage_get(conn, lid)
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


def test_work_holds_no_etsy_numbers(conn):
    db.record_stats(conn, _idea(conn), 98765, 43210)
    text = json.dumps(cw.work(conn))
    assert "98765" not in text and "43210" not in text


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


def _command(*args):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "claude_shop.py"), *map(str, args)],
                          capture_output=True, text=True)


def test_command(conn, tmp_path):
    (tmp_path / "ideas.json").write_text(json.dumps([IDEA]))
    lid = json.loads(_command("ideas", tmp_path / "ideas.json").stdout)["created"][0]["lineage_id"]
    db.lineage_set_prompt_status(conn, lid, "approved")
    (tmp_path / "d.svg").write_text(SVG)
    assert _command("design", lid, tmp_path / "d.svg").returncode == 0
    assert json.loads(_command("work").stdout)["needs_design"] == []
    bad = _command("copy", lid, tmp_path / "ideas.json")
    assert bad.returncode == 1 and "Not saved" in bad.stderr
    for args in (["approve", lid], ["work", "x"], []):
        assert _command(*args).returncode == 1
    assert db.lineage_get(conn, lid)["publish_status"] == "unreviewed"
