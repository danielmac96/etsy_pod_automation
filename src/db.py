"""SQLite persistence for the self-iterating Etsy POD pipeline.

The shop's database is a file on the owner's computer, data/shop.db, which is never
sent to GitHub. It is the system of record: it holds the analytical brain (themes,
probes, listings, concepts, briefs, stats) and the human-approval state
(lineage.prompt_status for ideas, lineage.publish_status for
finished products). The Streamlit
local app at scripts/approve_app.py is the human UI.

Migration files live under migrations/ and are applied in lexical order.
schema_migrations is bootstrapped here in code to avoid a chicken-and-egg
with the first migration file.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "migrations"
BACKUPS_KEPT = 30


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── connection ────────────────────────────────────────────────────────────────

def _copy_database(source: Path, target: Path) -> None:
    """Copy a database that may be in use. The target appears only when complete."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(f"{target.name}.{uuid.uuid4().hex[:8]}.part")
    src = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
    dst = sqlite3.connect(part)
    try:
        src.backup(dst)
        # Leave WAL mode, so the copy is one complete file.
        dst.execute("PRAGMA journal_mode = DELETE")
    finally:
        src.close()
        dst.close()
    try:
        # Unlike a rename, a hard link never replaces a file made in the meantime.
        os.link(part, target)
    except FileExistsError:
        pass
    finally:
        part.unlink()


def shop_path(root: Path = ROOT) -> Path:
    """The shop's database: POD_DB_PATH, or data/shop.db.

    The first use of data/shop.db starts it from pod.db, the last copy kept in git.
    The first use each day saves a copy in data/backups.
    """
    if os.environ.get("POD_DB_PATH"):
        return Path(os.environ["POD_DB_PATH"])
    shop = root / "data" / "shop.db"
    backups = shop.parent / "backups"
    if not shop.exists():
        if any(backups.glob("shop-*.db")):
            # Starting again from pod.db would silently lose everything since.
            raise RuntimeError(f"{shop} is missing. Copy the newest file from {backups} "
                               "to that name to restore it.")
        _copy_database(root / "pod.db", shop)
    today = backups / f"shop-{date.today().isoformat()}.db"
    if not today.exists():
        _copy_database(shop, today)
        for old in sorted(backups.glob("shop-*.db"))[:-BACKUPS_KEPT]:
            old.unlink()
    return shop


def connect(path: str | Path = "pod.db", *, check_same_thread: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def run_migrations(conn: sqlite3.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "filename TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    conn.commit()
    applied = {r["filename"] for r in conn.execute("SELECT filename FROM schema_migrations")}
    newly: list[str] = []
    # Only pod.db (SQLite) migration files are digit-prefixed (e.g. "0001_init.sql").
    # Other *.sql files in this dir (like supabase_schema.sql) target other engines
    # and are applied manually — never load them into SQLite.
    for f in sorted(migrations_dir.glob("[0-9]*.sql")):
        if f.name in applied:
            continue
        sql = f.read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_migrations(filename, applied_at) VALUES (?, ?)",
            (f.name, _now()),
        )
        conn.commit()
        newly.append(f.name)
    return newly


# ── dataclasses for typed inputs ──────────────────────────────────────────────

@dataclass
class Theme:
    theme_id: str
    run_id: str
    theme_name: str
    description: str
    category: str
    cultural_tension: str
    seeded_from: Optional[str] = None
    parent_brief_id: Optional[str] = None
    notes: Optional[str] = None


@dataclass
class EtsyProbe:
    probe_id: str
    theme_id: str
    query: str
    intent: str
    sort_on: str
    listings_returned: int
    cache_hit: bool
    raw_response_path: Optional[str] = None
    error: Optional[str] = None


@dataclass
class EtsyListingRow:
    listing_id: int
    probe_id: str
    title: str
    tags: list
    price_usd: Optional[float] = None
    currency_code: Optional[str] = None
    num_favorers: Optional[int] = None
    views: Optional[int] = None
    shop_id: Optional[int] = None
    taxonomy_path: Optional[list] = None
    is_digital: Optional[bool] = None
    is_personalizable: Optional[bool] = None
    creation_tsz: Optional[int] = None
    listing_url: Optional[str] = None
    primary_image_url: Optional[str] = None


@dataclass
class Concept:
    concept_id: str
    theme_id: str
    concept_name: str
    headline_text: str
    visual_concept: str
    style_tags: list
    evidence_listing_ids: list
    color_palette_hint: Optional[str] = None
    target_buyer: Optional[str] = None
    differentiation_note: Optional[str] = None
    selected: bool = False
    rejection_reason: Optional[str] = None
    research_note: Optional[str] = None


@dataclass
class DesignBriefRow:
    brief_id: str
    run_id: str
    concept_id: str
    rank: int
    category: str
    headline_text: str
    visual_concept: str
    style_tags: list
    image_prompt_seed: str
    saturation: str
    volume_signal: str
    composite_score: float
    color_palette_hint: Optional[str] = None
    target_buyer: Optional[str] = None
    price_p25_usd: Optional[float] = None
    price_p75_usd: Optional[float] = None


# ── research_runs ─────────────────────────────────────────────────────────────

def create_run(conn, run_id: str, config: dict, brand_voice: str, notes: Optional[str] = None) -> str:
    cfg_json = json.dumps(config, sort_keys=True, default=str)
    cfg_hash = hashlib.sha256(cfg_json.encode("utf-8")).hexdigest()
    conn.execute(
        "INSERT INTO research_runs(run_id, started_at, finished_at, config_json, "
        "config_hash, brand_voice, notes) VALUES (?, ?, NULL, ?, ?, ?, ?)",
        (run_id, _now(), cfg_json, cfg_hash, brand_voice, notes),
    )
    conn.commit()
    return run_id


def finish_run(conn, run_id: str) -> None:
    conn.execute("UPDATE research_runs SET finished_at = ? WHERE run_id = ?", (_now(), run_id))
    conn.commit()


# ── themes ────────────────────────────────────────────────────────────────────

def insert_theme(conn, t: Theme) -> str:
    conn.execute(
        "INSERT INTO themes(theme_id, run_id, theme_name, description, category, "
        "cultural_tension, seeded_from, parent_brief_id, created_at, notes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (t.theme_id, t.run_id, t.theme_name, t.description, t.category,
         t.cultural_tension, t.seeded_from, t.parent_brief_id, _now(), t.notes),
    )
    conn.commit()
    return t.theme_id


