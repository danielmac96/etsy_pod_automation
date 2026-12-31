"""Run whatever is due now. The computer's scheduler starts this every hour.

    python scripts/run_schedule.py               run what is due
    python scripts/run_schedule.py --now JOB     run one job now, as the dashboard does

What runs and when: src/schedule.py. Turning it on: scripts/setup_schedule.py.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import db, schedule  # noqa: E402

WAIT_FOR_LOCK = 60    # seconds, when a person asked


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--now", choices=sorted(schedule.BY_NAME), metavar="JOB",
                        help=", ".join(schedule.BY_NAME))
    args = parser.parse_args(argv)
    load_dotenv(ROOT / ".env")
    path = db.shop_path()
    try:
        with schedule.lock(path.parent / "schedule.lock", WAIT_FOR_LOCK if args.now else 0):
            conn = db.connect(path)
            try:
                db.run_migrations(conn)
                if args.now:
                    ok, output = schedule.run_job(conn, schedule.BY_NAME[args.now])
                    print(output)
                    if not ok:
                        raise SystemExit(1)
                else:
                    for name, ok in schedule.tick(conn).items():
                        skipped = schedule.last_run(conn, schedule.BY_NAME[name])["skipped"]
                        print(f"{name}: {'skipped' if skipped else 'done' if ok else 'failed'}")
            finally:
                conn.close()
    except schedule.Busy as e:
        if args.now:
            raise SystemExit(f"{e} Try again in a few minutes.") from None


if __name__ == "__main__":
    main()
