"""Run the checks for a product, store the results, and decide if it may publish."""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Callable, Optional

from src import db, drawing
from src.config import env_flag, env_float
from src.quality import checks
from src.print_prep import load_design, on_white, readable_colors
from src.quality.checks import BLOCKING, ERROR, WARN, Finding

# Bump when a rule changes, so products checked under the old rules are rechecked.
RULES_VERSION = "1"

_HASHED = ("etsy_title", "etsy_description", "etsy_tags_json", "image_url", "prompt_text")

_VISION_PROMPT = """Look at this t-shirt graphic and report only what is visible.
Return JSON with these keys:
- text_seen: every word in the image, copied letter by letter. Do NOT correct spelling mistakes. Use an empty string if there is no text.
- brands: list of real brand names, logos, or copyrighted characters you recognise. Empty list if none.
- phrase_risk: if the slogan is a well-known trademark, catchphrase, lyric or movie quote, name its owner or source in one short sentence. Otherwise an empty string.
- print_problems: list of short notes about garbled letters, cut-off artwork, gradients or photo textures. Empty list if none."""

_VISION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "text_seen": {"type": "STRING"},
        "brands": {"type": "ARRAY", "items": {"type": "STRING"}},
        "phrase_risk": {"type": "STRING"},
        "print_problems": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["text_seen", "brands", "phrase_risk", "print_problems"],
}


def _row(conn, lineage_id: str):
    row = db.lineage_get(conn, lineage_id)
    if row is None:
        raise KeyError(f"no product {lineage_id!r}")
    return row


