"""No item gets past either human check without an approval."""
from __future__ import annotations

import io
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from src import db, printify

ROOT = Path(__file__).resolve().parent.parent
DRAFT_URL = "https://printify.com/app/shop/1/products/abc123/edit"


@pytest.fixture
def db_path(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "pod.db"
    monkeypatch.setenv("POD_DB_PATH", str(path))
    monkeypatch.chdir(tmp_path)  # scripts write notify_context.json and images/ here
    for name in ("FAL_KEY", "IMGBB_API_KEY", "PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID"):
        monkeypatch.setenv(name, "1")
    # Switches that used to skip the checks must no longer do anything.
    for name in ("AUTO_APPROVE_PROMPTS", "AUTO_APPROVE_IMAGES", "AUTO_PUBLISH"):
        monkeypatch.setenv(name, "1")
    return path


@pytest.fixture
def conn(db_path):
    c = db.connect(db_path)
    db.run_migrations(c)
    yield c
    c.close()


def _idea(conn, status="unreviewed", text="a barbell at a desk") -> str:
    lid = db.lineage_create(conn, prompt_text=text, category="Gym Flex")
    db.lineage_set_prompt_status(conn, lid, status)
    return lid


def _product(conn, **overrides) -> str:
    """A complete finished product waiting at check 2."""
    lid = _idea(conn, "approved")
    db.lineage_upsert(conn, lid, **{
        "image_url": "https://img/design.png",
        "etsy_title": "Desk Barbell Tee",
        "etsy_description": "A soft tee.",
        "etsy_tags_json": json.dumps(["gym shirt", "office humor"]),
        "price_cents": 2499,
        "cost_cents": 1100,
        "mockup_urls_json": json.dumps(["https://img/mockup.png"]),
        "printify_draft_url": DRAFT_URL,
        **overrides,
    })
    db.lineage_set_draft_status(conn, lid, "drafted")
    return lid


def _status(conn, lid, column):
    return conn.execute(f"SELECT {column} FROM lineage WHERE lineage_id = ?",
                        (lid,)).fetchone()[0]


def _ids(conn, stage):
    return [r["lineage_id"] for r in db.lineage_pending_for_stage(conn, stage)]


def _run(script):
    try:
        runpy.run_path(str(ROOT / "scripts" / script), run_name="__main__")
    except SystemExit as e:
        assert not e.code


# ── check 1 ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,allowed", [
    ("unreviewed", False), ("rejected", False), ("approved", True)])
def test_only_approved_ideas_reach_image_generation(conn, status, allowed):
    lid = _idea(conn, status)
    assert (lid in _ids(conn, "image_gen")) is allowed
    if allowed:
        db.lineage_assert_approved(conn, lid, "image_gen")
    else:
        with pytest.raises(db.ApprovalRequired):
            db.lineage_assert_approved(conn, lid, "image_gen")


def test_script_03_pays_only_for_approved_ideas(conn, monkeypatch):
    approved = _idea(conn, "approved", "approved idea")
    _idea(conn, "unreviewed", "waiting idea")
    _idea(conn, "rejected", "rejected idea")
    paid = []

    def fal_run(model, arguments):
        paid.append(arguments["prompt"])
        return {"images": [{"url": "https://fal/img.png"}]}

    monkeypatch.setitem(sys.modules, "fal_client", SimpleNamespace(run=fal_run))
    response = SimpleNamespace(content=b"png", raise_for_status=lambda: None,
                               json=lambda: {"data": {"url": "https://img/new.png"}})
    monkeypatch.setattr(requests, "get", lambda *a, **k: response)
    monkeypatch.setattr(requests, "post", lambda *a, **k: response)

    _run("03_generate_images.py")
    assert len(paid) == 1 and "approved idea" in paid[0]
    assert _ids(conn, "copy_gen") == [approved]


def test_editing_an_approved_idea_sends_it_back(conn):
    lid = _idea(conn, "approved")
    db.lineage_upsert(conn, lid, generated_image_url="https://fal/old.png")
    db.lineage_upsert(conn, lid, prompt_text="something else")
    assert _status(conn, lid, "prompt_status") == "unreviewed"
    assert _status(conn, lid, "generated_image_url") is None


def test_checks_cannot_be_set_through_upsert(conn):
    lid = _idea(conn)
    for field in ("prompt_status", "publish_status"):
        with pytest.raises(ValueError):
            db.lineage_upsert(conn, lid, **{field: "approved"})


# ── check 2 ───────────────────────────────────────────────────────────────────

def test_script_08_publishes_only_approved_products(conn, monkeypatch):
    monkeypatch.setattr(requests, "get", _no_network)
    calls = []
    monkeypatch.setattr(printify, "publish_product",
                        lambda key, shop, product_id, **k: calls.append(product_id))
    waiting = _product(conn)
    rejected = _product(conn)
    db.lineage_set_publish_status(conn, rejected, "rejected")
    _run("08_publish_etsy.py")
    assert calls == []
    assert _status(conn, waiting, "publish_status") == "unreviewed"

    db.lineage_set_publish_status(conn, waiting, "approved")
    assert _ids(conn, "publish") == [waiting]
    _run("08_publish_etsy.py")
    assert calls == ["abc123"]


