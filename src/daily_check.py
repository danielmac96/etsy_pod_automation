"""Did everything run, and what needs the owner? Reads the shop database only.

Findings have a level: `problem` (something is stuck or failed), `decision` (waiting
at one of the two checks) or `info`. They look at the state of the shop as well as at
the runs, so a step that quietly did nothing is noticed too.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from src import db, orders, publishing, quality, schedule

PROBLEM, DECISION, INFO = "problem", "decision", "info"
CLAUDE_LATE = timedelta(days=4)      # longer than a weekend; those tasks run on weekdays
WEEKLY_LATE = timedelta(days=8)
PRINTIFY_LATE = timedelta(days=1)


def _age(iso: str) -> timedelta:
    when = datetime.fromisoformat(iso)
    return datetime.now(timezone.utc) - (when if when.tzinfo else when.replace(tzinfo=timezone.utc))


def _count(n: int, thing: str, verb: str = "") -> str:
    """'1 idea waits', '3 ideas wait'."""
    return f"{n} {thing}{'' if n == 1 else 's'}{' ' + verb if verb else ''}{'s' if verb and n == 1 else ''}"


def _late(conn, stage: str, limit: timedelta) -> int:
    return sum(_age(r["last_updated_at"]) > limit
               for r in db.lineage_pending_for_stage(conn, stage))


def _runs(conn) -> list[tuple[str, str]]:
    out = []
    for job in schedule.JOBS:
        last = schedule.last_run(conn, job)
        if job.name == "check" or not last:
            continue
        if last["skipped"]:
            out.append((INFO, f"{job.title}: {last['message']}"))
        if last["ok"]:
            continue
        why = last["message"] if last["finished_at"] else "it was cut off before it finished"
        out.append((PROBLEM, f"{job.title}: the last run failed. {why}"))
    return out


def _claude(conn) -> list[tuple[str, str]]:
    """Signs that a task in the Claude desktop app did not run."""
    out = []
    for stage, task, thing in (("image_gen", "shop-designs", "approved idea"),
                               ("copy_gen", "shop-copy", "design")):
        if n := _late(conn, stage, CLAUDE_LATE):
            out.append((PROBLEM, f"{_count(n, thing, 'wait')} more than {CLAUDE_LATE.days} days "
                                 f"for Claude's {task} task. Check that it is on in the Claude app."))
    ideas = conn.execute("SELECT MAX(started_at) FROM research_runs "
                         "WHERE brand_voice = 'claude'").fetchone()[0]
    report = db.latest_shop_report(conn)
    for last, task in ((ideas, "shop-ideas"), (report["created_at"] if report else None, "shop-report")):
        if last and _age(last) > WEEKLY_LATE:
            out.append((PROBLEM, f"Claude's {task} task last delivered {_age(last).days} days ago. "
                                 "Check that it is on in the Claude app."))
    return out


def _products(conn) -> list[tuple[str, str]]:
    out = []
    failures = db.product_failures(conn)
    for f in failures:
        title = f["etsy_title"] or "(no title)"
        if schedule.product_next_try(f) is None:
            out.append((INFO, f"\"{title}\" could not be created in Printify and will be tried "
                              f"again. {f['last_error']}"))
        else:
            out.append((PROBLEM, f"\"{title}\" could not be created in Printify {f['attempts']} "
                                 f"times in a row, so it is tried once a day. {f['last_error']} "
                                 "The Listings page has more."))
    # Products that failed on their own are named above.
    alone = {f["lineage_id"] for f in failures}
    if n := sum(_age(r["last_updated_at"]) > PRINTIFY_LATE
                for r in db.lineage_pending_for_stage(conn, "draft_create")
                if r["lineage_id"] not in alone):
        out.append((PROBLEM, f"{_count(n, 'product')} could not be created in Printify for more "
                             "than a day. The log on the Schedule page says why."))
    for job in publishing.open_jobs(conn):
        if job["state"] == "needs_attention":
            out.append((PROBLEM, f"Publishing stopped for \"{job['etsy_title']}\". {job['last_error']}"))
        elif job["state"] == "failed":
            out.append((INFO, f"\"{job['etsy_title']}\" is not published yet and will be tried "
                              f"again. {job['last_error']}"))
    ready = 0
    for row in db.lineage_pending_for_stage(conn, "publish"):
        if publishing.job_for(conn, row["lineage_id"]):
            continue
        if reasons := quality.publish_blockers(conn, row["lineage_id"]):
            out.append((PROBLEM, f"\"{row['etsy_title']}\" is approved but can't be published. "
                                 f"{' '.join(reasons)}"))
        else:
            ready += 1
    if ready and not schedule.BY_NAME["publish"].enabled:
        out.append((DECISION, f"{_count(ready, 'approved product', 'wait')} to be published. Publishing "
                              "on the schedule is off, so use the button on the Check 2 page."))
    return out


def _decisions(conn) -> list[tuple[str, str]]:
    out = []
    if n := len(db.lineage_pending_for_stage(conn, "prompt_review")):
        out.append((DECISION, f"{_count(n, 'idea', 'wait')} for you at Check 1."))
    ready = blocked = 0
    for row in db.lineage_pending_for_stage(conn, "publish_review"):
        stuck = db.product_review_problems(row) or quality.publish_blockers(conn, row["lineage_id"])
        blocked, ready = blocked + bool(stuck), ready + (not stuck)
    if ready:
        out.append((DECISION, f"{_count(ready, 'finished product', 'wait')} for you at Check 2."))
    if blocked:
        out.append((DECISION, f"{_count(blocked, 'product')} at Check 2 can't be approved yet. "
                              "Fix or reject each one there."))
    return out


def findings(conn) -> list[dict]:
    found = [*_runs(conn), *_claude(conn), *_products(conn),
             *((PROBLEM, f"Order {o['label']} {o['why']}. Open Orders in Printify.")
               for o in orders.need_attention(conn)),
             *_decisions(conn)]
    order = (PROBLEM, DECISION, INFO)
    return [{"level": level, "message": message}
            for level, message in sorted(found, key=lambda f: order.index(f[0]))]


def save(conn, found: list[dict]) -> None:
    conn.execute("INSERT INTO daily_checks(checked_at, findings_json) VALUES (?, ?)",
                 (db._now(), json.dumps(found)))
    conn.execute("DELETE FROM daily_checks WHERE check_id <= "
                 "(SELECT MAX(check_id) FROM daily_checks) - 60")
    conn.commit()


def latest(conn):
    return conn.execute("SELECT * FROM daily_checks ORDER BY check_id DESC LIMIT 1").fetchone()
