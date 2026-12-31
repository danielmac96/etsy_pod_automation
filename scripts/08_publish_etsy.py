"""Publish approved products to Etsy through Printify.

    python scripts/08_publish_etsy.py                     publish, then confirm
    python scripts/08_publish_etsy.py --check-only        only confirm earlier sends
    python scripts/08_publish_etsy.py --retry LINEAGE_ID  release a product that
                                                          needs attention, then run

Only products a person approved at the final check are published. See
src/publishing.py for how double publishing is prevented.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import db, printify, publishing


def summarize(result: publishing.Result) -> str:
    lines = [f"{len(result.live)} product(s) live on Etsy, {len(result.waiting)} waiting for "
             f"Etsy, {len(result.problems)} with problems."]
    lines += [f"Live: {i['etsy_title']} {i['etsy_listing_url']}" for i in result.live]
    lines += [f"Waiting: {i['etsy_title']}" for i in result.waiting]
    lines += [f"{'Will retry' if i['outcome'] == 'failed' else 'Not published'}: "
              f"{i['etsy_title']} ({i['lineage_id']}): {i['message']}" for i in result.problems]
    if result.stopped:
        lines.append(f"Run stopped early: {result.stopped}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--retry", metavar="LINEAGE_ID")
    args = parser.parse_args(argv)

    load_dotenv()
    client = printify.Client(os.environ["PRINTIFY_API_KEY"], os.environ["PRINTIFY_SHOP_ID"])
    conn = db.connect(db.shop_path())
    try:
        db.run_migrations(conn)
        if args.retry and not publishing.reset_for_retry(conn, args.retry):
            raise SystemExit(f"{args.retry} is not waiting for attention.")
        result = publishing.run(conn, client, send=not args.check_only,
                                wait_seconds=0 if args.check_only else 180)
    finally:
        conn.close()

    detail = summarize(result)
    print(detail)
    if not args.check_only:
        with open("notify_context.json", "w") as f:
            json.dump({"count": len(result.live), "stage": "published", "detail": detail,
                       "items": result.live}, f)
    # Problems with single products are shown in the dashboard and are not a failed run.
    if result.stopped:
        raise SystemExit(f"Publishing stopped early: {result.stopped}")


if __name__ == "__main__":
    main()
