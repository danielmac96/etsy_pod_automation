"""Idea generation must not touch Etsy data unless RESEARCH_USE_ETSY is on."""
from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path

import pytest
from google import genai

from src import db, etsy_factory, gemini_client
from src.db import Concept, DesignBriefRow, Theme

ROOT = Path(__file__).resolve().parent.parent
THEME = {"theme_name": "Meeting Deload", "description": "d", "category": "Recovery Mode",
         "cultural_tension": "rest days booked as meetings"}
CONCEPT = {"concept_name": "Calendar Rest", "headline_text": "DELOAD WEEK",
           "visual_concept": "a blocked calendar", "style_tags": ["retro"],
           "differentiation_note": "dry", "evidence_listing_ids": [123]}


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("ETSY_API_KEY", "test")       # present, and still unused
    monkeypatch.setenv("ETSY_USE_MCP", "1")
    monkeypatch.setenv("RESEARCH_USE_ETSY", "0")
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "pod.db"))
    monkeypatch.setattr(genai, "Client", lambda **_: None)
    conn = db.connect(tmp_path / "pod.db")
    db.run_migrations(conn, ROOT / "migrations")
    # A published design whose Etsy favorites grew: the signal that must stay out.
    db.create_run(conn, "old", {}, "voice")
    db.insert_theme(conn, Theme(theme_id="t", run_id="old", theme_name="Older Theme",
                                description="d", category="Gym Flex", cultural_tension="x"))
    db.insert_concepts(conn, [Concept(
        concept_id="c", theme_id="t", concept_name="c", headline_text="ETSY WINNER",
        visual_concept="v", style_tags=["neon"], evidence_listing_ids=[])])
    db.insert_briefs(conn, [DesignBriefRow(
        brief_id="b", run_id="old", concept_id="c", rank=1, category="Gym Flex",
        headline_text="ETSY WINNER", visual_concept="v", style_tags=["neon"],
        image_prompt_seed="s", saturation="low", volume_signal="high", composite_score=1.0)])
    lid = db.lineage_create(conn, prompt_text="ETSY WINNER prompt", category="Gym Flex",
                            brief_id="b")
    db.record_stats(conn, lid, 10, 1)
    db.record_stats(conn, lid, 90, 40)
    yield tmp_path, conn
    conn.close()


def run_script(monkeypatch, name, *args):
    monkeypatch.setattr(sys, "argv", [name, *args])
    runpy.run_path(str(ROOT / "scripts" / name), run_name="__main__")


def test_research_makes_briefs_with_no_etsy_data(workdir, monkeypatch):
    tmp_path, conn = workdir
    prompts = []

    def fake(_client, prompt, **_):
        prompts.append(prompt)
        if "weekly DESIGN THEMES" in prompt:
            return [THEME]
        if "designing graphic-tee CONCEPTS" in prompt:
            return [CONCEPT]
        assert "chief curator" in prompt, "only themes, concepts and ranking may run"
        cid = conn.execute("SELECT concept_id FROM concepts WHERE concept_id != 'c'").fetchone()[0]
        return [{"concept_id": cid, "rank": 1, "image_prompt_seed": "seed",
                 "scores": {"originality": 1, "voice_fit": 1, "image_feasibility": 1}}]

    def no_etsy(*_, **__):
        raise AssertionError("Etsy must not be contacted")

    monkeypatch.setattr(gemini_client, "generate_json", fake)
    monkeypatch.setattr(etsy_factory, "get_etsy_client", no_etsy)
    run_script(monkeypatch, "01_research.py", "--db-path", str(tmp_path / "pod.db"))

    [brief] = json.loads((tmp_path / "design_briefs.json").read_text())["briefs"]
    assert brief["evidence"]["search_volume_signal"] == "unknown"
    assert brief["evidence"]["supporting_listings"] == []
    row = conn.execute("SELECT * FROM design_briefs WHERE brief_id != 'b'").fetchone()
    assert (row["saturation"], row["volume_signal"], row["composite_score"]) == ("unknown", "unknown", 1.0)
    assert conn.execute("SELECT COUNT(*) FROM etsy_probes").fetchone()[0] == 0

    sent = "\n".join(prompts)
    assert len(prompts) == 3
    assert "Older Theme" in sent                       # the shop's own history still steers
    for leaked in ("ETSY WINNER", "favs", "COMPETITOR SAMPLE", "MINED LANDSCAPE", '"mining"'):
        assert leaked not in sent


@pytest.mark.parametrize("flag,expected", [("0", False), ("1", True)])
def test_prompt_step_uses_etsy_signals_only_when_allowed(workdir, monkeypatch, flag, expected):
    tmp_path, _ = workdir
    monkeypatch.setenv("RESEARCH_USE_ETSY", flag)
    (tmp_path / "design_briefs.json").write_text(json.dumps({"run_id": "old", "briefs": [{
        "brief_id": "b", "concept_name": "n", "category": "Gym Flex", "design_brief": {},
        "evidence": {"search_volume_signal": "high", "etsy_tag_overlap": ["leaky tag"]}}]}))
    prompts = []
    monkeypatch.setattr(gemini_client, "generate_json",
                        lambda _c, prompt, **_: prompts.append(prompt) or ["a prompt"])
    run_script(monkeypatch, "02_generate_prompts.py")
    sent = "\n".join(prompts)
    assert ("ETSY WINNER" in sent) is expected
    assert ("leaky tag" in sent) is expected


@pytest.mark.parametrize("volume,saturation,shown,hidden", [
    ("unknown", "unknown", "No market data was used", "Etsy demand"),
    ("high", "low", "Etsy demand", "No market data was used"),
])
def test_check_1_says_when_there_is_no_market_data(workdir, volume, saturation, shown, hidden):
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st
    st.cache_resource.clear()  # each test has its own database
    _, conn = workdir
    conn.execute("UPDATE design_briefs SET volume_signal = ?, saturation = ?", (volume, saturation))
    conn.commit()
    app = testing.AppTest.from_file(str(ROOT / "scripts" / "approve_app.py"), default_timeout=30)
    app.query_params["tab"] = "ideas"
    app.run()
    assert not app.exception
    page = "\n".join(e.value for e in [*app.markdown, *app.caption])
    assert shown in page
    assert hidden not in page
