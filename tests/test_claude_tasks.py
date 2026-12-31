"""The tools, limits and instructions of Claude's scheduled tasks."""
import asyncio
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from claude_tasks import guard
from src import db
from tests.test_local_shop import IDEA, SVG

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "claude_tasks" / "skills"
TOOLS = {
    "ideas_so_far", "submit_ideas", "designs_to_draw", "submit_design", "finish_design",
    "view_design", "text_to_write", "submit_copy", "products_to_review", "submit_review",
    "report_facts", "submit_report",
}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "shop.db"))
    c = db.connect(tmp_path / "shop.db")
    db.run_migrations(c)
    yield c
    c.close()


# ── the shop tools, started the way Claude starts them ────────────────────────

def test_a_week_through_the_real_server(conn, tmp_path):
    from mcp import ClientSession, StdioServerParameters, stdio_client

    async def session():
        params = StdioServerParameters(
            command=sys.executable, args=[str(ROOT / "scripts" / "claude_shop.py")],
            cwd=tmp_path, env={"POD_DB_PATH": str(tmp_path / "shop.db")})
        async with stdio_client(params) as streams, ClientSession(*streams) as s:
            await s.initialize()

            async def call(tool, **given):
                answer = await s.call_tool(tool, given)
                kinds = [c.type for c in answer.content]
                return "".join(c.text for c in answer.content if c.type == "text"), kinds

            # The whole list, so a tool that approves or publishes can't slip in.
            assert {t.name for t in (await s.list_tools()).tools} == TOOLS

            created = json.loads((await call("submit_ideas", ideas=[IDEA]))[0])["created"]
            lid = created[0]["lineage_id"]
            answer, kinds = await call("submit_design", lineage_id=lid, svg=SVG)
            assert "not waiting for a design" in answer and kinds == ["text"]
            db.lineage_set_prompt_status(conn, lid, "approved")          # the owner
            assert lid in (await call("designs_to_draw"))[0]
            answer, kinds = await call("submit_design", lineage_id=lid,
                                       svg=SVG.replace('"200"', '"400"'))
            assert "outside the canvas" in answer and kinds == ["text", "image"]
            answer, kinds = await call("submit_design", lineage_id=lid, svg=SVG)
            assert "saved" in answer and kinds == ["text", "image"]
            await call("finish_design", lineage_id=lid)
            assert (await call("view_design", lineage_id=lid))[1] == ["image"]
            assert lid in (await call("text_to_write"))[0]
            await call("submit_copy", lineage_id=lid, title="Same Focus Shirt",
                       description="A shirt.", tags=["gym"])
            item = json.loads((await call("products_to_review"))[0])["items"][0]
            await call("submit_review", lineage_id=lid, version=item["version"], concerns=["Dull."])
            assert "waiting_now" in (await call("report_facts"))[0]
            await call("submit_report", text="**Nothing** needs you.")
            return lid

    lid = asyncio.run(asyncio.wait_for(session(), 100))
    row = db.lineage_get(conn, lid)
    assert row["etsy_title"] == "Same Focus Shirt" and row["publish_status"] == "unreviewed"
    assert json.loads(db.claude_review(conn, lid)["concerns_json"]) == ["Dull."]
    assert db.latest_shop_report(conn)["body"] == "**Nothing** needs you."


def test_the_server_does_not_read_keys():
    names = runpy.run_path(str(ROOT / "scripts" / "claude_shop.py"))["SETTINGS"]
    assert not [n for n in names if re.search("KEY|TOKEN|SECRET|PASSWORD", n)]


# ── the guard ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tool, given", [
    ("mcp__shop__submit_ideas", {}), ("Skill", {"skill": "shop-ideas"}), ("ToolSearch", {}),
    ("WebFetch", {"url": "https://www.reddit.com/r/gym"}),
    ("WebSearch", {"query": "desk job lifters", "allowed_domains": ["bbc.com"]}),
])
def test_guard_allows_the_work(tool, given):
    assert guard.decide(tool, given) == {"permissionDecision": "allow"}


@pytest.mark.parametrize("tool, given", [
    ("Bash", {"command": "ls"}), ("PowerShell", {}), ("Read", {"file_path": ".env"}), ("Write", {}),
    ("Edit", {}), ("Agent", {}), ("SomeFutureTool", {}), ("Skill", {"skill": "update-config"}),
    ("Skill", {}), ("mcp__claude_ai_Printify__publish", {}), ("mcp__shopify__x", {}),
    ("mcp__computer-use__left_click", {}), ("mcp__claude-in-chrome__navigate", {}),
    ("WebFetch", {"url": "https://www.etsy.com/search?q=gym"}), ("WebFetch", {"url": "https://ETSY.com"}),
    ("WebFetch", {"url": "https://web.archive.org/web/2026/https://www.etsy.com/shop/x"}),
    ("WebFetch", {"url": "https://i.etsystatic.com/1.jpg"}), ("WebFetch", {"url": "https://app.erank.com/x"}),
    ("WebSearch", {"query": "best selling gym shirts on Etsy"}),
    ("WebSearch", {"query": "gym", "allowed_domains": ["www.etsy.com"]}),
])
def test_guard_refuses_everything_else(tool, given):
    assert guard.decide(tool, given)["permissionDecision"] == "deny"