def insert_themes(conn, themes: list[Theme]) -> list[str]:
    return [insert_theme(conn, t) for t in themes]


# ── etsy_probes ───────────────────────────────────────────────────────────────

def insert_probe(conn, p: EtsyProbe) -> str:
    conn.execute(
        "INSERT INTO etsy_probes(probe_id, theme_id, query, intent, sort_on, "
        "listings_returned, cache_hit, fetched_at, raw_response_path, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (p.probe_id, p.theme_id, p.query, p.intent, p.sort_on,
         p.listings_returned, int(p.cache_hit), _now(), p.raw_response_path,
         p.error),
    )
    conn.commit()
    return p.probe_id


# ── etsy_listings ─────────────────────────────────────────────────────────────

def insert_listings(conn, listings: list[EtsyListingRow]) -> int:
    rows = [
        (
            L.listing_id, L.probe_id, L.title, json.dumps(L.tags),
            L.price_usd, L.currency_code, L.num_favorers, L.views, L.shop_id,
            json.dumps(L.taxonomy_path) if L.taxonomy_path is not None else None,
            int(L.is_digital) if L.is_digital is not None else None,
            int(L.is_personalizable) if L.is_personalizable is not None else None,
            L.creation_tsz, L.listing_url, L.primary_image_url,
        )
        for L in listings
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO etsy_listings(listing_id, probe_id, title, tags_json, "
        "price_usd, currency_code, num_favorers, views, shop_id, taxonomy_path_json, "
        "is_digital, is_personalizable, creation_tsz, listing_url, primary_image_url) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)


# ── concepts ──────────────────────────────────────────────────────────────────

def insert_concept(conn, c: Concept) -> str:
    conn.execute(
        "INSERT INTO concepts(concept_id, theme_id, concept_name, headline_text, "
        "visual_concept, style_tags_json, color_palette_hint, target_buyer, "
        "differentiation_note, evidence_listing_ids_json, selected, rejection_reason, "
        "research_note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (c.concept_id, c.theme_id, c.concept_name, c.headline_text, c.visual_concept,
         json.dumps(c.style_tags), c.color_palette_hint, c.target_buyer,
         c.differentiation_note, json.dumps(c.evidence_listing_ids),
         int(c.selected), c.rejection_reason, c.research_note, _now()),
    )
    conn.commit()
    return c.concept_id


def insert_concepts(conn, concepts: list[Concept]) -> list[str]:
    return [insert_concept(conn, c) for c in concepts]


def mark_concepts_selected(conn, concept_ids: list[str]) -> None:
    conn.executemany(
        "UPDATE concepts SET selected = 1 WHERE concept_id = ?",
        [(cid,) for cid in concept_ids],
    )
    conn.commit()


# ── design_briefs ─────────────────────────────────────────────────────────────

def insert_brief(conn, b: DesignBriefRow) -> str:
    conn.execute(
        "INSERT INTO design_briefs(brief_id, run_id, concept_id, rank, category, "
        "headline_text, visual_concept, style_tags_json, color_palette_hint, "
        "target_buyer, image_prompt_seed, saturation, volume_signal, price_p25_usd, "
        "price_p75_usd, composite_score, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (b.brief_id, b.run_id, b.concept_id, b.rank, b.category, b.headline_text,
         b.visual_concept, json.dumps(b.style_tags), b.color_palette_hint, b.target_buyer,
         b.image_prompt_seed, b.saturation, b.volume_signal, b.price_p25_usd,
         b.price_p75_usd, b.composite_score, _now()),
    )
    conn.commit()
    return b.brief_id