def _no_network(*a, **k):
    raise AssertionError("unexpected network call")


@pytest.mark.parametrize("missing", [
    {"image_url": None}, {"mockup_urls_json": None}, {"mockup_urls_json": "[]"},
    {"etsy_title": " "}, {"etsy_title": "x" * 141}, {"etsy_description": None},
    {"etsy_tags_json": None}, {"etsy_tags_json": json.dumps(["t" * 21])},
    {"etsy_tags_json": json.dumps([f"tag{i}" for i in range(14)])},
    {"price_cents": None}, {"price_cents": 0}, {"printify_draft_url": None},
])
def test_incomplete_products_cannot_be_approved(conn, missing):
    lid = _product(conn, **missing)
    with pytest.raises(ValueError):
        db.lineage_set_publish_status(conn, lid, "approved")
    assert _status(conn, lid, "publish_status") == "unreviewed"


def test_product_needs_check_1_too(conn):
    lid = _product(conn)
    db.lineage_set_publish_status(conn, lid, "approved")
    db.lineage_set_prompt_status(conn, lid, "rejected")
    assert _ids(conn, "publish") == []
    with pytest.raises(db.ApprovalRequired):
        db.lineage_assert_approved(conn, lid, "publish")


def test_rejected_design_stops_everywhere(conn):
    lid = _product(conn)
    db.lineage_set_image_status(conn, lid, "rejected")
    for stage in ("copy_gen", "draft_create", "mockup_sync", "publish_review", "publish"):
        assert _ids(conn, stage) == []


@pytest.mark.parametrize("change", [
    {"etsy_title": "New title"}, {"etsy_description": "New"}, {"price_cents": 1},
    {"etsy_tags_json": '["new"]'}, {"image_url": "https://img/other.png"},
    {"mockup_urls_json": '["https://img/other.png"]'},
])
def test_editing_an_approved_product_sends_it_back(conn, change):
    lid = _product(conn)
    db.lineage_set_publish_status(conn, lid, "approved")
    db.lineage_upsert(conn, lid, etsy_title="Desk Barbell Tee")  # same value: no change
    assert _status(conn, lid, "publish_status") == "approved"
    db.lineage_upsert(conn, lid, **change)
    assert _status(conn, lid, "publish_status") == "unreviewed"
    assert _ids(conn, "publish") == []


def test_published_needs_approval_and_is_final(conn):
    lid = _product(conn)
    with pytest.raises(db.ApprovalRequired):
        db.lineage_set_publish_status(conn, lid, "published")
    db.lineage_set_publish_status(conn, lid, "approved")
    db.lineage_set_publish_status(conn, lid, "published")
    with pytest.raises(ValueError):
        db.lineage_set_publish_status(conn, lid, "approved")


def test_check_2_rejections_feed_the_next_research_run(conn):
    lid = _product(conn)
    db.lineage_set_publish_status(conn, lid, "rejected")
    signal = db.load_rejection_signal(conn)
    assert signal["rejected_by_category"][0]["products_rejected"] == 1
    assert signal["recent_rejected_prompts"][0]["rejected_at"] == "product"


def test_state_report_counts_both_checks(conn, monkeypatch, capsys):
    _idea(conn)
    _product(conn)
    monkeypatch.setattr(sys, "argv", ["test_pipeline.py", "state"])
    _run("test_pipeline.py")
    out = capsys.readouterr().out
    assert "1 prompts awaiting approval" in out
    assert "1 finished products awaiting check 2" in out


# ── what check 2 shows ────────────────────────────────────────────────────────

PRODUCT = {
    "id": "abc123",
    "images": [
        {"src": "https://img/back.png", "is_default": False},
        {"src": "https://img/front.png", "is_default": True},
    ],
    "variants": [
        {"id": 1, "price": 2499, "cost": 1000, "is_enabled": True},
        {"id": 2, "price": 2499, "cost": 1250, "is_enabled": True},
        {"id": 3, "price": 9999, "cost": 9999, "is_enabled": False},
    ],
}


def test_product_review_fields():
    fields = printify.product_review_fields(PRODUCT)
    assert json.loads(fields["mockup_urls_json"]) == [
        "https://img/front.png", "https://img/back.png"]
    assert (fields["price_cents"], fields["cost_cents"]) == (2499, 1250)
    assert printify.product_review_fields({"id": "x"}) == {}


