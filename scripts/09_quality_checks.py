"""Run the Etsy policy and print quality checks on every unpublished product.

Runs after 06 creates the Printify drafts and before the final human check.
Results go to pod.db (product_checks); the local app shows them and
src.quality.publish_blockers() stops a product with a hard failure.

Usage: python scripts/09_quality_checks.py [--recheck]
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import db, quality
from src.quality.checks import BLOCKING, WARN


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recheck", action="store_true",
                        help="check every unpublished product, even if nothing changed")
    args = parser.parse_args(argv)
    load_dotenv()

    conn = db.connect(os.environ.get("POD_DB_PATH", "pod.db"))
    db.run_migrations(conn)
    todo = quality.products_to_check(conn, recheck=args.recheck)
    blocked = 0
    for lineage_id in todo:
        findings = quality.run_checks(conn, lineage_id)
        bad = [f for f in findings if f.severity in BLOCKING]
        blocked += bool(bad)
        print(f"\n{lineage_id[:8]}: {'BLOCKED' if bad else 'ok'}")
        for f in findings:
            if f.severity in BLOCKING or f.severity == WARN:
                print(f"  [{f.severity}] {f.message}")
    conn.close()
    # Exit 0 even with failures: they belong in the app, and pod.db must be committed.
    print(f"\nDone. {len(todo)} checked, {blocked} blocked.")


if __name__ == "__main__":
    main()