def insert_briefs(conn, briefs: list[DesignBriefRow]) -> list[str]:
    return [insert_brief(conn, b) for b in briefs]


# ── lineage ───────────────────────────────────────────────────────────────────

LINEAGE_FIELDS = (
    "brief_id", "prompt_text", "image_url", "printify_draft_url", "etsy_listing_url",
    "category", "etsy_title", "etsy_description", "etsy_tags_json",
    "image_status", "draft_status", "ai_score", "ai_feedback", "generated_image_url",
    "price_cents", "cost_cents", "mockup_urls_json",
)

# The two human checks. They can only be written through lineage_set_prompt_status
# and lineage_set_publish_status, never through lineage_upsert.
_CHECK_FIELDS = {"prompt_status", "publish_status"}

# Everything the person sees at check 2. Changing any of it after approval sends
# the product back to review, so what is published is what was approved.
_PRODUCT_REVIEW_FIELDS = (
    "image_url", "printify_draft_url", "etsy_title", "etsy_description",
    "etsy_tags_json", "price_cents", "mockup_urls_json",
)

_PROMPT_STATUSES  = {"unreviewed", "approved", "rejected"}
_IMAGE_STATUSES   = {"unreviewed", "approved", "rejected"}
_DRAFT_STATUSES   = {"pending", "drafted", "published"}
_PUBLISH_STATUSES = {"unreviewed", "approved", "rejected", "published"}

ETSY_TITLE_MAX = 140
ETSY_TAGS_MAX = 13
ETSY_TAG_LEN_MAX = 20


class ApprovalRequired(RuntimeError):
    """An item was about to pass a human check without an approval."""


def lineage_create(
    conn,
    *,
    brief_id: Optional[str] = None,
    prompt_text: Optional[str] = None,
    category: Optional[str] = None,
    lineage_id: Optional[str] = None,
) -> str:
    """Create a fresh lineage row for a new design and return its lineage_id.

    Use this in 02_generate_prompts when a brief becomes a candidate. All
    status columns get their schema defaults (prompt_status='unreviewed').
    """
    lid = lineage_id or uuid.uuid4().hex
    now = _now()
    conn.execute(
        "INSERT INTO lineage(lineage_id, brief_id, prompt_text, category, "
        "created_at, last_updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (lid, brief_id, prompt_text, category, now, now),
    )
    conn.commit()
    return lid


def _lineage_row(conn, lineage_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM lineage WHERE lineage_id = ?", (lineage_id,)
    ).fetchone()


def lineage_upsert(conn, lineage_id: str, **fields: Any) -> None:
    """Insert or update a lineage row.

    Changing something a person already approved withdraws that approval: a new
    prompt goes back to check 1 (until its image exists), and a changed product
    goes back to check 2.
    """
    if _CHECK_FIELDS & fields.keys():
        raise ValueError("set prompt_status / publish_status with their "
                         "lineage_set_* helpers, not lineage_upsert")
    valid = {k: v for k, v in fields.items() if k in LINEAGE_FIELDS}
    now = _now()
    existing = _lineage_row(conn, lineage_id)
    if existing:
        def changed(field: str) -> bool:
            return field in valid and valid[field] != existing[field]

        if changed("prompt_text") and not existing["image_url"]:
            valid["generated_image_url"] = None  # made from the old prompt
            conn.execute("DELETE FROM designs WHERE lineage_id = ?", (lineage_id,))
            if existing["prompt_status"] == "approved":
                valid["prompt_status"] = "unreviewed"
        if (existing["publish_status"] == "approved"
                and any(changed(f) for f in _PRODUCT_REVIEW_FIELDS)):
            valid["publish_status"] = "unreviewed"
    if not existing:
        cols = ["lineage_id", "created_at", "last_updated_at", *valid.keys()]
        placeholders = ", ".join("?" * len(cols))
        vals = [lineage_id, now, now, *valid.values()]
        conn.execute(
            f"INSERT INTO lineage({', '.join(cols)}) VALUES ({placeholders})", vals
        )
    elif valid:
        sets = ", ".join(f"{k} = ?" for k in valid) + ", last_updated_at = ?"
        vals = [*valid.values(), now, lineage_id]
        conn.execute(f"UPDATE lineage SET {sets} WHERE lineage_id = ?", vals)
    else:
        conn.execute(
            "UPDATE lineage SET last_updated_at = ? WHERE lineage_id = ?",
            (now, lineage_id),
        )
    conn.commit()


