"""Tests for the failures that used to pass unnoticed or lose paid work."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
from PIL import Image

from src import db, etsy_auth
from src.etsy_client import EtsyAuthError, EtsyClient
from src.research import probes as probe_mod

ROOT = Path(__file__).resolve().parent.parent
ETSY_VARS = ("ETSY_API_KEY", "ETSY_SHARED_SECRET", "ETSY_ACCESS_TOKEN",
             "ETSY_REFRESH_TOKEN", "ETSY_USE_MCP")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No test may read real credentials or touch the real pod.db."""
    for k in ETSY_VARS + ("GEMINI_API_KEY",):
        monkeypatch.setenv(k, "")
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "pod.db"))
    monkeypatch.setattr(etsy_auth, "_CACHE_PATH", tmp_path / "token.json")
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "pod.db")
    db.run_migrations(c)
    yield c
    c.close()


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace(".py", "_mod"), ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def response(status=200, body=None):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body or {}).encode()
    r.url = "https://example.test/?key=SECRET"
    return r


# ── Etsy key format ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("key, secret, expected", [
    ("abc", "xyz", "abc:xyz"),
    ("abc:xyz", "", "abc:xyz"),
    ("abc:xyz", "other", "abc:xyz"),
    (" abc\n", " xyz\n", "abc:xyz"),
    ("abc", "", "abc"),
    ("", "xyz", ""),
])
def test_api_key_header(key, secret, expected):
    assert etsy_auth.api_key_header(key, secret) == expected


def test_client_sends_keystring_and_secret(tmp_path):
    session = MagicMock()
    session.get.return_value = response(200, {"results": []})
    EtsyClient("abc", tmp_path, shared_secret="xyz", session=session).search_listings("q")
    assert session.get.call_args.kwargs["headers"]["x-api-key"] == "abc:xyz"


def test_oauth_refresh_uses_keystring_only(monkeypatch):
    post = MagicMock(return_value=response(200, {"access_token": "t"}))
    monkeypatch.setattr(etsy_auth.requests, "post", post)
    etsy_auth.refresh_access_token("abc:xyz", "r")
    assert post.call_args.kwargs["data"]["client_id"] == "abc"


# ── failed searches ───────────────────────────────────────────────────────────

THEME = db.Theme(theme_id="t", run_id="r", theme_name="n", description="d",
                 category="Gym Flex", cultural_tension="c")


@pytest.mark.parametrize("status", [401, 403])
def test_refused_key_stops_after_one_request(tmp_path, status):
    session = MagicMock()
    session.get.return_value = response(status, {"error": "Shared secret is required"})
    client = EtsyClient("abc", tmp_path, session=session)
    with pytest.raises(EtsyAuthError, match="Shared secret is required"):
        probe_mod.run_probes(etsy_client=client, theme=THEME,
                             probes=[{"query": "a"}, {"query": "b"}])
    assert session.get.call_count == 1


def test_failed_search_is_not_stored_as_an_empty_one(conn):
    db.create_run(conn, "r", {}, "voice")
    db.insert_theme(conn, THEME)
    client = MagicMock()
    client.search_listings.side_effect = [
        RuntimeError("Etsy is down"),
        SimpleNamespace(listings=[], cache_hit=False, raw_response_path="x"),
    ]
    for probe, _rows in probe_mod.run_probes(etsy_client=client, theme=THEME,
                                             probes=[{"query": "a"}]):
        db.insert_probe(conn, probe)
    errors = [r["error"] for r in conn.execute("SELECT error FROM etsy_probes ORDER BY rowid")]
    assert errors == ["RuntimeError: Etsy is down", None]


def test_etsy_research_without_key_fails_before_calling_gemini(tmp_path):
    p = subprocess.run([sys.executable, ROOT / "scripts" / "01_research.py",
                        "--db-path", str(tmp_path / "x.db")],
                       cwd=tmp_path, capture_output=True, text=True,
                       env={**os.environ, "RESEARCH_USE_ETSY": "1"})
    assert p.returncode == 1
    assert "ETSY_API_KEY is not set" in p.stderr


