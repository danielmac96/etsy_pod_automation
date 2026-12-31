"""What runs on the owner's computer without them, and when.

The computer's own scheduler starts scripts/run_schedule.py every hour. `tick` then
runs whatever is due, so a computer that was asleep catches up with one run per job.

* One run at a time: a lock file that the operating system releases, even after a
  crash. The dashboard's buttons use it too, so nothing is created twice.
* Publishing on the schedule is off until POD_SCHEDULE_PUBLISHING=1. On or off, only
  products approved at check 2 are published (src/publishing.py enforces that).
* No AI runs here. Claude's tasks have their own schedule in the Claude desktop app.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from src import db, quality
from src.config import env_flag

ROOT = Path(__file__).resolve().parent.parent
STEP_TIMEOUT = 30 * 60
KEEP_RUNS = timedelta(days=60)
SLACK = timedelta(minutes=10)        # an hourly start is never exactly an hour apart
TRIES = 3                            # for a daily job, and before an hourly one slows down
PRINTIFY = ("PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID")


class Busy(Exception):
    """Another run holds the lock."""


def _waiting(conn, *stages: str) -> bool:
    return any(db.lineage_pending_for_stage(conn, s) for s in stages)


def _products_waiting(conn) -> bool:
    return (bool(db.drawings_waiting(conn)) or bool(products_for_printify(conn))
            or _waiting(conn, "mockup_sync")
            or any(quality.is_stale(conn, i) for i in db.lineage_unpublished_products(conn)))


def _publish_sent(conn) -> bool:
    return conn.execute("SELECT 1 FROM etsy_publish_jobs WHERE state = 'sent'").fetchone() is not None


@dataclass(frozen=True)
class Job:
    name: str
    title: str
    steps: tuple[tuple[str, ...], ...]              # scripts with their arguments
    every: Optional[timedelta] = None               # either this,
    at: Optional[time] = None                       # or once a day at this local time
    needs: tuple[str, ...] = ()                     # settings that must be in .env
    work: Callable[[sqlite3.Connection], bool] = lambda conn: True
    switch: Optional[str] = None                    # setting that turns it on
    optional: tuple[str, ...] = ()                  # without these it is skipped, not failed
    skip_reason: str = ""

    @property
    def when(self) -> str:
        if self.at:
            return f"Daily at {self.at:%H:%M}"
        hours = int(self.every.total_seconds() // 3600)
        return "Every hour" if hours == 1 else f"Every {hours} hours"

    @property
    def enabled(self) -> bool:
        return self.switch is None or env_flag(self.switch)


# In the order they run. Claude's weekday tasks are at 9:00, 11:00 and 13:00, so their
# results reach Printify the same day. The daily check comes last and sees the rest.
JOBS = (
    # The Etsy keys are optional, so without them this job is skipped and not failed.
    Job("stats", "Etsy links, views and favorites", (("07_track_stats.py",),), at=time(6),
        optional=("ETSY_API_KEY",), skip_reason="Etsy API keys not set",
        work=lambda c: _waiting(c, "etsy_publish", "stats_sync")),
    Job("recheck", "Repeat the policy and quality checks", (("09_quality_checks.py", "--recheck"),),
        at=time(6), work=lambda c: bool(db.lineage_unpublished_products(c))),
    Job("products", "Print files, Printify products and checks",
        (("03_print_files.py",), ("06_printify_upload.py",), ("09_quality_checks.py",)),
        every=timedelta(hours=1), needs=PRINTIFY, work=_products_waiting),
    Job("publish", "Publish approved products to Etsy", (("08_publish_etsy.py",),), at=time(17),
        needs=PRINTIFY, work=lambda c: _waiting(c, "publish"), switch="POD_SCHEDULE_PUBLISHING"),
    Job("confirm", "Confirm products sent to Etsy", (("08_publish_etsy.py", "--check-only"),),
        every=timedelta(hours=1), needs=PRINTIFY, work=_publish_sent),
    Job("orders", "Read orders from Printify", (("10_track_orders.py",),),
        every=timedelta(hours=3), needs=PRINTIFY),
    Job("check", "Daily check", (("11_daily_check.py",),), at=time(18)),
)
BY_NAME = {j.name: j for j in JOBS}


# ── when is a job due ─────────────────────────────────────────────────────────

def _last_time(at: time, now: datetime) -> datetime:
    """The latest moment the clock on this computer showed `at`."""
    local = now.astimezone()
    today = datetime.combine(local.date(), at).astimezone()
    return today if today <= local else datetime.combine(
        local.date() - timedelta(days=1), at).astimezone()


def _runs(conn, job: Job, limit: int = TRIES) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM job_runs WHERE job = ? ORDER BY run_id DESC LIMIT ?",
                        (job.name, limit)).fetchall()


def is_due(conn, job: Job, now: datetime) -> bool:
    """A failed daily job is tried again on the next starts, up to three times. An hourly
    job that failed three times in a row is tried once a day until it works. A skipped
    run counts as one that worked."""
    runs = _runs(conn, job)
    if not runs:
        return True
    started = [datetime.fromisoformat(r["started_at"]) for r in runs]
    failing = len(runs) == TRIES and not any(r["ok"] for r in runs)
    if job.at:
        tried = [r for r, s in zip(runs, started) if s >= _last_time(job.at, now)]
        return not any(r["ok"] for r in tried) and len(tried) < TRIES
    return now - started[0] >= (timedelta(days=1) if failing else job.every) - SLACK


# ── one product that keeps failing ────────────────────────────────────────────
# A product Printify refuses fails on its own, not the products job: it is tried again at
# the next runs and, like an hourly job, once a day after three failures in a row.

def product_next_try(failure: Optional[sqlite3.Row]) -> Optional[datetime]:
    """None means at the next run."""
    if failure is None or failure["attempts"] < TRIES:
        return None
    return datetime.fromisoformat(failure["last_failed_at"]) + timedelta(days=1) - SLACK


def product_is_due(failure: Optional[sqlite3.Row], now: datetime) -> bool:
    next_try = product_next_try(failure)
    return next_try is None or now >= next_try


def products_for_printify(conn, now: datetime | None = None) -> list[sqlite3.Row]:
    """Products ready for 06, without those waiting for their next try."""
    now = now or datetime.now(timezone.utc)
    failures = {f["lineage_id"]: f for f in db.product_failures(conn)}
    return [r for r in db.lineage_pending_for_stage(conn, "draft_create")
            if product_is_due(failures.get(r["lineage_id"]), now)]


# ── running ───────────────────────────────────────────────────────────────────

@contextmanager
def lock(path: Path, wait_seconds: float = 0):
    """Held by one process at a time. SQLite's file lock works on every system and ends
    with the process that holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=wait_seconds, isolation_level=None)
    try:
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as e:
            if "locked" not in str(e):
                raise
            raise Busy("The schedule is already running.") from None
        yield
    finally:
        conn.close()


