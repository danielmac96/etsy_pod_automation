"""What Claude's scheduled tasks may read from and add to the shop.

They can submit ideas, a drawing for an approved idea, and listing text for a
finished design. Nothing here can approve, reject or publish.
"""
from __future__ import annotations

import json
import re
import uuid

from src import db, drawing, print_prep
from src.quality import checks

IDEA_FIELDS = {  # field: most characters allowed
    "headline": 120, "theme": 120, "category": 60, "visual_concept": 1000,
    "target_buyer": 300, "why_different": 600, "design_prompt": 2000,
}
MAX_IDEAS_PER_CALL = 20
MAX_IDEAS_WAITING = 60
MAX_SVG_BYTES = 2_000_000

# Artwork only: nothing that runs, and nothing loaded from another address.
_UNSAFE_SVG = re.compile(
    r"""<!(doctype|entity)|<(script|foreignobject|iframe)[\s>/]|\son[a-z]+\s*=|javascript:|@import"""
    r"""|href\s*=\s*["'](?!\s*(\#|data:image/(png|jpeg);))"""
    r"""|url\((?!\s*["']?\s*(\#|data:font/))""", re.I)
_WHOLE_SVG = re.compile(r"\s*(<\?xml[^>]*\?>\s*)?<svg[\s>].*</svg>\s*", re.I | re.S)


class Refused(ValueError):
    """The submission was not saved. The message says why."""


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


def _needs_design(conn) -> list:
    drawn = {r["lineage_id"] for r in conn.execute("SELECT lineage_id FROM designs")}
    return [r for r in db.lineage_pending_for_stage(conn, "image_gen")
            if r["image_status"] != "rejected" and r["lineage_id"] not in drawn]


def work(conn) -> dict:
    """What there is to do, plus the shop's own past decisions. It leaves out views
    and favorites: Etsy's terms bar using its data to prompt AI."""
    def item(row) -> dict:
        full = db.lineage_get(conn, row["lineage_id"])
        return {"lineage_id": row["lineage_id"], "headline": full["brief_headline"],
                "category": row["category"], "design_prompt": row["prompt_text"]}

    past = conn.execute("SELECT * FROM lineage ORDER BY created_at DESC LIMIT 200").fetchall()
    return {
        "ideas_waiting_for_review": len(db.lineage_pending_for_stage(conn, "prompt_review")),
        "drawing_rules": drawing.rules(),
        "needs_design": [item(r) for r in _needs_design(conn)],
        "needs_copy": [{**item(r), "image_url": print_prep.design_location(r["image_url"])}
                       for r in db.lineage_pending_for_stage(conn, "copy_gen")],
        "past_ideas": [{**item(r), "decision": _decision(r)} for r in past],
    }


def submit_ideas(conn, ideas) -> dict:
    """Add ideas to check 1. A headline the shop already has is skipped, so sending
    the same list twice is safe. One bad idea stops the whole list."""
    if not isinstance(ideas, list) or not 1 <= len(ideas) <= MAX_IDEAS_PER_CALL:
        raise Refused(f"send a list of 1 to {MAX_IDEAS_PER_CALL} ideas")
    if not all(isinstance(i, dict) for i in ideas):
        raise Refused("each idea must be an object")
    ideas = [{f: _text(i.get(f), f, limit) for f, limit in IDEA_FIELDS.items()} for i in ideas]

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
                selected=True))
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
        raise Refused(" ".join([*found.problems, *found.warnings, f"Preview: {preview}"]))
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


def submit_copy(conn, lineage_id: str, title, description, tags) -> None:
    """Save the listing text for a design that has none yet."""
    title = _text(title, "title", db.ETSY_TITLE_MAX)
    description = _text(description, "description", 10_000)
    if not isinstance(tags, list) or not 1 <= len(tags) <= db.ETSY_TAGS_MAX:
        raise Refused(f"send 1 to {db.ETSY_TAGS_MAX} tags")
    tags = [_text(t, "a tag", db.ETSY_TAG_LEN_MAX) for t in tags]
    if lineage_id not in {r["lineage_id"] for r in db.lineage_pending_for_stage(conn, "copy_gen")}:
        raise Refused("this product is not waiting for listing text")
    db.lineage_upsert(conn, lineage_id, etsy_title=title, etsy_description=description,
                      etsy_tags_json=json.dumps(tags))