# ── stats sync ────────────────────────────────────────────────────────────────

def published(conn, listing_id):
    lid = db.lineage_create(conn, prompt_text="p", category="Gym Flex")
    db.lineage_upsert(conn, lid, etsy_listing_url=f"https://www.etsy.com/listing/{listing_id}")
    return lid


def test_stats_sync_records_deltas_and_reports_failures(conn, monkeypatch):
    monkeypatch.setenv("ETSY_API_KEY", "abc")
    monkeypatch.setenv("ETSY_SHARED_SECRET", "xyz")
    good, bad = published(conn, 1), published(conn, 2)
    db.record_stats(conn, good, 10, 1)
    stats = load_script("07_track_stats.py")
    seen = []

    def get(url, headers, **_):
        seen.append(headers["x-api-key"])
        return response(200, {"views": 15, "num_favorers": 4}) if url.endswith("/1") else response(500)

    monkeypatch.setattr(stats.requests, "get", get)
    with pytest.raises(SystemExit, match="1 listing"):
        stats.main()
    assert set(seen) == {"abc:xyz"}
    rows = conn.execute("SELECT * FROM listing_stats WHERE lineage_id = ? ORDER BY snapshot_id", (good,)).fetchall()
    assert (rows[-1]["views_delta"], rows[-1]["favorites_delta"]) == (5, 3)
    assert not conn.execute("SELECT 1 FROM listing_stats WHERE lineage_id = ?", (bad,)).fetchall()


def test_top_performers_include_designs_without_a_brief(conn):
    lid = published(conn, 1)
    db.record_stats(conn, lid, 10, 1)
    db.record_stats(conn, lid, 30, 6)
    (top,) = db.get_top_performers(conn)
    assert (top["category"], top["fav_total"], top["views_total"], top["last_favs"]) == ("Gym Flex", 5, 20, 6)


# ── paid images ───────────────────────────────────────────────────────────────

@pytest.fixture
def images(conn, monkeypatch):
    """Script 03 with every outside service faked. `images.paid` counts purchases."""
    monkeypatch.setenv("FAL_KEY", "f")
    monkeypatch.setenv("IMGBB_API_KEY", "SECRET")
    mod = load_script("03_generate_images.py")
    paid: list[str] = []

    def run(_model, arguments):
        paid.append(arguments["prompt"])
        return {"images": [{"url": f"https://fal.test/{len(paid)}.png"}]}

    monkeypatch.setattr(mod.fal_client, "run", run)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod.requests, "get", lambda url, **k: response(200))
    monkeypatch.setattr(mod.requests, "post",
                        lambda url, **k: response(200, {"data": {"url": "https://ibb.test/a.png"}}))
    mod.paid = paid
    return mod


def approved(conn, n):
    ids = [db.lineage_create(conn, prompt_text=f"p{i}", category="Gym Flex") for i in range(n)]
    for i in ids:
        db.lineage_set_prompt_status(conn, i, "approved")
    return ids


def row(conn, lid):
    return conn.execute("SELECT * FROM lineage WHERE lineage_id = ?", (lid,)).fetchone()


def test_failed_upload_resumes_without_paying_twice(conn, images, monkeypatch, capsys):
    (lid,) = approved(conn, 1)
    ok = images.requests.post
    monkeypatch.setattr(images.requests, "post", lambda url, **k: response(503))
    with pytest.raises(SystemExit, match="No image"):
        images.main()
    assert row(conn, lid)["generated_image_url"] == "https://fal.test/1.png"
    assert row(conn, lid)["image_url"] is None
    assert "SECRET" not in capsys.readouterr().out

    monkeypatch.setattr(images.requests, "post", ok)
    images.main()
    assert len(images.paid) == 1
    assert row(conn, lid)["image_url"] == "https://ibb.test/a.png"