def run_script(step: tuple[str, ...]) -> tuple[bool, str]:
    """Run one pipeline script. Returns (worked, what it printed)."""
    try:
        p = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / step[0]), *step[1:]], cwd=ROOT,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=STEP_TIMEOUT,
            env={**os.environ, "PYTHONUTF8": "1"},
            # No console window on Windows.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        return False, f"{out}\n{step[0]} was stopped after {STEP_TIMEOUT // 60} minutes."
    return p.returncode == 0, p.stdout


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:500] if lines else ""


def run_job(conn, job: Job, run=run_script) -> tuple[bool, str]:
    """Run a job and record it. Every step runs, even after one failed, so one bad design
    does not hold up the others. Returns (worked, output)."""
    run_id = conn.execute("INSERT INTO job_runs(job, started_at) VALUES (?, ?)",
                          (job.name, db._now())).lastrowid
    conn.commit()
    missing = [n for n in job.needs if not os.environ.get(n, "").strip()]
    skip = [n for n in job.optional if not os.environ.get(n, "").strip()]
    skipped = not missing and bool(skip)
    if missing:
        ok, message = False, f"Missing in .env: {', '.join(missing)}"
        output = message
    elif skipped:
        ok, message = True, f"Skipped: {job.skip_reason} ({', '.join(skip)} in .env)."
        output = message
    else:
        results = [run(step) for step in job.steps]
        ok = all(worked for worked, _ in results)
        output = "\n".join(text.strip() for _, text in results)
        message = " ".join(_last_line(text) for worked, text in results if worked == ok)
    conn.execute("UPDATE job_runs SET finished_at = ?, ok = ?, skipped = ?, message = ?, "
                 "output = ? WHERE run_id = ?",
                 (db._now(), int(ok), int(skipped), message, output[-8000:], run_id))
    conn.commit()
    return ok, output


def tick(conn, *, now: datetime | None = None, run=run_script) -> dict[str, bool]:
    """Run everything that is due. Call it while holding the lock."""
    now = now or datetime.now(timezone.utc)
    conn.execute("INSERT OR REPLACE INTO schedule_heartbeat VALUES (1, ?)", (db._now(),))
    conn.execute("DELETE FROM job_runs WHERE started_at < ?",
                 ((now - KEEP_RUNS).isoformat(timespec="seconds"),))
    conn.commit()
    ran = {}
    for job in JOBS:
        if not job.enabled or not is_due(conn, job, now):
            continue
        if job.work(conn):
            ran[job.name] = run_job(conn, job, run)[0]
        elif job.at:
            # Recorded, so work that arrives later today waits for its time tomorrow.
            conn.execute("INSERT INTO job_runs(job, started_at, finished_at, ok, message) "
                         "VALUES (?, ?, ?, 1, 'Nothing was waiting.')",
                         (job.name, db._now(), db._now()))
            conn.commit()
    return ran


# ── reading, for the dashboard and the daily check ────────────────────────────

def last_run(conn, job: Job) -> Optional[sqlite3.Row]:
    return next(iter(_runs(conn, job, 1)), None)


def last_seen(conn) -> Optional[datetime]:
    row = conn.execute("SELECT seen_at FROM schedule_heartbeat").fetchone()
    return datetime.fromisoformat(row["seen_at"]) if row else None
