"""Sunday stats sync — and Thursday-paste killer.

Two passes against pod.db:

  1. Auto-detect Etsy URLs for any row in draft_status='drafted' with no
     etsy_listing_url yet. Matches by etsy_title against the user's active
     Etsy shop listings. When matched, marks draft_status='published'.

  2. Stats sync. For every row with an etsy_listing_url, fetch the live
     views + favorites and append a listing_stats snapshot. Deltas are
     computed automatically by db.record_stats().

Requires OAuth access token with scope listings_r — set ETSY_API_KEY (the
keystring), ETSY_SHARED_SECRET, ETSY_REFRESH_TOKEN (or a short-lived
ETSY_ACCESS_TOKEN), and ETSY_SHOP_ID (your numeric shop id, not the URL slug).

Exits non-zero when Etsy could not be read, after saving what did work.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(PROJECT_ROOT))
from src import db
from src.etsy_auth import api_key_header, get_access_token

load_dotenv()

ETSY_KEY = os.environ.get("ETSY_API_KEY", "")
ETSY_TOKEN = get_access_token()
ETSY_SHOP_ID = os.environ.get("ETSY_SHOP_ID", "")
DB_PATH = os.environ.get("POD_DB_PATH", "pod.db")

LISTING_ID_RE = re.compile(r"/listing/(\d+)")
ETSY_BASE = "https://openapi.etsy.com/v3/application"


def _headers() -> dict:
    h = {"x-api-key": api_key_header()}
    if ETSY_TOKEN:
        h["Authorization"] = f"Bearer {ETSY_TOKEN}"
    return h


def describe_error(e: requests.RequestException) -> str:
    if e.response is not None:
        return f"{e.response.status_code} {e.response.text[:300]}"
    return f"{type(e).__name__}: {e}"


def _normalize(title: str) -> str:
    """Loose match — Etsy may add suffixes/whitespace differences."""
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def fetch_active_shop_listings(shop_id: str) -> list[dict]:
    """Page through every active listing for the shop. Returns Etsy v3 dicts."""
    out: list[dict] = []
    offset = 0
    limit = 100
    while True:
        r = requests.get(
            f"{ETSY_BASE}/shops/{shop_id}/listings/active",
            headers=_headers(),
            params={"limit": limit, "offset": offset},
            timeout=60,
        )
        r.raise_for_status()
        body = r.json() or {}
        results = body.get("results") or []
        if not results:
            break
        out.extend(results)
        if len(results) < limit:
            break
        offset += limit
        if offset >= 5000:
            break
    return out


def fetch_listing_stats(listing_id: str) -> dict:
    r = requests.get(
        f"{ETSY_BASE}/listings/{listing_id}",
        headers=_headers(),
        params={"includes": "Shop"},
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


def extract_listing_id(url: str) -> str | None:
    if not url:
        return None
    m = LISTING_ID_RE.search(url)
    return m.group(1) if m else None


def _build_listing_url(listing: dict) -> str:
    url = listing.get("url")
    if url:
        return url
    lid = listing.get("listing_id")
    return f"https://www.etsy.com/listing/{lid}" if lid else ""


def auto_detect_etsy_urls(conn, shop_id: str) -> int:
    """Match Drafted rows missing an Etsy URL to live shop listings by title.

    Raises requests.RequestException when the shop cannot be read.
    """
    pending = db.lineage_pending_for_stage(conn, "etsy_publish")
    if not pending:
        return 0
    print(f"\n--- Auto-detect: {len(pending)} draft(s) awaiting an Etsy URL ---")
    active = fetch_active_shop_listings(shop_id)
    print(f"  Etsy reports {len(active)} active listings in shop {shop_id}")

    by_title: dict[str, dict] = {}
    for L in active:
        key = _normalize(L.get("title", ""))
        if key and key not in by_title:
            by_title[key] = L

    matched = 0
    for row in pending:
        target = _normalize(row["etsy_title"] or "")
        if not target:
            continue
        L = by_title.get(target)
        if not L:
            continue
        url = _build_listing_url(L)
        if not url:
            continue
        db.lineage_upsert(conn, row["lineage_id"], etsy_listing_url=url)
        db.lineage_set_draft_status(conn, row["lineage_id"], "published")
        matched += 1
        print(f"  Matched {row['lineage_id'][:8]} → {url}")
    print(f"  {matched}/{len(pending)} draft(s) auto-published")
    return matched


def sync_stats(conn) -> tuple[int, int]:
    """Snapshot views/favorites for every published row. Returns (synced, failed)."""
    rows = db.lineage_pending_for_stage(conn, "stats_sync")
    if not rows:
        print("\nNo published listings to sync.")
        return 0, 0
    print(f"\n--- Stats sync: {len(rows)} listing(s) ---")
    synced = failed = 0
    for row in rows:
        lid = row["lineage_id"]
        listing_url = row["etsy_listing_url"]
        listing_id = extract_listing_id(listing_url or "")
        if not listing_id:
            print(f"Skip {lid[:8]}: could not parse listing id from {listing_url!r}")
            failed += 1
            continue
        try:
            stats = fetch_listing_stats(listing_id)
        except requests.RequestException as e:
            print(f"Etsy API error for {listing_id}: {describe_error(e)}")
            failed += 1
            continue
        new_views = int(stats.get("views") or 0)
        new_favs = int(stats.get("num_favorers") or 0)
        snapshot_id = db.record_stats(conn, lid, new_views, new_favs)
        deltas = dict(conn.execute(
            "SELECT views_delta, favorites_delta FROM listing_stats WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone())
        vd = deltas.get("views_delta") if deltas.get("views_delta") is not None else "n/a"
        fd = deltas.get("favorites_delta") if deltas.get("favorites_delta") is not None else "n/a"
        print(f"Listing {listing_id}: views={new_views} (delta {vd}), favs={new_favs} (delta {fd})")
        synced += 1
    return synced, failed


def main() -> None:
    if not ETSY_KEY:
        raise SystemExit("Set ETSY_API_KEY")
    if not ETSY_TOKEN:
        print("Warning: no Etsy OAuth token — set ETSY_REFRESH_TOKEN (auto-refresh, "
              "recommended) or ETSY_ACCESS_TOKEN; requests may fail.")

    conn = db.connect(DB_PATH)
    db.run_migrations(conn)

    problems: list[str] = []
    if ETSY_SHOP_ID:
        try:
            auto_detect_etsy_urls(conn, ETSY_SHOP_ID)
        except requests.RequestException as e:
            print(f"Etsy shop listings query failed: {describe_error(e)}")
            problems.append("could not read the shop's listings")
    else:
        print("ETSY_SHOP_ID not set — skipping Etsy URL auto-detect. Set it to "
              "have new listings discovered automatically by title.")

    _synced, failed = sync_stats(conn)
    if failed:
        problems.append(f"{failed} listing(s) could not be synced")

    conn.close()
    if problems:
        raise SystemExit("Stats sync incomplete: " + "; ".join(problems))


if __name__ == "__main__":
    main()