def content_hash(row) -> str:
    payload = json.dumps([RULES_VERSION, *(row[k] for k in _HASHED)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _tags(row) -> list[str]:
    try:
        tags = json.loads(row["etsy_tags_json"] or "[]")
    except json.JSONDecodeError:
        return []
    return [str(t) for t in tags] if isinstance(tags, list) else []


# ── network edges (replaceable in tests) ──────────────────────────────────────

def fetch_image(url: str) -> bytes:
    return load_design(url)


def read_image(data: bytes) -> dict:
    """Ask Gemini what the image shows. Raises when Gemini is unavailable."""
    from google import genai
    from src.gemini_client import generate_json
    from src.models import model_for

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return generate_json(client, _VISION_PROMPT, model=model_for("vision"),
                         schema=_VISION_SCHEMA, temperature=0.0, image_bytes=data)


def _reason(e: Exception) -> str:
    """Name the problem without its text, which can hold a URL or a key."""
    if isinstance(e, KeyError):
        return f"{e.args[0]} is not set"
    return type(e).__name__


# ── running ───────────────────────────────────────────────────────────────────

def _image_findings(row, headline, fetch, read, svg) -> tuple[list[Finding], str]:
    if not row["image_url"]:
        return [Finding("image_file", checks.FAIL, "There is no design image.")], ""
    try:
        data = fetch(row["image_url"])
    except Exception as e:
        return [Finding("image_file", ERROR, f"The image could not be downloaded ({_reason(e)}).")], ""

    width = env_float("POD_PRINT_WIDTH_IN", 12.0) * env_float("POD_PRINT_SCALE", 0.8)
    colors = (os.environ.get("POD_VARIANT_COLORS") or "Black,White").split(",")
    out = checks.check_image_file(data, print_width_in=width, colors=colors)
    if out[0].severity in BLOCKING:
        return out, ""
    try:
        fits = readable_colors(data, colors)
        found = drawing.review(svg, fits) if svg else None
    except Exception as e:
        return [*out, Finding("layout", ERROR, f"The drawing could not be checked ({_reason(e)}).")], ""
    out += checks.check_shirt_colors(colors, found.readable_on if found else fits)
    if found:
        return out + _drawing_findings(row, headline, found), found.text

    try:
        vision = read(on_white(data))
        seen = str(vision["text_seen"])
        brands = [str(b) for b in vision.get("brands") or []]
        risk = str(vision.get("phrase_risk") or "").strip()
        problems = [str(p) for p in vision.get("print_problems") or []]
    except Exception as e:
        out.append(Finding("image_text", ERROR,
                           f"The text in the image could not be checked ({_reason(e)})."))
        return out, ""

    out += checks.check_image_text(checks.expected_text(row["prompt_text"], headline), seen)
    if brands or risk:
        notes = ([f"it shows {', '.join(brands)}"] if brands else []) + ([risk] if risk else [])
        out.append(Finding("image_brands", WARN, f"Possible brand or quote in the design: {'; '.join(notes)}"))
    if problems:
        out.append(Finding("image_defects", WARN, f"Possible print problems: {'; '.join(problems)}"))
    return out, " ".join([seen, *brands])


def _drawing_findings(row, headline, found: drawing.Review) -> list[Finding]:
    """Claude's drawings hold their words as text, so no AI has to read them."""
    if found.problems:
        layout = Finding("layout", checks.FAIL, " ".join(found.problems))
    elif found.warnings:
        layout = Finding("layout", WARN, " ".join(found.warnings))
    else:
        layout = Finding("layout", checks.PASS, "The layout checks found no problem.")
    expected = checks.expected_text(row["prompt_text"], headline)
    return [layout, *checks.check_image_text(expected, found.text)]


def run_checks(
    conn,
    lineage_id: str,
    *,
    fetch: Optional[Callable[[str], bytes]] = None,
    read: Optional[Callable[[bytes], dict]] = None,
) -> list[Finding]:
    """Check one product and replace its stored results."""
    row = _row(conn, lineage_id)
    headline = row["brief_headline"]
    title, description, tags = row["etsy_title"] or "", row["etsy_description"] or "", _tags(row)
    findings = [
        *checks.check_ai_disclosure(description),
        *checks.check_partner_text(description),
        *checks.check_partner_setup(env_flag("ETSY_PRODUCTION_PARTNER_CONFIRMED")),
        *checks.check_handmade_claim(title, description),
        *checks.check_title(title),
        *checks.check_tags(tags),
    ]
    image_findings, seen = _image_findings(row, headline, fetch or fetch_image, read or read_image,
                                           db.drawing_svg(conn, lineage_id))
    findings += image_findings
    expected = checks.expected_text(row["prompt_text"], headline)
    findings += checks.check_protected_phrases({
        "design": f"{expected.slogan} | {expected.labels} | {seen}" if expected else seen,
        "title": title,
        "tags": " | ".join(tags),
        "description": description,
    })
    db.replace_product_checks(conn, lineage_id, content_hash(row),
                              [(f.code, f.severity, f.message) for f in findings])
    return findings


# ── reading ───────────────────────────────────────────────────────────────────

def results(conn, lineage_id: str) -> list[Finding]:
    return [Finding(r["code"], r["severity"], r["message"])
            for r in db.product_checks(conn, lineage_id)]


def is_stale(conn, lineage_id: str) -> bool:
    """True when the product was never checked, or changed since."""
    current = content_hash(_row(conn, lineage_id))
    stored = {r["content_hash"] for r in db.product_checks(conn, lineage_id)}
    return stored != {current}


def publish_blockers(conn, lineage_id: str) -> list[str]:
    """Reasons this product must not be published. Empty means clear."""
    if is_stale(conn, lineage_id):
        return ["The policy and quality checks have not run on the current version."]
    return [f.message for f in results(conn, lineage_id) if f.severity in BLOCKING]


def products_to_check(conn, *, recheck: bool = False) -> list[str]:
    """Unpublished products with finished copy whose results are missing, stale,
    or incomplete because a check could not run."""
    return [i for i in db.lineage_unpublished_products(conn) if recheck or is_stale(conn, i)
            or any(f.severity == ERROR for f in results(conn, i))]
