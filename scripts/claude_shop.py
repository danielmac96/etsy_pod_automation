"""The only command Claude's scheduled tasks need. It cannot approve or publish.

    python scripts/claude_shop.py work
    python scripts/claude_shop.py ideas  ideas.json
    python scripts/claude_shop.py design LINEAGE_ID design.svg
    python scripts/claude_shop.py copy   LINEAGE_ID copy.json

ideas.json is a list of objects with headline, theme, category, visual_concept,
target_buyer, why_different and design_prompt. copy.json has title, description
and tags. "work" also gives the drawing rules and fonts. "design" checks the layout and
answers with warnings and a preview image to look at; submit again to replace it.
The answer is printed as JSON. A refused submission exits with 1.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import claude_work, db  # noqa: E402

ARGUMENTS = {"work": 0, "ideas": 1, "design": 2, "copy": 2}


def run(conn, command: str, args: list[str]):
    if command == "work":
        return claude_work.work(conn)
    text = Path(args[-1]).read_text(encoding="utf-8")
    if command == "design":
        return claude_work.submit_design(conn, args[0], text)
    data = json.loads(text)
    if command == "ideas":
        return claude_work.submit_ideas(conn, data)
    if not isinstance(data, dict):
        raise claude_work.Refused("copy.json must hold title, description and tags")
    claude_work.submit_copy(conn, args[0], data.get("title"), data.get("description"),
                            data.get("tags"))
    return {"saved": args[0]}


def main() -> None:
    command, args = (sys.argv[1:2] or [""])[0], sys.argv[2:]
    if ARGUMENTS.get(command) != len(args):
        raise SystemExit(__doc__)
    conn = db.connect(db.shop_path())
    try:
        db.run_migrations(conn)
        # ASCII output, so it prints on any computer's terminal.
        print(json.dumps(run(conn, command, args), indent=2))
    except (claude_work.Refused, OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise SystemExit(f"Not saved: {e}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