def lineage_set_prompt_status(conn, lineage_id: str, status: str) -> None:
    if status not in _PROMPT_STATUSES:
        raise ValueError(f"prompt_status must be one of {_PROMPT_STATUSES}, got {status!r}")
    conn.execute(
        "UPDATE lineage SET prompt_status = ?, last_updated_at = ? WHERE lineage_id = ?",
        (status, _now(), lineage_id),
    )
    conn.commit()


def lineage_set_image_status(conn, lineage_id: str, status: str) -> None:
    if status not in _IMAGE_STATUSES:
        raise ValueError(f"image_status must be one of {_IMAGE_STATUSES}, got {status!r}")
    conn.execute(
        "UPDATE lineage SET image_status = ?, last_updated_at = ? WHERE lineage_id = ?",
        (status, _now(), lineage_id),
    )
    conn.commit()


def lineage_set_draft_status(conn, lineage_id: str, status: str) -> None:
    if status not in _DRAFT_STATUSES:
        raise ValueError(f"draft_status must be one of {_DRAFT_STATUSES}, got {status!r}")
    conn.execute(
        "UPDATE lineage SET draft_status = ?, last_updated_at = ? WHERE lineage_id = ?",
        (status, _now(), lineage_id),
    )
    conn.commit()


def product_review_problems(row) -> list[str]:
    """Reasons a finished product can't be approved at check 2 (empty = none)."""
    problems = []
    if row["prompt_status"] != "approved":
        problems.append("The idea was not approved.")
    if row["image_status"] == "rejected":
        problems.append("The design was rejected.")
    if row["draft_status"] != "drafted" or not row["printify_draft_url"]:
        problems.append("There is no Printify draft.")
    if not row["image_url"]:
        problems.append("The design image is missing.")
    if not json.loads(row["mockup_urls_json"] or "[]"):
        problems.append("The Printify mockups are missing.")

    title = (row["etsy_title"] or "").strip()
    if not title:
        problems.append("The title is missing.")
    elif len(title) > ETSY_TITLE_MAX:
        problems.append(f"The title has {len(title)} characters; Etsy allows {ETSY_TITLE_MAX}.")
    if not (row["etsy_description"] or "").strip():
        problems.append("The description is missing.")
    tags = json.loads(row["etsy_tags_json"] or "[]")
    if not tags:
        problems.append("The tags are missing.")
    elif len(tags) > ETSY_TAGS_MAX:
        problems.append(f"There are {len(tags)} tags; Etsy allows {ETSY_TAGS_MAX}.")
    too_long = [t for t in tags if len(t) > ETSY_TAG_LEN_MAX]
    if too_long:
        problems.append(f"Tags over {ETSY_TAG_LEN_MAX} characters: {', '.join(too_long)}.")
    if not row["price_cents"] or row["price_cents"] <= 0:
        problems.append("The price is missing.")
    return problems


def lineage_set_publish_status(conn, lineage_id: str, status: str) -> None:
    """Record check 2, or that an approved product was published.

    'approved' needs a complete product, 'published' needs an approval, and a
    published product can't go back to review.
    """
    if status not in _PUBLISH_STATUSES:
        raise ValueError(f"publish_status must be one of {_PUBLISH_STATUSES}, got {status!r}")
    row = _lineage_row(conn, lineage_id)
    if row is None:
        raise ValueError(f"unknown lineage_id {lineage_id!r}")
    current = row["publish_status"]
    if current == "published" and status != "published":
        raise ValueError("this product is already published")
    if status == "approved":
        problems = product_review_problems(row)
        if problems:
            raise ValueError("can't approve this product: " + " ".join(problems))
    if status == "published" and current not in {"approved", "published"}:
        raise ApprovalRequired(f"{lineage_id} was not approved at the final-product check")
    conn.execute(
        "UPDATE lineage SET publish_status = ?, last_updated_at = ? WHERE lineage_id = ?",
        (status, _now(), lineage_id),
    )
    conn.commit()


# Conditions shared by every stage behind a check.
_IDEA_APPROVED = "prompt_status = 'approved' AND image_status != 'rejected'"
_IN_CHECK_2 = (f"{_IDEA_APPROVED} AND draft_status = 'drafted' "
               "AND printify_draft_url IS NOT NULL AND etsy_listing_url IS NULL")

