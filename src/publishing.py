"""Publish approved products to Etsy through Printify, at most once each.

Rules this module enforces:

* Only a product a person approved at the final check is published. Approval is
  re-read in the same transaction that claims the product.
* Etsy gets exactly the approved title, description, tags and price.
* The claim is written before the publish request. If the reply is lost, the
  product stays 'sent' and is never sent again automatically.
* Printify is asked first whether the product is already publishing or already
  linked to Etsy, so a lost pod.db write does not cause a second listing.
"""
from __future__ import annotations

import html
import importlib.util
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests

from src import db, printify

MAX_ATTEMPTS = 5
CONFIRM_WITHIN = timedelta(hours=2)
REVIEWED_FIELDS = ("etsy_title", "etsy_description", "etsy_tags_json", "price_cents",
                   "image_url", "mockup_urls_json", "printify_draft_url")


class StopRun(Exception):
    """A problem that affects every product, such as a rejected API key."""


@dataclass
class Result:
    live: list[dict] = field(default_factory=list)
    waiting: list[dict] = field(default_factory=list)
    problems: list[dict] = field(default_factory=list)
    stopped: str | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


# ── job rows ──────────────────────────────────────────────────────────────────

def job_for(conn, lineage_id: str):
    return conn.execute(
        "SELECT * FROM etsy_publish_jobs WHERE lineage_id = ?", (lineage_id,)
    ).fetchone()


def is_sent(conn, lineage_id: str) -> bool:
    job = job_for(conn, lineage_id)
    return job is not None and job["state"] == "sent"


def open_jobs(conn) -> list:
    """Products that were tried but are not live yet, for the dashboard."""
    return conn.execute(
        "SELECT j.*, l.etsy_title, l.printify_draft_url FROM etsy_publish_jobs j "
        "JOIN lineage l ON l.lineage_id = j.lineage_id "
        "WHERE j.state != 'live' AND l.etsy_listing_url IS NULL ORDER BY j.updated_at"
    ).fetchall()


def _set_state(conn, lineage_id: str, state: str, error: str | None = None) -> None:
    conn.execute(
        "UPDATE etsy_publish_jobs SET state = ?, last_error = ?, updated_at = ? "
        "WHERE lineage_id = ?", (state, error, _iso(_now()), lineage_id))
    conn.commit()


def _record_failure(conn, row, product_id: str, error: str, *, permanent: bool) -> str:
    """Record a failure that happened before Printify could have published."""
    conn.execute(
        "INSERT INTO etsy_publish_jobs(lineage_id, product_id, state, attempts, "
        "last_error, updated_at) VALUES (?, ?, 'failed', 1, ?, ?) "
        "ON CONFLICT(lineage_id) DO UPDATE SET state = 'failed', sent_at = NULL, "
        "attempts = attempts + 1, last_error = excluded.last_error, "
        "updated_at = excluded.updated_at",
        (row["lineage_id"], product_id, error, _iso(_now())))
    conn.commit()
    if permanent or job_for(conn, row["lineage_id"])["attempts"] >= MAX_ATTEMPTS:
        _set_state(conn, row["lineage_id"], "needs_attention", error)
        return "needs_attention"
    return "failed"


def reset_for_retry(conn, lineage_id: str) -> bool:
    """A person has checked the product; allow it to be sent again."""
    cur = conn.execute(
        "UPDATE etsy_publish_jobs SET state = 'failed', attempts = 0, sent_at = NULL, "
        "updated_at = ? WHERE lineage_id = ? AND state = 'needs_attention'",
        (_iso(_now()), lineage_id))
    conn.commit()
    return cur.rowcount == 1