def test_searches_leave_out_etsy():
    given = {"query": "gym jokes", "blocked_domains": ["x.com"]}
    changed = guard.decide("WebSearch", given)["updatedInput"]
    assert changed["query"] == "gym jokes" and {"etsy.com", "x.com"} <= set(changed["blocked_domains"])


@pytest.mark.parametrize("sent, code, said", [
    ('{"tool_name": "Bash", "tool_input": {}}', 0, '"permissionDecision": "deny"'),
    ("not json", 2, "nothing is allowed"), ("{}", 2, "nothing is allowed"),
])
def test_guard_as_claude_runs_it(sent, code, said):
    done = subprocess.run([sys.executable, str(ROOT / "claude_tasks" / "guard.py")], input=sent,
                          capture_output=True, text=True)
    assert done.returncode == code and said in done.stdout + done.stderr


# ── the folder the tasks run in ───────────────────────────────────────────────

def _setup(folder):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "setup_claude_tasks.py"), str(folder)],
                          capture_output=True, text=True)


def test_setup_makes_a_locked_down_folder_and_can_run_again(tmp_path):
    folder = tmp_path / "with space" / "tasks"
    for _ in range(2):
        done = _setup(folder)
        assert done.returncode == 0, done.stderr
        (folder / ".claude" / "skills" / "shop-ideas" / "SKILL.md").write_text("old")
    assert _setup(folder).returncode == 0
    assert "old" != (folder / ".claude" / "skills" / "shop-ideas" / "SKILL.md").read_text("utf-8")
    settings = json.loads((folder / ".claude" / "settings.json").read_text("utf-8"))
    assert {"Bash", "PowerShell", "Read", "Edit", "Write"} <= set(settings["permissions"]["deny"])
    assert settings["permissions"]["defaultMode"] == "dontAsk"
    assert settings["disableClaudeAiConnectors"] is True
    (servers,) = json.loads((folder / ".mcp.json").read_text("utf-8")).values()
    assert list(servers) == ["shop"] and "env" not in servers["shop"]
    (hook,) = settings["hooks"]["PreToolUse"][0]["hooks"]
    done = subprocess.run([hook["command"], *hook["args"]], input='{"tool_name": "Bash"}',
                          capture_output=True, text=True, cwd=folder)
    assert '"deny"' in done.stdout


def test_setup_stays_away_from_other_folders(tmp_path):
    (tmp_path / "taxes.txt").touch()
    for folder in (tmp_path, ROOT / "tasks", ROOT.parent):
        assert _setup(folder).returncode == 1
    assert [p.name for p in tmp_path.iterdir()] == ["taxes.txt"] and not (ROOT / "tasks").exists()


# ── the instructions ──────────────────────────────────────────────────────────

def test_every_skill_is_complete_and_names_real_tools():
    assert {p.name for p in SKILLS.iterdir()} == guard.SKILLS
    named = set()
    for name in guard.SKILLS:
        text = (SKILLS / name / "SKILL.md").read_text("utf-8")
        assert text.startswith(f"---\nname: {name}\ndescription: ")
        named |= set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", text))
    fields = {"design_prompt", "drawing_saved"}
    assert named - fields == TOOLS


def test_dashboard_shows_research_review_and_report(conn, monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st

    from src import claude_work as cw
    cw.submit_ideas(conn, [IDEA | {"headline": "ANOTHER"}])
    lid = cw.submit_ideas(conn, [IDEA])["created"][0]["lineage_id"]
    db.lineage_set_prompt_status(conn, lid, "approved")
    cw.submit_design(conn, lid, SVG)
    cw.finish_design(conn, lid)
    cw.submit_copy(conn, lid, "Same Focus Shirt", "A shirt.", ["gym"])
    db.lineage_upsert(conn, lid, printify_draft_url="https://p/1", price_cents=2500,
                      mockup_urls_json="[]")
    db.lineage_set_draft_status(conn, lid, "drafted")
    (item,) = cw.products_to_review(conn)["items"]

    def page(tab):
        st.cache_resource.clear()
        app = testing.AppTest.from_file(str(ROOT / "scripts" / "approve_app.py"), default_timeout=30)
        app.query_params["tab"] = tab
        app.run()
        assert not app.exception
        return "\n".join(e.value for e in [*app.markdown, *app.caption, *app.text, *app.info])

    assert "Claude's web research:** No evidence found" in page("ideas")
    assert "Claude has not reviewed this version" in page("products")
    cw.submit_review(conn, lid, item["version"], ["The cup looks like a bucket."])
    assert "The cup looks like a bucket." in page("products")
    assert "no report yet" in page("report")
    cw.submit_report(conn, "Two ideas need you.")
    assert "Two ideas need you." in page("report")