_STAGE_WHERE = {
    "prompt_review":  "prompt_status = 'unreviewed'",
    "image_gen":      "prompt_status = 'approved' AND image_url IS NULL",
    "copy_gen":       f"{_IDEA_APPROVED} AND image_url IS NOT NULL AND etsy_title IS NULL",
    "draft_create":   f"{_IDEA_APPROVED} AND image_url IS NOT NULL "
                      "AND etsy_title IS NOT NULL AND printify_draft_url IS NULL",
    "mockup_sync":    f"{_IN_CHECK_2} AND publish_status = 'unreviewed' "
                      "AND (mockup_urls_json IS NULL OR price_cents IS NULL)",
    "publish_review": f"{_IN_CHECK_2} AND publish_status = 'unreviewed'",
    "publish":        f"{_IN_CHECK_2} AND publish_status = 'approved'",
    "etsy_publish":   "draft_status = 'drafted' AND etsy_listing_url IS NULL",
    "stats_sync":     "etsy_listing_url IS NOT NULL",
}


def lineage_pending_for_stage(conn, stage: str) -> list[sqlite3.Row]:
    """Return lineage rows that are ready for the next pipeline stage.

    stage values:
      'prompt_review'  — CHECK 1: ideas waiting for a person (dashboard)
      'image_gen'      — approved at check 1, no print file yet (script 03)
      'copy_gen'       — image exists and was not rejected, no copy yet (script 04)
      'draft_create'   — copy exists, no Printify draft yet (script 06)
      'mockup_sync'    — draft exists but its mockups or price aren't saved (script 06)
      'publish_review' — CHECK 2: finished products waiting for a person (dashboard)
      'publish'        — approved at both checks, not on Etsy yet (script 08)
      'etsy_publish'   — drafted, Etsy URL unknown (script 07 auto-detect)
      'stats_sync'     — Etsy URL known (script 07)
    """
    where = _STAGE_WHERE.get(stage)
    if where is None:
        raise ValueError(f"unknown stage {stage!r}")
    return list(conn.execute(
        f"SELECT * FROM lineage WHERE {where} ORDER BY created_at"
    ))


def lineage_assert_approved(conn, lineage_id: str, stage: str) -> sqlite3.Row:
    """Re-read a row just before spending money ('image_gen') or publishing
    ('publish') and return it. Raises ApprovalRequired if it is no longer cleared,
    for example because someone rejected or edited it during the run."""
    if stage not in {"image_gen", "publish"}:
        raise ValueError(f"no human check guards stage {stage!r}")
    row = conn.execute(
        f"SELECT * FROM lineage WHERE lineage_id = ? AND {_STAGE_WHERE[stage]}",
        (lineage_id,),
    ).fetchone()
    if row is None:
        raise ApprovalRequired(f"{lineage_id} is not approved for {stage}")
    return row


def lineage_research_context(conn, lineage_id: str) -> Optional[sqlite3.Row]:
    """The research behind an idea, for check 1. None when it has no brief."""
    return conn.execute(
        """
        SELECT b.headline_text, b.visual_concept, b.target_buyer, b.saturation,
               b.volume_signal, b.price_p25_usd, b.price_p75_usd,
               c.differentiation_note, c.research_note, t.theme_name
        FROM lineage l
        JOIN design_briefs b ON b.brief_id = l.brief_id
        JOIN concepts c ON c.concept_id = b.concept_id
        JOIN themes t ON t.theme_id = c.theme_id
        WHERE l.lineage_id = ?
        """,
        (lineage_id,),
    ).fetchone()


# ── product checks (src/quality) ──────────────────────────────────────────────

def lineage_get(conn, lineage_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT l.*, b.headline_text AS brief_headline FROM lineage l "
        "LEFT JOIN design_briefs b ON b.brief_id = l.brief_id WHERE l.lineage_id = ?",
        (lineage_id,),
    ).fetchone()


def replace_product_checks(conn, lineage_id: str, content_hash: str,
                           checks: list[tuple[str, str, str]]) -> None:
    """Swap a product's stored results for new (code, severity, message) rows."""
    now = _now()
    with conn:
        conn.execute("DELETE FROM product_checks WHERE lineage_id = ?", (lineage_id,))
        conn.executemany(
            "INSERT INTO product_checks(lineage_id, code, severity, message, content_hash, "
            "checked_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(lineage_id, *c, content_hash, now) for c in checks],
        )


def product_checks(conn, lineage_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM product_checks WHERE lineage_id = ? ORDER BY code", (lineage_id,)
    ))


def lineage_unpublished_products(conn) -> list[str]:
    """Products with a design and finished copy that are not live yet."""
    return [r["lineage_id"] for r in conn.execute(
        f"SELECT lineage_id FROM lineage WHERE {_IDEA_APPROVED} "
        "AND image_url IS NOT NULL AND etsy_title IS NOT NULL AND etsy_listing_url IS NULL "
        "AND publish_status IN ('unreviewed', 'approved') ORDER BY created_at"
    )]


# ── products that failed on their own (06) ────────────────────────────────────

