"""Write the SQL that copies pod.db into an empty Supabase database.

    python scripts/copy_to_supabase.py [pod.db] > copy.sql

pod.db is only read. Run the SQL as the database owner: it carries over decisions
already made in pod.db, which no other login may write. It stops without changing
anything if the shop database already holds designs.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db  # noqa: E402

TABLES = ("research_runs", "themes", "etsy_probes", "etsy_listings", "concepts",
          "design_briefs", "lineage", "listing_stats", "product_checks", "etsy_publish_jobs")


def _literal(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def copy_sql(conn) -> str:
    out = [
        "begin;",
        "do $$ begin if exists (select from public.lineage) then "
        "raise exception 'the shop database already holds designs'; end if; end $$;",
        "alter table public.lineage disable trigger guard_lineage;",
    ]
    for table in TABLES:
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        if rows:
            values = ",\n".join(f"({', '.join(map(_literal, r))})" for r in rows)
            out.append(f"insert into public.{table} ({', '.join(rows[0].keys())}) values\n{values};")
    out += [
        "select setval(pg_get_serial_sequence('public.listing_stats', 'snapshot_id'), "
        "greatest((select max(snapshot_id) from public.listing_stats), 1), "
        "exists (select from public.listing_stats));",
        "alter table public.lineage enable trigger guard_lineage;",
        "commit;",
    ]
    return "\n".join(out) + "\n"


def main() -> None:
    source = Path(sys.argv[1] if len(sys.argv) > 1 else "pod.db")
    if not source.is_file():
        raise SystemExit(f"{source} does not exist")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "pod.db"  # brought up to date without touching the original
        shutil.copy(source, copy)
        conn = db.connect(copy)
        db.run_migrations(conn)
        sys.stdout.write(copy_sql(conn))
        conn.close()


if __name__ == "__main__":
    main()
