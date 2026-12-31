"""Dashboard for the two human checks in the Etsy POD pipeline.

Run with:
    streamlit run scripts/approve_app.py

Check 1, Ideas: approve or reject each idea before Claude draws it.
Check 2, Final products: approve or reject each finished product before it is
published to Etsy. Both are per item on purpose: Etsy requires individual human
review, so there is no "approve all".

Reads and writes the shop database only through the src/db.py helpers.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src import daily_check, db as pod_db, orders, publishing, quality, schedule  # noqa: E402
from src.print_prep import design_location  # noqa: E402
from src.quality.panel import render_checks, render_claude_review  # noqa: E402
from src.schedule import BY_NAME, JOBS  # noqa: E402

load_dotenv(PROJECT_ROOT / ".env", override=True)  # pick up edits without a restart
DB_PATH = str(pod_db.shop_path())


# ── shared helpers ────────────────────────────────────────────────────────────

@st.cache_resource
def get_conn():
    conn = pod_db.connect(DB_PATH, check_same_thread=False)
    pod_db.run_migrations(conn)
    return conn


def _key(name: str, row, value) -> str:
    """Widget key that changes with the stored value, so a field always starts
    from what is in the database and never from an older version of the item."""
    return f"{name}_{row['lineage_id']}_{hashlib.sha1(repr(value).encode()).hexdigest()[:8]}"


def _dollars(cents: int | None) -> str:
    return f"${cents / 100:,.2f}" if cents else "unknown"


def _count(stage: str) -> int:
    return len(pod_db.lineage_pending_for_stage(get_conn(), stage))


def _run_script(log_area, script_name: str, *args: str) -> int:
    """Stream a pipeline script's stdout into a Streamlit log expander."""
    proc = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "scripts" / script_name), *args],
        cwd=PROJECT_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        encoding="utf-8", errors="replace", bufsize=1, env={**os.environ, "PYTHONUTF8": "1"},
    )
    lines: list[str] = []
    for line in proc.stdout:  # type: ignore[union-attr]
        lines.append(line.rstrip())
        log_area.code("\n".join(lines[-200:]))
    proc.wait()
    return proc.returncode


def _run_chain(label: str, key: str, *scripts: str) -> None:
    if st.button(label, key=key):
        log = st.expander("Log", expanded=True).empty()
        rc = 0
        for script in scripts:
            rc = _run_script(log, script)
            if rc != 0:
                break
        (st.success if rc == 0 else st.error)(
            "Finished." if rc == 0 else f"{script} failed with exit code {rc}.")


def _run_job(label: str, name: str) -> None:
    """Run one of the schedule's jobs now. It waits for a scheduled run to finish, so
    nothing is created twice."""
    if st.button(label, key=f"run_{name}"):
        with st.spinner("Working. This can take a few minutes."):
            rc = _run_script(st.expander("Log", expanded=True).empty(), "run_schedule.py",
                             "--now", name)
        (st.success if rc == 0 else st.error)(
            "Finished." if rc == 0 else "That did not work. The log says why.")


def _undo_list(stage: str, set_status, label_field: str) -> None:
    """Approved items that have not been acted on yet can go back to review."""
    rows = pod_db.lineage_pending_for_stage(get_conn(), stage)
    if stage == "publish":  # too late to undo once it has gone to Printify
        rows = [r for r in rows if not publishing.is_sent(get_conn(), r["lineage_id"])]
    if not rows:
        return
    with st.expander(f"Approved, waiting for the next step ({len(rows)})"):
        for r in rows:
            cols = st.columns([5, 1])
            cols[0].text(r[label_field] or "")
            if cols[1].button("Undo", key=f"undo_{stage}_{r['lineage_id']}"):
                set_status(get_conn(), r["lineage_id"], "unreviewed")
                st.rerun()


# ── check 1: ideas ────────────────────────────────────────────────────────────