def product_failure_record(conn, lineage_id: str, error: str) -> int:
    """One more failed try for a product that Printify refused or whose design can't
    be used. Returns how many tries in a row have failed."""
    now = _now()
    conn.execute(
        "INSERT INTO product_failures(lineage_id, attempts, last_error, first_failed_at, "
        "last_failed_at) VALUES (?, 1, ?, ?, ?) ON CONFLICT(lineage_id) DO UPDATE SET "
        "attempts = attempts + 1, last_error = excluded.last_error, "
        "last_failed_at = excluded.last_failed_at",
        (lineage_id, error[:1000], now, now))
    conn.commit()
    return product_failure(conn, lineage_id)["attempts"]


def product_failure(conn, lineage_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM product_failures WHERE lineage_id = ?",
                        (lineage_id,)).fetchone()


def product_failure_clear(conn, lineage_id: str) -> None:
    """After the product was created, or when the owner asks for a try at the next run."""
    conn.execute("DELETE FROM product_failures WHERE lineage_id = ?", (lineage_id,))
    conn.commit()


def product_failures(conn) -> list[sqlite3.Row]:
    """Products still waiting for Printify whose last try failed, oldest first."""
    return list(conn.execute(
        "SELECT f.*, l.etsy_title FROM product_failures f "
        "JOIN lineage l ON l.lineage_id = f.lineage_id "
        f"WHERE {_STAGE_WHERE['draft_create']} ORDER BY f.first_failed_at"
    ))


# ── product creations whose outcome is unknown (06) ──────────────────────────

def printify_create_started(conn, lineage_id: str, image_id: str, title: str) -> None:
    """Written right before 06 asks Printify to create this product."""
    conn.execute(
        "INSERT INTO printify_create_attempts(lineage_id, image_id, title, sent_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(lineage_id) DO UPDATE SET image_id = excluded.image_id, "
        "title = excluded.title, sent_at = excluded.sent_at",
        (lineage_id, str(image_id), title, _now()))
    conn.commit()


def printify_create_unsettled(conn, lineage_id: str) -> Optional[sqlite3.Row]:
    """The last create request for this product, if its outcome is not known: it may have
    made a product in Printify, so look for that one before creating again."""
    return conn.execute("SELECT * FROM printify_create_attempts WHERE lineage_id = ?",
                        (lineage_id,)).fetchone()


def printify_create_settled(conn, lineage_id: str) -> None:
    """The outcome is known: the product was created and saved, or Printify refused it."""
    conn.execute("DELETE FROM printify_create_attempts WHERE lineage_id = ?", (lineage_id,))
    conn.commit()


def printify_product_ids(conn) -> set[str]:
    """Printify product ids already saved for some product (from printify_draft_url)."""
    from src.printify import extract_product_id
    return {pid for (url,) in conn.execute(
        "SELECT printify_draft_url FROM lineage WHERE printify_draft_url IS NOT NULL")
        if (pid := extract_product_id(url))}


# ── drawings by Claude ────────────────────────────────────────────────────────

def drawings_waiting(conn) -> list[sqlite3.Row]:
    """Approved ideas that have a drawing but no print file yet."""
    return list(conn.execute(
        "SELECT l.*, b.headline_text AS brief_headline, d.svg FROM lineage l "
        "JOIN designs d ON d.lineage_id = l.lineage_id "
        "LEFT JOIN design_briefs b ON b.brief_id = l.brief_id "
        "WHERE l.prompt_status = 'approved' AND l.image_status != 'rejected' "
        "AND l.image_url IS NULL ORDER BY l.created_at"
    ))


def link_print_file(conn, lineage_id: str, svg: str, image: str) -> bool:
    """Give a product its print file. False when the approval was withdrawn or the
    drawing was replaced while the file was being made."""
    linked = conn.execute(
        "UPDATE lineage SET image_url = ?, last_updated_at = ? "
        f"WHERE lineage_id = ? AND {_IDEA_APPROVED} AND image_url IS NULL "
        "AND EXISTS (SELECT 1 FROM designs d WHERE d.lineage_id = lineage.lineage_id AND d.svg = ?)",
        (image, _now(), lineage_id, svg)).rowcount
    conn.commit()
    return bool(linked)


def drop_drawing(conn, lineage_id: str, svg: str) -> None:
    """Remove this drawing, unless a newer one has replaced it."""
    conn.execute("DELETE FROM designs WHERE lineage_id = ? AND svg = ?", (lineage_id, svg))
    conn.commit()


def drawing_svg(conn, lineage_id: str) -> Optional[str]:
    row = conn.execute("SELECT svg FROM designs WHERE lineage_id = ?", (lineage_id,)).fetchone()
    return row["svg"] if row else None


# ── Claude's reviews and reports ──────────────────────────────────────────────

