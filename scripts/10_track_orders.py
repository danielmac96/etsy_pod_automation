"""Read the shop's orders from Printify, for the Orders page and the daily check.

It only reads. Buyer details are not stored. See src/orders.py.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import db, orders, printify  # noqa: E402


def main() -> None:
    load_dotenv()
    client = printify.Client(os.environ["PRINTIFY_API_KEY"], os.environ["PRINTIFY_SHOP_ID"])
    conn = db.connect(db.shop_path())
    try:
        db.run_migrations(conn)
        seen, new = orders.sync(conn, client)
        attention = orders.need_attention(conn)
    finally:
        conn.close()
    for o in attention:
        print(f"Order {o['label']} {o['why']}.")
    print(f"{seen} orders read, {new} new, {len(attention)} need attention.")


if __name__ == "__main__":
    main()