def _idea_card(r) -> None:
    conn = get_conn()
    lid = r["lineage_id"]
    research = pod_db.lineage_research_context(conn, lid)
    with st.container(border=True):
        st.subheader(research["headline_text"] if research else (r["category"] or "Idea"))
        if research:
            st.write(research["visual_concept"])
            facts = [
                ("Theme", research["theme_name"]),
                ("Buyer", research["target_buyer"]),
                ("Why it is different", research["differentiation_note"]),
                ("Claude's web research", research["research_note"]),
            ]
            has_market_data = research["volume_signal"] not in (None, "", "unknown")
            if has_market_data:
                facts += [("Etsy demand", research["volume_signal"]),
                          ("Etsy competition", research["saturation"])]
            if research["price_p25_usd"] and research["price_p75_usd"]:
                facts.append(("Typical price", f"${research['price_p25_usd']:.2f} to "
                                               f"${research['price_p75_usd']:.2f}"))
            st.markdown("  \n".join(f"**{k}:** {v}" for k, v in facts if v))
            if not has_market_data:
                st.caption("No market data was used, so judge the demand yourself.")
        else:
            st.caption("No market research is linked to this idea.")

        stored = r["prompt_text"] or ""
        text = st.text_area("Design instructions", stored, height=120,
                            key=_key("prompt", r, stored))
        edited = text != stored
        cols = st.columns(3)
        if cols[0].button("Approve", key=f"approve_idea_{lid}", type="primary",
                          disabled=edited or not stored.strip()) and not edited:
            pod_db.lineage_set_prompt_status(conn, lid, "approved")
            st.rerun()
        if cols[1].button("Reject", key=f"reject_idea_{lid}"):
            pod_db.lineage_set_prompt_status(conn, lid, "rejected")
            st.rerun()
        if edited:
            if cols[2].button("Save changes", key=f"save_idea_{lid}"):
                pod_db.lineage_upsert(conn, lid, prompt_text=text)
                st.rerun()
            st.info("Save your changes before approving.")


def render_ideas() -> None:
    st.header("Check 1: Ideas")
    st.caption("Claude draws the ideas you approve. This costs nothing extra.")
    rows = pod_db.lineage_pending_for_stage(get_conn(), "prompt_review")
    if not rows:
        st.success("No ideas are waiting for you.")
    for r in rows:
        _idea_card(r)
    _undo_list("image_gen", pod_db.lineage_set_prompt_status, "prompt_text")
    drawn = len(pod_db.drawings_waiting(get_conn()))
    if missing := _count("image_gen") - drawn:
        st.info(f"Approved ideas waiting for Claude's drawing: {missing}")
    if missing := _count("copy_gen"):
        st.info(f"Designs waiting for Claude's listing text: {missing}")
    if drawn or _count("draft_create"):
        _run_job("Create the products that are ready", "products")


# ── check 2: final products ───────────────────────────────────────────────────

