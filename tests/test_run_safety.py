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
