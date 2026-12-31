"""The only tools Claude's scheduled tasks get: an MCP server for the shop.

Claude starts it itself, from the folder made by scripts/setup_claude_tasks.py. It
runs on this computer and talks over stdin and stdout, so it opens no network port.
The rules are in src/claude_work.py. No tool can approve, reject or publish.
"""
from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

from dotenv import dotenv_values
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import claude_work, db  # noqa: E402

# Read from .env by name, so the API keys in it never reach this process.
SETTINGS = ("POD_DB_PATH", "ETSY_PRODUCTION_PARTNER_CONFIRMED", "POD_PRINT_WIDTH_IN",
            "POD_PRINT_SCALE", "POD_VARIANT_COLORS")

server = MCPServer("shop", log_level="WARNING")


class Idea(BaseModel):
    headline: str = Field(description="The exact slogan on the shirt, at most 120 characters")
    theme: str = Field(description="The shared feeling or moment behind it, at most 120 characters")
    category: str = Field(description="One of the shop's categories")
    visual_concept: str = Field(description="What the shirt looks like, for the owner")
    target_buyer: str = Field(description="Who buys it, at most 300 characters")
    why_different: str = Field(description="What makes it stand out, at most 600 characters")
    design_prompt: str = Field(description="Drawing instructions, with the exact slogan once in "
                                           "double quotes, at most 2000 characters")
    research: str = Field(description="What web research supports it, with links, or that nothing "
                                      "was found. At most 1000 characters. Never Etsy data")


@contextmanager
def shop():
    """The database, with refusals turned into an answer Claude can act on."""
    conn = db.connect(db.shop_path())
    try:
        db.run_migrations(conn)
        yield conn
    except claude_work.Refused as e:
        raise ToolError(f"Not saved: {e}") from None
    finally:
        conn.close()


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1)


@server.tool()
def ideas_so_far() -> str:
    """Past ideas with the owner's decisions, and how many still wait for the owner."""
    with shop() as conn:
        return _json(claude_work.ideas_so_far(conn))


@server.tool()
def submit_ideas(ideas: list[Idea]) -> str:
    """Send 1 to 20 ideas to the owner, who approves or rejects each one. Slogans the
    shop already has are skipped. One refused idea stops the whole list."""
    with shop() as conn:
        return _json(claude_work.submit_ideas(conn, [i.model_dump() for i in ideas]))


@server.tool()
def designs_to_draw() -> str:
    """The drawing rules, and up to 8 approved ideas that need a drawing."""
    with shop() as conn:
        return _json(claude_work.designs_to_draw(conn))


@server.tool(structured_output=False)
def submit_design(lineage_id: str, svg: str) -> list:
    """Save an SVG drawing. Answers with problems, warnings and a picture of the result.
    Submit again to replace it, until finish_design."""
    try:
        with shop() as conn:
            saved = claude_work.submit_design(conn, lineage_id, svg)
    except ToolError as e:
        if preview := getattr(e.__context__, "preview", None):
            return [str(e), Image(data=preview, format="png")]
        raise
    preview = Path(saved.pop("preview")).read_bytes()
    return [_json(saved), Image(data=preview, format="png")]


@server.tool()
def finish_design(lineage_id: str) -> str:
    """Make the print file from the saved drawing. After this the drawing can't change."""
    with shop() as conn:
        claude_work.finish_design(conn, lineage_id)
    return "The print file is ready. The design now waits for listing text."


@server.tool(structured_output=False)
def view_design(lineage_id: str) -> Image:
    """A picture of the finished design, or of the saved drawing."""
    with shop() as conn:
        return Image(data=claude_work.design_image(conn, lineage_id), format="png")


@server.tool()
def text_to_write() -> str:
    """Up to 8 finished designs that need a title, description and tags."""
    with shop() as conn:
        return _json(claude_work.text_to_write(conn))


@server.tool()
def submit_copy(lineage_id: str, title: str, description: str, tags: list[str]) -> str:
    """Save the listing text for a design. It can be saved once. The two disclosure lines
    Etsy requires are added to the description when they are missing."""
    with shop() as conn:
        return _json(claude_work.submit_copy(conn, lineage_id, title, description, tags))


@server.tool()
def products_to_review() -> str:
    """Up to 8 products with listing text that Claude has not reviewed in this version."""
    with shop() as conn:
        return _json(claude_work.products_to_review(conn))


@server.tool()
def submit_review(lineage_id: str, version: str, concerns: list[str]) -> str:
    """Save review notes for the owner. An empty list means nothing to point out.
    `version` comes from products_to_review."""
    with shop() as conn:
        return _json(claude_work.submit_review(conn, lineage_id, version, concerns))


@server.tool()
def report_facts() -> str:
    """The state of the shop for the weekly report."""
    with shop() as conn:
        return _json(claude_work.report_facts(conn))


@server.tool()
def submit_report(text: str) -> str:
    """Save the weekly report, in Markdown, for the owner's dashboard."""
    with shop() as conn:
        claude_work.submit_report(conn, text)
    return "Saved."


if __name__ == "__main__":
    for name, value in dotenv_values(ROOT / ".env").items():
        if name in SETTINGS and value:
            os.environ.setdefault(name, value)
    server.run()