def _product_card(r) -> None:
    conn = get_conn()
    lid = r["lineage_id"]
    mockups = json.loads(r["mockup_urls_json"] or "[]")
    tags = json.loads(r["etsy_tags_json"] or "[]")

    with st.container(border=True):
        images, listing = st.columns([2, 3])
        with images:
            if r["image_url"]:
                try:
                    st.image(design_location(r["image_url"]), caption="Design")
                except Exception:  # Streamlit raises its own error for a missing file
                    st.error("The design file is missing from this computer.")
            if mockups:
                grid = st.columns(2)
                for i, url in enumerate(mockups):
                    grid[i % 2].image(url, caption=f"Mockup {i + 1}")
            if r["printify_draft_url"]:
                st.markdown(f"[Open in Printify]({r['printify_draft_url']})")

        with listing:
            title = st.text_input("Title", r["etsy_title"] or "",
                                  key=_key("title", r, r["etsy_title"]))
            description = st.text_area("Description", r["etsy_description"] or "", height=220,
                                       key=_key("desc", r, r["etsy_description"]))
            st.caption("Etsy requires the description to say that AI helped make the design, "
                       "and the production partner to be disclosed. Keep those lines.")
            tag_text = st.text_area("Tags, separated by commas", ", ".join(tags),
                                    key=_key("tags", r, r["etsy_tags_json"]))
            price = st.number_input("Price in US dollars", min_value=0.0, step=0.5,
                                    value=(r["price_cents"] or 0) / 100, format="%.2f",
                                    key=_key("price", r, r["price_cents"]))
            price_cents = round(price * 100)
            if r["cost_cents"]:
                st.caption(
                    f"Printify cost is up to {_dollars(r['cost_cents'])} per item, so "
                    f"${(price_cents - r['cost_cents']) / 100:,.2f} is left before shipping "
                    "and Etsy fees. The price applies to every size and color.")
            else:
                st.caption("Printify's cost is not known yet.")

            new_tags = [t.strip() for t in tag_text.split(",") if t.strip()]
            changes = {
                field: value for field, value, stored in (
                    ("etsy_title", title, r["etsy_title"] or ""),
                    ("etsy_description", description, r["etsy_description"] or ""),
                    ("price_cents", price_cents, r["price_cents"] or 0),
                ) if value != stored
            }
            if new_tags != tags:
                changes["etsy_tags_json"] = json.dumps(new_tags)

            problems = pod_db.product_review_problems(r)
            for problem in problems:
                st.warning(problem)
            render_checks(st, conn, lid)
            render_claude_review(st, conn, lid)
            problems += quality.publish_blockers(conn, lid)

            cols = st.columns(3)
            if cols[0].button("Approve", key=f"approve_product_{lid}", type="primary",
                              disabled=bool(changes or problems)) and not (changes or problems):
                pod_db.lineage_set_publish_status(conn, lid, "approved")
                st.rerun()
            if cols[1].button("Reject", key=f"reject_product_{lid}"):
                pod_db.lineage_set_publish_status(conn, lid, "rejected")
                st.rerun()
            if changes:
                if cols[2].button("Save changes", key=f"save_product_{lid}"):
                    pod_db.lineage_upsert(conn, lid, **changes)
                    st.rerun()
                st.info("Save your changes before approving.")


def render_products() -> None:
    st.header("Check 2: Final products")
    st.caption("Approving a product publishes it to Etsy, which charges a listing fee. "
               "Nothing is published without your approval here.")
    rows = pod_db.lineage_pending_for_stage(get_conn(), "publish_review")
    if not rows:
        st.success("No finished products are waiting for you.")
    if _count("mockup_sync"):
        st.info("Some products have no mockups or price saved yet, so they can't be approved.")
        _run_job("Load missing mockups and prices", "products")
    for r in rows:
        _product_card(r)
    _undo_list("publish", pod_db.lineage_set_publish_status, "etsy_title")
    if _count("publish"):
        if BY_NAME["publish"].enabled:
            st.caption(f"Approved products are published {BY_NAME['publish'].when.lower()}. "
                       "Until then you can undo an approval above.")
        _run_job("Publish the approved products now", "publish")


# ── listings and results ──────────────────────────────────────────────────────

JOB_LABELS = {
    "sent": "Sent to Etsy, waiting for the listing",
    "failed": "Not published yet, will be tried again",
    "needs_attention": "Needs your attention",
}


def _printify_failures(conn) -> None:
    """Products that failed on their own. The others are not held up by them."""
    failures = pod_db.product_failures(conn)
    if not failures:
        return
    st.subheader("Not in Printify yet")
    for f in failures:
        lid = f["lineage_id"]
        with st.container(border=True):
            st.markdown(f"**{f['etsy_title'] or '(no title)'}**")
            next_try = schedule.product_next_try(f)
            tries = f"Failed {f['attempts']} time{'' if f['attempts'] == 1 else 's'} in a row. "
            st.write(tries + ("It is tried again at the next hourly run." if next_try is None
                              else f"It is tried once a day, next after {_local(next_try.isoformat())}."))
            st.warning(f["last_error"])
            if next_try is not None and st.button("Try again at the next run", key=f"pfy_{lid}"):
                pod_db.product_failure_clear(conn, lid)
                st.rerun()