def save_claude_review(conn, lineage_id: str, concerns: list[str], content_hash: str) -> None:
    conn.execute("INSERT OR REPLACE INTO claude_reviews VALUES (?, ?, ?, ?)",
                 (lineage_id, json.dumps(concerns), content_hash, _now()))
    conn.commit()


def claude_review(conn, lineage_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM claude_reviews WHERE lineage_id = ?",
                        (lineage_id,)).fetchone()


def save_shop_report(conn, body: str) -> None:
    conn.execute("INSERT INTO shop_reports(body, created_at) VALUES (?, ?)", (body, _now()))
    conn.commit()


def latest_shop_report(conn) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM shop_reports ORDER BY report_id DESC LIMIT 1").fetchone()


# ── listing_stats ─────────────────────────────────────────────────────────────

def record_stats(conn, lineage_id: str, views: int, favorites: int) -> int:
    prev = conn.execute(
        "SELECT views, favorites FROM listing_stats WHERE lineage_id = ? "
        "ORDER BY snapshot_at DESC, snapshot_id DESC LIMIT 1",
        (lineage_id,),
    ).fetchone()
    views_delta = (views - prev["views"]) if prev else None
    favorites_delta = (favorites - prev["favorites"]) if prev else None
    cur = conn.execute(
        "INSERT INTO listing_stats(lineage_id, snapshot_at, views, favorites, "
        "views_delta, favorites_delta) VALUES (?, ?, ?, ?, ?, ?)",
        (lineage_id, _now(), views, favorites, views_delta, favorites_delta),
    )
    conn.commit()
    return cur.lastrowid


# ── feedback signal ───────────────────────────────────────────────────────────

