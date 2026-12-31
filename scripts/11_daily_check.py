"""Once a day: did everything run, and what needs the owner?

Saves the answer for the dashboard's Schedule page. When something needs the owner and
Gmail is set up in .env, it also sends one email. See src/daily_check.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import daily_check, db  # noqa: E402


def main() -> None:
    load_dotenv()
    conn = db.connect(db.shop_path())
    try:
        db.run_migrations(conn)
        found = daily_check.findings(conn)
        daily_check.save(conn, found)
    finally:
        conn.close()
    for f in found:
        print(f"[{f['level']}] {f['message']}")

    todo = [f for f in found if f["level"] != daily_check.INFO]
    if todo and os.environ.get("GMAIL_USER") and os.environ.get("GMAIL_APP_PASSWORD"):
        (PROJECT_ROOT / "notify_context.json").write_text(json.dumps(
            {"stage": "daily", "count": len(todo), "detail": "", "items": todo}), encoding="utf-8")
        if subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "05_notify.py")],
                          cwd=PROJECT_ROOT).returncode:
            raise SystemExit("The daily email could not be sent. The result is on the Schedule page.")
    print(f"{len(todo)} things need the owner." if todo else "Everything ran and nothing is waiting.")


if __name__ == "__main__":
    main()