def render_listings() -> None:
    st.header("On the way to Etsy")
    conn = get_conn()
    _printify_failures(conn)
    jobs = publishing.open_jobs(conn)
    if not jobs:
        st.success("Nothing is stuck. Every product sent to Etsy has its listing link.")
    for job in jobs:
        lid = job["lineage_id"]
        with st.container(border=True):
            st.markdown(f"**{job['etsy_title'] or '(no title)'}**")
            st.write(JOB_LABELS[job["state"]])
            if job["last_error"]:
                st.warning(job["last_error"])
            st.markdown(f"[Open in Printify]({job['printify_draft_url']})")
            if job["state"] == "needs_attention":
                st.caption("Check your Etsy shop first. If the listing is there, paste its "
                           "link. If it is not, allow another try.")
                if st.button("Not on Etsy, try again", key=f"retry_{lid}"):
                    publishing.reset_for_retry(conn, lid)
                    st.rerun()
            if job["state"] != "failed":
                pasted = st.text_input("Etsy listing URL", key=f"etsy_{lid}",
                                       placeholder="https://www.etsy.com/listing/...")
                if st.button("Save link", key=f"save_{lid}") and pasted:
                    publishing.record_live(conn, lid, pasted)
                    st.rerun()
    _run_job("Find links and update stats now", "stats")


def render_stats() -> None:
    st.header("Feedback signal (last 4 weeks)")
    conn = get_conn()
    sig = pod_db.load_feedback_signal(conn)

    if sig["is_cold_start"]:
        st.info("Cold start — no listing_stats yet.")
    else:
        st.subheader("Top winning briefs")
        if sig["top_winning_briefs"]:
            st.dataframe([
                {"brief_id": b["brief_id"][:8], "category": b["category"],
                 "headline": b["headline_text"],
                 "favorites_delta_total": b["favorites_delta_total"],
                 "themes": ", ".join(b["themes"])}
                for b in sig["top_winning_briefs"]
            ], use_container_width=True, hide_index=True)
        else:
            st.write("_no winners with positive favorites delta yet_")

        st.subheader("Underrepresented categories")
        st.dataframe(sig["underrepresented_categories"],
                     use_container_width=True, hide_index=True)

        st.subheader("Winning style tags")
        st.dataframe(sig["winning_style_tags"],
                     use_container_width=True, hide_index=True)

        st.subheader("Recently explored themes (last 8 weeks)")
        st.dataframe(sig["recently_explored_themes"],
                     use_container_width=True, hide_index=True)

    st.divider()
    _run_chain("Research new ideas now", "run_research",
               "01_research.py", "02_generate_prompts.py")


def render_report() -> None:
    st.header("Weekly report")
    st.caption("Written by Claude. Views and favorites are on the Stats page, because Etsy's "
               "terms bar giving its data to an AI.")
    report = pod_db.latest_shop_report(get_conn())
    if report:
        st.caption(f"Saved {report['created_at'][:10]}")
        st.markdown(report["body"])
    else:
        st.info("There is no report yet.")


# ── orders and schedule ───────────────────────────────────────────────────────

