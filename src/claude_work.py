"""What Claude's scheduled tasks may read from and add to the shop.

They can submit ideas, a drawing for an approved idea, listing text for a finished
design, review notes and a report. Nothing here can approve, reject or publish, and
nothing here hands out views or favorites: Etsy's terms bar using its data to prompt AI.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone

from src import db, drawing, print_prep, publishing, quality
from src.quality import checks
from src.quality.service import content_hash

IDEA_FIELDS = {  # field: most characters allowed
    "headline": 120, "theme": 120, "category": 60, "visual_concept": 1000,
    "target_buyer": 300, "why_different": 600, "design_prompt": 2000,
    "research": 1000,
}
MAX_IDEAS_PER_CALL = 20
MAX_IDEAS_WAITING = 60
MAX_ITEMS_PER_LIST = 8     # keeps one run, and what it uses of the Claude plan, small
MAX_SVG_BYTES = 2_000_000

# Artwork only: nothing that runs, and nothing loaded from another address.
_UNSAFE_SVG = re.compile(
    r"""<!(doctype|entity)|<(script|foreignobject|iframe)[\s>/]|\son[a-z]+\s*=|javascript:|@import"""
    r"""|href\s*=\s*["'](?!\s*(\#|data:image/(png|jpeg);))"""
    r"""|url\((?!\s*["']?\s*(\#|data:font/))""", re.I)
_WHOLE_SVG = re.compile(r"\s*(<\?xml[^>]*\?>\s*)?<svg[\s>].*</svg>\s*", re.I | re.S)


class Refused(ValueError):
    """The submission was not saved. The message says why."""

    def __init__(self, message: str, preview: bytes | None = None):
        super().__init__(message)
        self.preview = preview    # what a refused drawing looks like


