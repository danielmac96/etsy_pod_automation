"""Turn Claude's saved drawings into print files, for free and on this computer.

For every idea approved at check 1 that has a drawing: check the layout again, render
a transparent PNG at print size into data/designs, and link it to the product. The
quality checks (09) and check 2 follow later, as for any other design.

A drawing that fails the checks is removed, so the idea asks for a new one.
Any other error leaves the drawing in place for the next run.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import claude_work, db, drawing, print_prep  # noqa: E402


def main() -> None:
    load_dotenv()
    conn = db.connect(db.shop_path())
    db.run_migrations(conn)
    done, removed, failed = 0, 0, 0
    drawings = db.drawings_waiting(conn)
    for row in drawings:
        lineage_id, svg = row["lineage_id"], row["svg"]
        try:
            problems = claude_work.check_drawing(row, svg).problems
            if problems:
                raise drawing.BadDrawing(" ".join(problems))
            image = print_prep.save_design(lineage_id, drawing.print_file(svg))
        except drawing.BadDrawing as e:
            db.drop_drawing(conn, lineage_id, svg)
            removed += 1
            print(f"{lineage_id[:8]}: removed, needs a new drawing. {e}")
            continue
        except (OSError, RuntimeError) as e:
            failed += 1
            print(f"{lineage_id[:8]}: not finished, will be tried again. {e}")
            continue
        if db.link_print_file(conn, lineage_id, svg, image):
            done += 1
            print(f"{lineage_id[:8]}: print file ready ({image})")
        else:
            print(f"{lineage_id[:8]}: skipped, the idea or its drawing just changed")
    waiting = len(db.lineage_pending_for_stage(conn, "image_gen")) - failed
    conn.close()

    detail = f"{done} print files made."
    if removed:
        detail += f" {removed} drawings had problems and need to be drawn again."
    if waiting:
        detail += f" {waiting} approved ideas are waiting for a drawing."
    Path("notify_context.json").write_text(
        json.dumps({"count": done, "stage": "images", "detail": detail, "items": []}),
        encoding="utf-8")
    print(f"\nDone. {detail}")
    if failed:
        raise SystemExit(f"{failed} print files could not be made.")


if __name__ == "__main__":
    main()