def _local(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%b %d, %H:%M") if iso else ""


def render_orders() -> None:
    st.header("Orders")
    st.caption("Read from Printify every 3 hours. Buyer names and addresses are not stored.")
    conn = get_conn()
    for o in orders.need_attention(conn):
        st.warning(f"Order {o['label']} {o['why']}. Open Orders in Printify.")
    period = st.radio("Period", ["Last 30 days", "All time"], horizontal=True)
    sales = orders.sales_by_design(conn, 30 if period == "Last 30 days" else None)
    if sales:
        cols = st.columns(3)
        cols[0].metric("Items sold", sum(s["sold"] for s in sales))
        cols[1].metric("Sales at list price", f"${sum(s['revenue_cents'] for s in sales) / 100:,.2f}")
        cols[2].metric("Printify cost", f"${sum(s['cost_cents'] for s in sales) / 100:,.2f}")
        st.caption("Estimates. Discounts, Etsy fees, taxes and shipping paid by the buyer are not "
                   "included. Samples, orders made by hand, reprints and canceled items don't count.")
        st.dataframe([{"Design": s["design"], "Category": s["category"], "Sold": s["sold"],
                       "Sales": f"${s['revenue_cents'] / 100:,.2f}",
                       "Printify cost": f"${s['cost_cents'] / 100:,.2f}"} for s in sales],
                     use_container_width=True, hide_index=True)
    else:
        st.info("No sales in this period.")
    if rows := orders.recent(conn):
        st.subheader("Latest orders")
        st.dataframe([{"Order": r["label"], "Date": _local(r["created_at"]), "Status": r["status"],
                       "Items": r["items"], "Counts as a sale": bool(r["counts_as_sale"])}
                      for r in rows], use_container_width=True, hide_index=True)
    _run_job("Read orders now", "orders")


def render_schedule() -> None:
    st.header("Schedule")
    conn = get_conn()
    check = daily_check.latest(conn)
    if check:
        st.subheader("Daily check")
        st.caption(f"Checked {_local(check['checked_at'])}")
        found = json.loads(check["findings_json"])
        if not found:
            st.success("Everything ran and nothing is waiting for you.")
        for f in found:
            show = {"problem": st.error, "decision": st.warning}.get(f["level"], st.info)
            show(f["message"])
    _run_job("Check now", "check")

    st.subheader("What runs without you")
    for job in JOBS:
        last = schedule.last_run(conn, job)
        result = ("off" if not job.enabled else "has not run yet" if not last
                  else f"skipped {_local(last['finished_at'])}" if last["skipped"]
                  else f"done {_local(last['finished_at'])}" if last["ok"]
                  else f"failed {_local(last['started_at'])}" if last["finished_at"]
                  else f"started {_local(last['started_at'])}, not finished")
        with st.expander(f"{job.title}: {job.when.lower()}, {result}"):
            if not job.enabled:
                st.write(f"To turn this on, set {job.switch}=1 in the .env file.")
            if last:
                st.text(last["message"] or "")
                st.code(last["output"] or "No log.")
    st.caption("Claude's own tasks for ideas, designs, text, review and the report run in the "
               "Claude desktop app.")


def _schedule_notice() -> None:
    """In the sidebar, because a schedule that stopped can't report itself."""
    seen = schedule.last_seen(get_conn())
    if seen is None:
        st.sidebar.info("The schedule is not on yet. See docs/schedule.md.")
    elif datetime.now(timezone.utc) - seen > timedelta(hours=3):
        st.sidebar.warning(f"The schedule last started {_local(seen.isoformat())}. After the "
                           "computer wakes it can take an hour. If this stays, run "
                           "`python scripts/setup_schedule.py`.")


# ── page ──────────────────────────────────────────────────────────────────────

PAGES = {
    "ideas":    ("Check 1: Ideas", render_ideas, "prompt_review"),
    "products": ("Check 2: Final products", render_products, "publish_review"),
    "listings": ("Listings", render_listings, None),
    "orders":   ("Orders", render_orders, None),
    "stats":    ("Stats", render_stats, None),
    "report":   ("Weekly report", render_report, None),
    "schedule": ("Schedule", render_schedule, None),
}


def _page_label(page: str) -> str:
    label, _, stage = PAGES[page]
    return f"{label} ({_count(stage)})" if stage else label


st.set_page_config(page_title="Etsy POD dashboard", page_icon="🧵", layout="wide")
st.sidebar.title("Etsy POD")

# Notification emails link to ?tab=ideas and ?tab=products.
linked = st.query_params.get("tab")
page = st.sidebar.radio(
    "Page", list(PAGES), format_func=_page_label, label_visibility="collapsed",
    index=list(PAGES).index(linked) if linked in PAGES else 0,
)

_schedule_notice()
st.sidebar.caption(f"Database: `{DB_PATH}`")

PAGES[page][1]()