def test_uploads_the_print_file(conn, images, monkeypatch, tmp_path):
    script = load_script("03_generate_images.py")
    source = tmp_path / "a.png"
    source.write_bytes(b"design")
    monkeypatch.setattr(script, "prepare", lambda data: data + b" ready")
    assert script.make_print_file(source).read_bytes() == b"design ready"
    assert source.read_bytes() == b"design"  # the paid original stays

    def refuse(_):
        raise script.CannotPrepare("dark background")
    monkeypatch.setattr(script, "prepare", refuse)
    assert script.make_print_file(source) == source


def test_one_bad_prompt_does_not_stop_the_rest(conn, images, monkeypatch):
    ids = approved(conn, 3)
    run = images.fal_client.run

    def flaky(model, arguments):
        if ", p1, " in arguments["prompt"]:
            raise RuntimeError("content policy")
        return run(model, arguments)

    monkeypatch.setattr(images.fal_client, "run", flaky)
    images.main()
    assert sum(row(conn, i)["image_url"] is not None for i in ids) == 2
    ctx = json.loads(Path("notify_context.json").read_text())
    assert ctx["count"] == 2 and "1 not finished" in ctx["detail"]


def test_stops_paying_when_hosting_is_down(conn, images, monkeypatch):
    approved(conn, 5)
    monkeypatch.setattr(images.requests, "post", lambda url, **k: response(503))
    with pytest.raises(SystemExit):
        images.main()
    assert len(images.paid) == 2


def test_expired_image_is_generated_again_next_run(conn, images, monkeypatch):
    (lid,) = approved(conn, 1)
    db.lineage_upsert(conn, lid, generated_image_url="https://fal.test/old.png")
    ok = images.requests.get
    monkeypatch.setattr(images.requests, "get", lambda url, **k: response(404))
    with pytest.raises(SystemExit):
        images.main()
    monkeypatch.setattr(images.requests, "get", ok)
    images.main()
    assert len(images.paid) == 1 and row(conn, lid)["image_url"]


@pytest.mark.parametrize("score, status", [(2, "rejected"), (9, "unreviewed")])
def test_quality_screen(conn, images, monkeypatch, score, status):
    (lid,) = approved(conn, 1)
    design = response(200)
    out = io.BytesIO()
    Image.new("RGBA", (64, 64)).save(out, "PNG")
    design._content = out.getvalue()
    monkeypatch.setattr(images.requests, "get", lambda url, **k: design)
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setattr(images, "generate_json", lambda *a, **k: {"score": score, "issues": ["x"]})
    images.main()
    assert (row(conn, lid)["image_status"], row(conn, lid)["ai_score"]) == (status, score)


# ── workflow state saving ─────────────────────────────────────────────────────

def test_save_state_pushes_rows_still_in_the_wal(tmp_path):
    def git(*a, cwd):
        return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout

    git("init", "-q", "--bare", "-b", "master", "remote.git", cwd=tmp_path)
    git("clone", "-q", "remote.git", "work", cwd=tmp_path)
    work = tmp_path / "work"
    git("checkout", "-q", "-B", "master", cwd=work)
    git("config", "push.default", "current", cwd=work)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    # A killed run: the row is committed to the WAL, and no connection closes cleanly.
    subprocess.run([sys.executable, "-c",
                    "import os, sqlite3; c = sqlite3.connect('pod.db');"
                    "c.execute('PRAGMA journal_mode=WAL'); c.execute('CREATE TABLE t(x)');"
                    "c.execute('INSERT INTO t VALUES (7)'); c.commit(); os._exit(1)"], cwd=work)
    assert (work / "pod.db-wal").stat().st_size > 0
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    subprocess.run([ROOT / ".github/scripts/save_state.sh", "auto: test", "pod.db", "missing.json"],
                   cwd=work, check=True, env=env, capture_output=True)
    git("clone", "-q", "remote.git", "check", cwd=tmp_path)
    import sqlite3
    c = sqlite3.connect(tmp_path / "check" / "pod.db")
    assert c.execute("SELECT x FROM t").fetchall() == [(7,)]
    c.close()