def get_top_performers(conn, weeks: int = 4, limit: int = 8) -> list[dict]:
    """Published designs with the biggest favorites gain, best first.

    Primes script 02's prompts. Unlike load_feedback_signal this keeps designs
    that have no brief, because prompt_text alone is enough to learn from.
    """
    rows = conn.execute(
        """
        SELECT COALESCE(b.category, l.category) AS category,
               b.headline_text, l.prompt_text,
               COALESCE(SUM(s.favorites_delta), 0) AS fav_total,
               COALESCE(SUM(s.views_delta), 0)     AS views_total,
               (SELECT favorites FROM listing_stats s2
                  WHERE s2.lineage_id = l.lineage_id
                  ORDER BY snapshot_at DESC, snapshot_id DESC LIMIT 1) AS last_favs,
               (SELECT views FROM listing_stats s2
                  WHERE s2.lineage_id = l.lineage_id
                  ORDER BY snapshot_at DESC, snapshot_id DESC LIMIT 1) AS last_views
        FROM listing_stats s
        JOIN lineage l            ON l.lineage_id = s.lineage_id
        LEFT JOIN design_briefs b ON b.brief_id   = l.brief_id
        WHERE s.favorites_delta IS NOT NULL
          AND s.snapshot_at >= datetime('now', ?)
        GROUP BY l.lineage_id
        ORDER BY fav_total DESC
        LIMIT ?
        """,
        (f"-{weeks * 7} days", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def load_rejection_signal(conn, weeks: int = 4) -> dict:
    """Aggregate human/AI rejections so generation stages can steer away
    from directions that keep getting rejected at check 1, by the image screen, or at check 2.

    Rejections accumulate before the first listing ever ships, so this is
    available even during a cold start (unlike listing_stats).
    """
    cutoff = f"-{weeks * 7} days"

    by_category = conn.execute(
        """
        SELECT COALESCE(category, '?') AS category,
               SUM(CASE WHEN prompt_status = 'rejected' THEN 1 ELSE 0 END) AS prompts_rejected,
               SUM(CASE WHEN image_status  = 'rejected' THEN 1 ELSE 0 END) AS images_rejected,
               SUM(CASE WHEN publish_status = 'rejected' THEN 1 ELSE 0 END) AS products_rejected
        FROM lineage
        WHERE 'rejected' IN (prompt_status, image_status, publish_status)
          AND last_updated_at >= datetime('now', ?)
        GROUP BY COALESCE(category, '?')
        ORDER BY prompts_rejected + images_rejected + products_rejected DESC
        """,
        (cutoff,),
    ).fetchall()

    samples = conn.execute(
        """
        SELECT category, prompt_text, ai_feedback,
               CASE WHEN prompt_status = 'rejected' THEN 'prompt'
                    WHEN image_status = 'rejected' THEN 'image'
                    ELSE 'product' END AS rejected_at
        FROM lineage
        WHERE 'rejected' IN (prompt_status, image_status, publish_status)
          AND prompt_text IS NOT NULL
          AND last_updated_at >= datetime('now', ?)
        ORDER BY last_updated_at DESC
        LIMIT 12
        """,
        (cutoff,),
    ).fetchall()

    return {
        "rejected_by_category": [
            {"category": r["category"],
             "prompts_rejected": r["prompts_rejected"],
             "images_rejected": r["images_rejected"],
             "products_rejected": r["products_rejected"]}
            for r in by_category
        ],
        "recent_rejected_prompts": [
            {"category": r["category"], "prompt_text": r["prompt_text"],
             "rejected_at": r["rejected_at"], "ai_feedback": r["ai_feedback"]}
            for r in samples
        ],
    }


def _recent_themes(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT DISTINCT theme_name, cultural_tension, run_id
        FROM themes
        WHERE created_at >= datetime('now', '-56 days')
        ORDER BY created_at DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def load_feedback_signal(conn, weeks: int = 4, *, use_etsy_stats: bool = True) -> dict:
    """Return the feedback dict consumed by themes.generate_themes.

    With use_etsy_stats=False it holds only the shop's own history: rejections
    and recent themes, with nothing that came from Etsy views or favorites.

    Cold-start sentinel when listing_stats is empty. Rejection data is
    included in both branches — approval-gate rejections exist long before
    the first published listing produces stats.
    """
    rejection_signal = load_rejection_signal(conn, weeks=weeks)
    has_stats = use_etsy_stats and conn.execute(
        "SELECT 1 FROM listing_stats LIMIT 1").fetchone()
    if not has_stats:
        return {
            "is_cold_start": True,
            "weeks_analyzed": 0,
            "top_winning_briefs": [],
            "underrepresented_categories": [],
            "winning_style_tags": [],
            "recently_explored_themes": _recent_themes(conn),
            "rejection_signal": rejection_signal,
        }

    cutoff_days = weeks * 7
    cutoff = f"-{cutoff_days} days"

    top_rows = conn.execute(
        """
        SELECT b.brief_id, b.category, b.headline_text,
               COALESCE(SUM(s.favorites_delta), 0) AS fav_total
        FROM listing_stats s
        JOIN lineage l ON l.lineage_id = s.lineage_id
        JOIN design_briefs b ON b.brief_id = l.brief_id
        WHERE s.favorites_delta IS NOT NULL
          AND s.snapshot_at >= datetime('now', ?)
        GROUP BY b.brief_id
        ORDER BY fav_total DESC
        LIMIT 5
        """,
        (cutoff,),
    ).fetchall()

    top_winning_briefs = []
    for r in top_rows:
        themes = conn.execute(
            """
            SELECT DISTINCT t.theme_name FROM themes t
            JOIN concepts c ON c.theme_id = t.theme_id
            JOIN design_briefs b ON b.concept_id = c.concept_id
            WHERE b.brief_id = ?
            """,
            (r["brief_id"],),
        ).fetchall()
        top_winning_briefs.append({
            "brief_id": r["brief_id"],
            "category": r["category"],
            "headline_text": r["headline_text"],
            "favorites_delta_total": r["fav_total"],
            "themes": [t["theme_name"] for t in themes],
        })

    underrep = conn.execute(
        """
        SELECT b.category, COUNT(DISTINCT l.lineage_id) AS published_count
        FROM design_briefs b
        JOIN lineage l ON l.brief_id = b.brief_id
        WHERE l.etsy_listing_url IS NOT NULL
        GROUP BY b.category
        ORDER BY published_count ASC
        LIMIT 3
        """
    ).fetchall()

    tag_rows = conn.execute(
        """
        WITH ranked AS (
            SELECT b.brief_id, b.style_tags_json,
                   COALESCE(SUM(s.favorites_delta), 0) AS fav_total
            FROM listing_stats s
            JOIN lineage l ON l.lineage_id = s.lineage_id
            JOIN design_briefs b ON b.brief_id = l.brief_id
            WHERE s.favorites_delta IS NOT NULL
            GROUP BY b.brief_id
        )
        SELECT j.value AS tag,
               COUNT(*) AS frequency,
               AVG(r.fav_total) AS avg_favorites_delta
        FROM ranked r, json_each(r.style_tags_json) j
        WHERE r.fav_total > 0
        GROUP BY tag
        ORDER BY avg_favorites_delta DESC, frequency DESC
        LIMIT 10
        """
    ).fetchall()

    return {
        "is_cold_start": False,
        "weeks_analyzed": weeks,
        "top_winning_briefs": top_winning_briefs,
        "underrepresented_categories": [
            {"category": r["category"], "published_count": r["published_count"]} for r in underrep
        ],
        "winning_style_tags": [
            {"tag": r["tag"], "frequency": r["frequency"],
             "avg_favorites_delta": float(r["avg_favorites_delta"])}
            for r in tag_rows
        ],
        "recently_explored_themes": _recent_themes(conn),
        "rejection_signal": rejection_signal,
    }