def _claim(conn, row, product_id: str) -> bool:
    """Atomically re-check approval and mark the product as sent."""
    lid = row["lineage_id"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        db.lineage_assert_approved(conn, lid, "publish")
        fresh = conn.execute("SELECT * FROM lineage WHERE lineage_id = ?", (lid,)).fetchone()
        if any(fresh[k] != row[k] for k in REVIEWED_FIELDS):
            raise db.ApprovalRequired("the product changed while it was being prepared")
        now = _iso(_now())
        cur = conn.execute(
            "INSERT INTO etsy_publish_jobs(lineage_id, product_id, state, sent_at, updated_at) "
            "VALUES (?, ?, 'sent', ?, ?) "
            "ON CONFLICT(lineage_id) DO UPDATE SET state = 'sent', sent_at = excluded.sent_at, "
            "last_error = NULL, updated_at = excluded.updated_at WHERE state = 'failed'",
            (lid, product_id, now, now))
        claimed = cur.rowcount == 1
        conn.commit()
        return claimed
    except BaseException:
        conn.rollback()
        raise


def record_live(conn, lineage_id: str, url: str) -> None:
    """Store the Etsy listing. The listing exists, so this is recorded even if
    approval was withdrawn after the request went out."""
    db.lineage_upsert(conn, lineage_id, etsy_listing_url=url)
    row = conn.execute("SELECT publish_status FROM lineage WHERE lineage_id = ?",
                       (lineage_id,)).fetchone()
    if row["publish_status"] == "approved":
        db.lineage_set_publish_status(conn, lineage_id, "published")
    db.lineage_set_draft_status(conn, lineage_id, "published")
    if job_for(conn, lineage_id):
        _set_state(conn, lineage_id, "live")


# ── comparing Printify with what was approved ─────────────────────────────────

def _plain(text: str | None) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _differences(product: dict, row) -> list[str]:
    out = []
    if (product.get("title") or "").strip() != row["etsy_title"].strip():
        out.append("title")
    if _plain(product.get("description")) != _plain(row["etsy_description"]):
        out.append("description")
    # Printify adds its own category tags, so extra tags are expected.
    have = {str(t).lower() for t in product.get("tags") or []}
    if not {t.lower() for t in json.loads(row["etsy_tags_json"] or "[]")} <= have:
        out.append("tags")
    enabled = [v for v in product.get("variants") or [] if v.get("is_enabled")]
    if not enabled or any(v.get("price") != row["price_cents"] for v in enabled):
        out.append("price")
    return out


def _approved_payload(product: dict, row) -> dict:
    return {
        "title": row["etsy_title"].strip(),
        "description": row["etsy_description"],
        "tags": json.loads(row["etsy_tags_json"] or "[]"),
        "variants": [
            {"id": v["id"], "is_enabled": bool(v.get("is_enabled")),
             "price": row["price_cents"] if v.get("is_enabled") else v.get("price")}
            for v in product.get("variants") or []
        ],
    }


def _quality_blockers(conn, lineage_id: str) -> list[str]:
    # The quality checks ship separately. Once the package exists, an error in
    # it must stop the publish, so only its absence is tolerated.
    if importlib.util.find_spec("src.quality") is None:
        return []
    from src.quality import publish_blockers
    return list(publish_blockers(conn, lineage_id))


# ── publishing ────────────────────────────────────────────────────────────────

def _describe(e: requests.RequestException) -> str:
    if e.response is not None:
        return f"Printify returned {e.response.status_code}: {e.response.text[:200]}"
    return f"could not reach Printify ({type(e).__name__})"


def _status(e: requests.RequestException) -> int | None:
    return e.response.status_code if e.response is not None else None


def _raise_if_run_wide(e: requests.RequestException) -> None:
    if _status(e) in (401, 403):
        raise StopRun("Printify rejected the API key. " + _describe(e)) from e
    if _status(e) == 429:
        raise StopRun("Printify's rate limit was reached; the rest wait for the next run.") from e


def _publish_one(conn, client: "printify.Client", row) -> tuple[str, str | None]:
    """Returns (outcome, message); outcome is live, sent, failed,
    needs_attention or blocked."""
    lid = row["lineage_id"]
    product_id = printify.extract_product_id(row["printify_draft_url"])
    if not product_id:
        return "blocked", "the Printify draft link has no product id"
    if not row["etsy_title"] or not row["etsy_description"] or not row["price_cents"]:
        return "blocked", "the approved title, description or price is missing"
    other = conn.execute(
        "SELECT lineage_id FROM etsy_publish_jobs WHERE product_id = ? AND lineage_id != ?",
        (product_id, lid)).fetchone()
    if other:
        return "blocked", "another design already uses this Printify product"

    try:
        product = client.get_product(product_id)
        linked = bool(printify.external_of(product))
        if not linked and not product.get("is_locked") and _differences(product, row):
            product = client.update_product(product_id, _approved_payload(product, row))
            wrong = _differences(product, row)
            if wrong:
                msg = f"Printify did not save the approved {', '.join(wrong)}"
                return _record_failure(conn, row, product_id, msg, permanent=False), msg
    except requests.RequestException as e:
        _raise_if_run_wide(e)
        msg = _describe(e)
        permanent = _status(e) is not None and _status(e) < 500
        return _record_failure(conn, row, product_id, msg, permanent=permanent), msg

    blockers = _quality_blockers(conn, lid)
    if blockers:
        return "blocked", "; ".join(blockers)
    try:
        if not _claim(conn, row, product_id):
            return "sent", None
    except db.ApprovalRequired as e:  # withdrawn or edited since the query
        return "blocked", str(e)

    if linked or product.get("is_locked"):
        # Already published, or publishing now. Follow it; do not send again.
        return _confirm(conn, job_for(conn, lid), product)

    try:
        client.publish(product_id)
    except requests.RequestException as e:
        code = _status(e)
        if printify.never_sent(e) or (code is not None and 400 <= code < 500):
            # Definitely refused, so releasing the claim is safe.
            msg = _describe(e)
            if code in (401, 403, 429):
                _set_state(conn, lid, "failed", msg)
                _raise_if_run_wide(e)
            return _record_failure(conn, row, product_id, msg, permanent=code is not None), msg
        # Timeout or 5xx: Printify may have accepted it. Keep the claim.
        _set_state(conn, lid, "sent", "No clear answer from Printify: " + _describe(e))
    return "sent", None


def _confirm(conn, job, product: dict) -> tuple[str, str | None]:
    lid = job["lineage_id"]
    external = printify.external_of(product)
    url = printify.etsy_url(external)
    if url:
        record_live(conn, lid, url)
        return "live", None
    if job["state"] == "sent" and _now() - datetime.fromisoformat(job["sent_at"]) > CONFIRM_WITHIN:
        if external:
            why = "Printify linked a listing but gave no Etsy address"
        elif product.get("is_locked"):
            why = "Printify still shows this product as publishing"
        else:
            why = "Printify stopped publishing without creating an Etsy listing"
        msg = f"{why}. Check Printify and the Etsy shop before retrying."
        _set_state(conn, lid, "needs_attention", msg)
        return "needs_attention", msg
    return job["state"], job["last_error"]


def confirm_sent(conn, client: "printify.Client") -> dict[str, tuple[str, str | None]]:
    """Ask Printify about every product that was sent but is not live yet.
    Also re-checks sent products that need attention, in case they went live."""
    jobs = conn.execute(
        "SELECT * FROM etsy_publish_jobs WHERE sent_at IS NOT NULL "
        "AND state IN ('sent','needs_attention') ORDER BY sent_at").fetchall()
    out = {}
    for job in jobs:
        row = conn.execute("SELECT etsy_listing_url FROM lineage WHERE lineage_id = ?",
                           (job["lineage_id"],)).fetchone()
        if row["etsy_listing_url"]:  # found by title in 07, or pasted by hand
            record_live(conn, job["lineage_id"], row["etsy_listing_url"])
            out[job["lineage_id"]] = ("live", None)
            continue
        try:
            product = client.get_product(job["product_id"])
        except requests.RequestException as e:
            _raise_if_run_wide(e)
            out[job["lineage_id"]] = (job["state"], _describe(e))
            continue
        out[job["lineage_id"]] = _confirm(conn, job, product)
    return out


def run(conn, client: "printify.Client", *, send: bool = True,
        wait_seconds: float = 180, poll_seconds: float = 15) -> Result:
    result = Result()
    outcomes: dict[str, tuple[str, str | None]] = {}
    try:
        outcomes.update(confirm_sent(conn, client))
        rows = db.lineage_pending_for_stage(conn, "publish") if send else []
        ready = []
        for r in rows:
            job = job_for(conn, r["lineage_id"])
            if job is None or job["state"] == "failed":
                ready.append(r)
            elif job["state"] == "needs_attention":
                outcomes.setdefault(r["lineage_id"], ("needs_attention", job["last_error"]))
        if ready:
            channel = client.sales_channel()
            if "etsy" not in (channel or "").lower():
                raise StopRun(f"The Printify shop is not connected to Etsy (it reports {channel!r}).")
        for r in ready:
            outcomes[r["lineage_id"]] = _publish_one(conn, client, r)

        waited = 0.0
        while waited < wait_seconds and any(o == "sent" for o, _ in outcomes.values()):
            client.sleep(poll_seconds)
            waited += poll_seconds
            outcomes.update(confirm_sent(conn, client))
    except StopRun as e:
        result.stopped = str(e)
    except requests.RequestException as e:
        result.stopped = _describe(e)

    for lid, (outcome, message) in outcomes.items():
        row = conn.execute("SELECT etsy_title, etsy_listing_url, printify_draft_url FROM lineage "
                           "WHERE lineage_id = ?", (lid,)).fetchone()
        item = {"lineage_id": lid, "outcome": outcome, "message": message, **dict(row)}
        bucket = {"live": result.live, "sent": result.waiting}.get(outcome, result.problems)
        bucket.append(item)
    return result
