"""Streamlit panel that shows a product's check results beside it."""
from __future__ import annotations

import json

from src import db
from src.quality import service
from src.quality.checks import BLOCKING, PASS, WARN, with_disclosures


def render_checks(st, conn, lineage_id: str) -> None:
    findings = service.results(conn, lineage_id)
    stale = service.is_stale(conn, lineage_id)
    blocking = [f for f in findings if f.severity in BLOCKING]
    warnings = [f for f in findings if f.severity == WARN]

    if stale:
        st.error("Can't publish yet: this product changed since its last check."
                 if findings else "Can't publish yet: this product has not been checked.")
    elif blocking:
        st.error(f"Can't publish: {len(blocking)} to fix")
    elif warnings:
        st.warning(f"No blocking problems, {len(warnings)} to look at")
    else:
        st.success("All checks passed")

    # Messages can contain listing text, so show them as text and not Markdown.
    for f in blocking:
        st.text(f"❌ {f.message}")
    for f in warnings:
        st.text(f"⚠️ {f.message}")
    passed = [f for f in findings if f.severity == PASS]
    if passed:
        with st.expander(f"{len(passed)} passed"):
            for f in passed:
                st.text(f"✅ {f.message}")
    description = db.lineage_get(conn, lineage_id)["etsy_description"] or ""
    if with_disclosures(description) != description.strip():
        if st.button("Add the missing disclosure lines", key=f"disclose_{lineage_id}"):
            db.lineage_upsert(conn, lineage_id, etsy_description=with_disclosures(description))
            st.rerun()
    if st.button("Run checks again" if findings else "Run checks", key=f"checks_{lineage_id}"):
        with st.spinner("Checking…"):
            service.run_checks(conn, lineage_id)
        st.rerun()


def render_claude_review(st, conn, lineage_id: str) -> None:
    """Claude's second look. Advice only; it never blocks."""
    review = db.claude_review(conn, lineage_id)
    if not review or review["content_hash"] != service.content_hash(db.lineage_get(conn, lineage_id)):
        st.caption("Claude has not reviewed this version.")
        return
    concerns = json.loads(review["concerns_json"])
    st.caption("Claude's review: " + ("look at these before you decide" if concerns
                                      else "nothing to point out"))
    for concern in concerns:
        st.text(f"💬 {concern}")