def test_script_06_saves_mockups_for_new_and_old_drafts(conn, monkeypatch):
    old = _product(conn, mockup_urls_json=None, price_cents=1999)
    new = _idea(conn, "approved")
    db.lineage_upsert(conn, new, image_url="https://img/d.png", etsy_title="New Tee",
                      etsy_description="Soft.", etsy_tags_json='["gym", "GYM"]')

    image = Image.new("RGBA", (64, 64))
    image.paste((0, 0, 0, 255), (16, 16, 48, 48))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    dark_design = buffer.getvalue()
    created = []

    def reply(body):
        return SimpleNamespace(ok=True, raise_for_status=lambda: None, json=lambda: body)

    def get(url, **k):
        if "variants.json" in url:
            return reply({"variants": [{"id": 1, "title": "Black / S"},
                                       {"id": 2, "title": "White / S"}]})
        if url == "https://img/d.png":
            return SimpleNamespace(raise_for_status=lambda: None, content=dark_design)
        return reply(PRODUCT)

    def post(url, **k):
        assert "publish" not in url
        if "uploads" not in url:
            created.append(k["json"])
        # The create response has no mockups yet, so the script fetches them.
        return reply({"id": "img"} if "uploads" in url else {**PRODUCT, "images": []})

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    _run("06_printify_upload.py")
    # Black art can't be seen on a black shirt, so only white is offered.
    assert [[v["id"] for v in p["variants"]] for p in created] == [[2]]

    rows = {r["lineage_id"]: r for r in db.lineage_pending_for_stage(conn, "publish_review")}
    assert set(rows) == {old, new}
    assert all(db.product_review_problems(r) == [] for r in rows.values())
    assert rows[old]["price_cents"] == 1999  # a price edited in the dashboard stays
    assert json.loads(rows[new]["etsy_tags_json"]) == ["gym"]


# ── dashboard ─────────────────────────────────────────────────────────────────

@pytest.fixture
def dashboard(conn):
    testing = pytest.importorskip("streamlit.testing.v1")

    def open_page(page):
        import streamlit as st
        st.cache_resource.clear()  # each test has its own database
        app = testing.AppTest.from_file(str(ROOT / "scripts" / "approve_app.py"),
                                        default_timeout=30)
        app.query_params["tab"] = page
        app.run()
        assert not app.exception
        return app
    return open_page


def test_dashboard_check_1(conn, dashboard):
    yes, no = _idea(conn), _idea(conn)
    app = dashboard("ideas")
    app.button(key=f"approve_idea_{yes}").click().run()
    app.button(key=f"reject_idea_{no}").click().run()
    assert not app.exception
    assert _status(conn, yes, "prompt_status") == "approved"
    assert _status(conn, no, "prompt_status") == "rejected"

    app.button(key=f"undo_image_gen_{yes}").click().run()
    assert _status(conn, yes, "prompt_status") == "unreviewed"


def test_dashboard_check_1_edit_must_be_saved_first(conn, dashboard):
    lid = _idea(conn)
    app = dashboard("ideas")
    app.text_area[0].set_value("a better idea").run()
    assert app.button(key=f"approve_idea_{lid}").disabled
    app.button(key=f"save_idea_{lid}").click().run()
    assert _status(conn, lid, "prompt_text") == "a better idea"
    assert _status(conn, lid, "prompt_status") == "unreviewed"
    assert not app.button(key=f"approve_idea_{lid}").disabled


def test_dashboard_check_2_edit_then_approve(conn, dashboard, monkeypatch):
    from src.quality.checks import Finding, with_disclosures
    monkeypatch.setenv("ETSY_PRODUCTION_PARTNER_CONFIRMED", "1")
    monkeypatch.setattr("src.quality.service._image_findings",
                        lambda *_: ([Finding("image_file", "pass", "ok")], ""))
    lid = _product(conn)
    app = dashboard("products")
    approve = f"approve_product_{lid}"
    assert app.button(key=approve).disabled  # never checked

    app.button(key=f"checks_{lid}").click().run()
    assert app.button(key=approve).disabled  # no disclosures
    app.button(key=f"disclose_{lid}").click().run()
    assert _status(conn, lid, "etsy_description") == with_disclosures("A soft tee.")
    app.button(key=f"checks_{lid}").click().run()
    assert not app.button(key=approve).disabled

    app.number_input[0].set_value(27.99).run()
    assert app.button(key=approve).disabled
    app.button(key=f"save_product_{lid}").click().run()
    assert _status(conn, lid, "price_cents") == 2799
    app.button(key=approve).click().run()
    assert not app.exception
    assert _ids(conn, "publish") == [lid]


def test_dashboard_check_2_blocks_incomplete_products(conn, dashboard):
    lid = _product(conn, mockup_urls_json=None)
    app = dashboard("products")
    assert app.button(key=f"approve_product_{lid}").disabled
    app.button(key=f"reject_product_{lid}").click().run()
    assert _status(conn, lid, "publish_status") == "rejected"


def test_dashboard_has_no_bulk_approval(conn, dashboard):
    for _ in range(2):
        _idea(conn)
        _product(conn)
    for page in ("ideas", "products", "listings", "stats"):
        assert not [b.label for b in dashboard(page).button if "all" in b.label.lower().split()]