def _text(value, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Refused(f"{name} is missing")
    value = value.strip()
    if len(value) > limit:
        raise Refused(f"{name} has {len(value)} characters; the limit is {limit}")
    return value


def _decision(row) -> str:
    if row["prompt_status"] == "rejected":
        return "idea rejected"
    if row["image_status"] == "rejected":
        return "design rejected"
    if row["publish_status"] == "rejected":
        return "product rejected"
    if row["publish_status"] in ("approved", "published"):
        return "product approved"
    return "idea approved" if row["prompt_status"] == "approved" else "waiting"


def _item(conn, row) -> dict:
    full = db.lineage_get(conn, row["lineage_id"])
    return {"lineage_id": row["lineage_id"], "slogan": full["brief_headline"],
            "category": row["category"], "design_prompt": row["prompt_text"]}


def _first(items: list) -> dict:
    return {"total_waiting": len(items), "items": items[:MAX_ITEMS_PER_LIST]}


# ── what there is to do ───────────────────────────────────────────────────────

def _slogan(prompt: str) -> str:
    """For older ideas, which were stored without their slogan."""
    expected = checks.expected_text(prompt)
    return expected.slogan if expected else prompt[:120]


def ideas_so_far(conn) -> dict:
    """The shop's own past ideas and what the owner decided about them."""
    past = conn.execute(
        "SELECT l.*, b.headline_text FROM lineage l LEFT JOIN design_briefs b "
        "ON b.brief_id = l.brief_id ORDER BY l.created_at DESC LIMIT 200").fetchall()
    return {
        "waiting_for_the_owner": len(db.lineage_pending_for_stage(conn, "prompt_review")),
        "past_ideas": [{"slogan": r["headline_text"] or _slogan(r["prompt_text"] or ""),
                        "category": r["category"], "decision": _decision(r)} for r in past],
    }


def designs_to_draw(conn) -> dict:
    """Approved ideas without a print file. drawing_saved means an earlier run stopped
    before finish_design."""
    waiting = [r for r in db.lineage_pending_for_stage(conn, "image_gen")
               if r["image_status"] != "rejected"]
    return {"drawing_rules": drawing.rules(), **_first([
        {**_item(conn, r), "drawing_saved": db.drawing_svg(conn, r["lineage_id"]) is not None}
        for r in waiting])}


def text_to_write(conn) -> dict:
    out = []
    for r in db.lineage_pending_for_stage(conn, "copy_gen"):
        idea = db.lineage_research_context(conn, r["lineage_id"])
        out.append({**_item(conn, r), "target_buyer": idea["target_buyer"] if idea else None})
    return _first(out)


def products_to_review(conn) -> dict:
    """Designs drawn by Claude that have listing text and are not decided yet, unless
    this exact version was reviewed before."""
    out = []
    for lineage_id in db.lineage_unpublished_products(conn):
        row, seen = db.lineage_get(conn, lineage_id), db.claude_review(conn, lineage_id)
        version = content_hash(row)
        if (row["publish_status"] != "unreviewed" or not db.drawing_svg(conn, lineage_id)
                or (seen and seen["content_hash"] == version)):
            continue
        out.append({**_item(conn, row), "version": version[:16], "title": row["etsy_title"],
                    "description": row["etsy_description"],
                    "tags": json.loads(row["etsy_tags_json"] or "[]")})
    return _first(out)


def design_image(conn, lineage_id: str) -> bytes:
    """The finished design, or the saved drawing, as a PNG on white."""
    row = db.lineage_get(conn, lineage_id)
    try:
        if row and row["image_url"]:
            return print_prep.on_white(print_prep.load_design(row["image_url"]), 1000)
        if row and (svg := db.drawing_svg(conn, lineage_id)):
            return drawing.review(svg).preview
    except (OSError, drawing.BadDrawing) as e:
        raise Refused(f"the design can't be shown: {e}") from None
    raise Refused("there is no design for this id")


def report_facts(conn) -> dict:
    """The state of the shop for the weekly report. No views, favorites or sales."""
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    waiting = {name: len(db.lineage_pending_for_stage(conn, stage)) for name, stage in {
        "ideas_for_the_owner": "prompt_review", "designs_for_claude": "image_gen",
        "listing_text_for_claude": "copy_gen", "products_to_create_in_printify": "draft_create",
        "products_for_the_owner": "publish_review", "approved_to_publish": "publish"}.items()}
    new: dict[str, dict[str, int]] = {}
    for r in conn.execute("SELECT * FROM lineage WHERE created_at >= ?", (week_ago,)):
        counts = new.setdefault(r["category"] or "none", {})
        counts[_decision(r)] = counts.get(_decision(r), 0) + 1
    blocked = []
    for r in db.lineage_pending_for_stage(conn, "publish_review"):
        if reasons := quality.publish_blockers(conn, r["lineage_id"]):
            blocked.append({"title": r["etsy_title"], "reasons": reasons})
    concerns = []
    for r in db.lineage_pending_for_stage(conn, "publish_review"):
        seen = db.claude_review(conn, r["lineage_id"])
        if seen and json.loads(seen["concerns_json"]):
            concerns.append({"title": r["etsy_title"],
                             "concerns": json.loads(seen["concerns_json"])})
    last = db.latest_shop_report(conn)
    return {
        "today": datetime.now().date().isoformat(),
        "waiting_now": waiting,
        "ideas_added_in_the_last_7_days_by_category_and_decision": new,
        "newest_idea_added": conn.execute("SELECT MAX(created_at) FROM lineage").fetchone()[0],
        "listings_published_in_total": conn.execute(
            "SELECT COUNT(*) FROM lineage WHERE publish_status = 'published'").fetchone()[0],
        "publishing_problems": [{"title": j["etsy_title"], "state": j["state"],
                                 "message": j["last_error"]} for j in publishing.open_jobs(conn)],
        "products_that_can_not_be_published_yet": blocked[:20],
        "claude_review_concerns": concerns[:20],
        "previous_report": {"date": last["created_at"][:10], "text": last["body"]} if last else None,
    }


# ── what Claude may add ───────────────────────────────────────────────────────

def _refuse_brand_names(texts: dict[str, str], name: str) -> None:
    for f in checks.check_protected_phrases(texts):
        if f.severity == checks.FAIL:
            raise Refused(f"{name}: {f.message}")


def submit_ideas(conn, ideas) -> dict:
    """Add ideas to check 1. A headline the shop already has is skipped, so sending
    the same list twice is safe. One bad idea stops the whole list."""
    if not isinstance(ideas, list) or not 1 <= len(ideas) <= MAX_IDEAS_PER_CALL:
        raise Refused(f"send a list of 1 to {MAX_IDEAS_PER_CALL} ideas")
    if not all(isinstance(i, dict) for i in ideas):
        raise Refused("each idea must be an object")
    ideas = [{f: _text(i.get(f), f, limit) for f, limit in IDEA_FIELDS.items()} for i in ideas]
    for idea in ideas:
        if "etsy" in idea["research"].casefold():
            raise Refused("research may not use Etsy data")
        _refuse_brand_names({f: idea[f] for f in ("headline", "design_prompt")}, idea["headline"])

    known = {r["headline_text"].casefold()
             for r in conn.execute("SELECT headline_text FROM design_briefs")}
    new, skipped = [], []
    for idea in ideas:
        key = idea["headline"].casefold()
        (skipped if key in known else new).append(idea)
        known.add(key)
    waiting = len(db.lineage_pending_for_stage(conn, "prompt_review"))
    if waiting + len(new) > MAX_IDEAS_WAITING:
        raise Refused(f"{waiting} ideas are already waiting for review")

    created = []
    if new:
        run_id = db.create_run(conn, str(uuid.uuid4()), {"source": "claude"}, "claude")
        themes: dict[tuple, str] = {}
        for rank, idea in enumerate(new, 1):
            group = (idea["theme"], idea["category"])
            if group not in themes:
                themes[group] = db.insert_theme(conn, db.Theme(
                    theme_id=str(uuid.uuid4()), run_id=run_id, theme_name=idea["theme"],
                    description=idea["theme"], category=idea["category"],
                    cultural_tension=idea["theme"]))
            concept_id = db.insert_concept(conn, db.Concept(
                concept_id=str(uuid.uuid4()), theme_id=themes[group],
                concept_name=idea["headline"], headline_text=idea["headline"],
                visual_concept=idea["visual_concept"], style_tags=[], evidence_listing_ids=[],
                target_buyer=idea["target_buyer"], differentiation_note=idea["why_different"],
                research_note=idea["research"], selected=True))
            brief_id = db.insert_brief(conn, db.DesignBriefRow(
                brief_id=str(uuid.uuid4()), run_id=run_id, concept_id=concept_id, rank=rank,
                category=idea["category"], headline_text=idea["headline"],
                visual_concept=idea["visual_concept"], style_tags=[],
                image_prompt_seed=idea["design_prompt"], saturation="unknown",
                volume_signal="unknown", composite_score=0, target_buyer=idea["target_buyer"]))
            lineage_id = db.lineage_create(conn, brief_id=brief_id,
                                           prompt_text=idea["design_prompt"],
                                           category=idea["category"])
            created.append({"lineage_id": lineage_id, "headline": idea["headline"]})
        db.finish_run(conn, run_id)
    return {"created": created, "skipped": [i["headline"] for i in skipped]}


def check_drawing(row, svg: str) -> drawing.Review:
    """The layout review, plus: do the words match the approved slogan?"""
    found = drawing.review(svg)
    expected = checks.expected_text(row["prompt_text"], row["brief_headline"])
    for f in checks.check_image_text(expected, found.text):
        if f.severity == checks.FAIL:
            found.problems.append(f.message)
        elif f.severity == checks.WARN:
            found.warnings.append(f.message)
    return found


def submit_design(conn, lineage_id: str, svg: str) -> dict:
    """Save the drawing for an approved idea, if its layout has no problems. It can
    be replaced until the print file exists. The preview is made either way."""
    if len(svg.encode("utf-8")) > MAX_SVG_BYTES:
        raise Refused("the SVG is over 2 MB")
    if not _WHOLE_SVG.fullmatch(svg):
        raise Refused("send one complete SVG")
    if _UNSAFE_SVG.search(svg):
        raise Refused("the SVG may not contain scripts or outside links")
    row = db.lineage_get(conn, lineage_id)
    if row is None or lineage_id not in {
            r["lineage_id"] for r in db.lineage_pending_for_stage(conn, "image_gen")}:
        raise Refused("this idea is not waiting for a design")
    try:
        found = check_drawing(row, svg)
    except drawing.BadDrawing as e:
        raise Refused(str(e)) from None
    preview = str(print_prep.save_preview(lineage_id, found.preview))
    if found.problems:
        raise Refused(" ".join([*found.problems, *found.warnings, f"Preview: {preview}"]),
                      found.preview)
    # One statement, so an approval withdrawn meanwhile still counts.
    saved = conn.execute(
        "INSERT INTO designs(lineage_id, svg, submitted_at) SELECT lineage_id, ?, ? FROM lineage "
        "WHERE lineage_id = ? AND prompt_status = 'approved' AND image_status != 'rejected' "
        "AND image_url IS NULL "
        "ON CONFLICT(lineage_id) DO UPDATE SET svg = excluded.svg, "
        "submitted_at = excluded.submitted_at", (svg, db._now(), lineage_id)).rowcount
    conn.commit()
    if not saved:
        raise Refused("this idea is not waiting for a design")
    return {"saved": lineage_id, "warnings": found.warnings, "preview": preview}


def make_print_file(conn, row) -> str | None:
    """Turn the saved drawing in `row` (from db.drawings_waiting) into the print file.
    Raises BadDrawing, and removes the drawing, when it fails the layout checks. None
    when the idea or its drawing changed meanwhile."""
    lineage_id, svg = row["lineage_id"], row["svg"]
    try:
        if problems := check_drawing(row, svg).problems:
            raise drawing.BadDrawing(" ".join(problems))
        image = print_prep.save_design(lineage_id, drawing.print_file(svg))
    except drawing.BadDrawing:
        db.drop_drawing(conn, lineage_id, svg)
        raise
    return image if db.link_print_file(conn, lineage_id, svg, image) else None


def finish_design(conn, lineage_id: str) -> None:
    """Make the print file from the saved drawing. After this it can't be replaced."""
    row = next((r for r in db.drawings_waiting(conn) if r["lineage_id"] == lineage_id), None)
    if row is None:
        raise Refused("there is no saved drawing waiting for this id")
    try:
        if make_print_file(conn, row) is None:
            raise Refused("the idea or its drawing just changed")
    except drawing.BadDrawing as e:
        raise Refused(f"the drawing was removed, draw it again. {e}") from None


def submit_copy(conn, lineage_id: str, title, description, tags) -> dict:
    """Save the listing text for a design that has none yet. Etsy's two required
    disclosure lines are added when missing."""
    title = _text(title, "title", db.ETSY_TITLE_MAX)
    description = checks.with_disclosures(_text(description, "description", 10_000))
    if not isinstance(tags, list) or not 1 <= len(tags) <= db.ETSY_TAGS_MAX:
        raise Refused(f"send 1 to {db.ETSY_TAGS_MAX} tags")
    tags = [_text(t, "a tag", db.ETSY_TAG_LEN_MAX) for t in tags]
    if lineage_id not in {r["lineage_id"] for r in db.lineage_pending_for_stage(conn, "copy_gen")}:
        raise Refused("this product is not waiting for listing text")
    found = [*checks.check_ai_disclosure(description), *checks.check_title(title),
             *checks.check_tags(tags), *checks.check_handmade_claim(title, description),
             *checks.check_protected_phrases(
                 {"title": title, "tags": " | ".join(tags), "description": description})]
    if bad := [f.message for f in found if f.severity == checks.FAIL]:
        raise Refused(" ".join(bad))
    db.lineage_upsert(conn, lineage_id, etsy_title=title, etsy_description=description,
                      etsy_tags_json=json.dumps(tags))
    return {"saved": lineage_id,
            "warnings": [f.message for f in found if f.severity == checks.WARN]}


def submit_review(conn, lineage_id: str, version: str, concerns) -> dict:
    """Save what Claude noticed, for the owner to read at check 2."""
    if not isinstance(concerns, list) or len(concerns) > 10:
        raise Refused("send a list of at most 10 concerns; an empty list means none")
    concerns = [_text(c, "a concern", 400) for c in concerns]
    row = db.lineage_get(conn, lineage_id)
    if row is None or row["publish_status"] != "unreviewed":
        raise Refused("this product is not waiting for a review")
    current = content_hash(row)
    if version != current[:16]:
        raise Refused("this product changed, so review it again")
    db.save_claude_review(conn, lineage_id, concerns, current)
    return {"saved": lineage_id, "concerns": len(concerns)}


def submit_report(conn, text) -> None:
    db.save_shop_report(conn, _text(text, "the report", 6000))
