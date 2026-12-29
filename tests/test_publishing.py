"""Publishing to Etsy through Printify, against a fake Printify. No network."""
from __future__ import annotations

import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import pytest
import requests

from src import db, printify, publishing
from src.quality.service import content_hash

SHOP = "123"
TAGS = ["gym shirt", "office humor"]


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.body = {} if body is None else body
        self.text = json.dumps(self.body)
        self.headers = headers or {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)


class FakePrintify:
    """Stands in for requests.Session and keeps product state like Printify."""

    def __init__(self):
        self.products = {}
        self.channel = "etsy"
        self.publish_calls = []
        self.updates = []
        self.on_publish = "live"  # live | locked | dropped, or a list of responses
        self.ignore_updates = False

    def add(self, pid, **over):
        self.products[pid] = {
            "id": pid, "title": "Test Tee", "description": "A great shirt.",
            "tags": TAGS + ["T-shirts"], "is_locked": False, "external": None,
            "variants": [{"id": 1, "price": 2499, "is_enabled": True},
                         {"id": 2, "price": 999, "is_enabled": False}], **over}

    def request(self, method, url, headers=None, json=None, timeout=None):
        path = url.removeprefix(printify.API_BASE)
        if path == "/shops.json":
            return FakeResponse(body=[{"id": int(SHOP), "sales_channel": self.channel}])
        pid = path.split("/products/")[1].split("/")[0].removesuffix(".json")
        p = self.products.get(pid)
        if p is None:
            return FakeResponse(404, {"error": "not found"})
        if method == "PUT":
            self.updates.append((pid, json))
            if not self.ignore_updates:
                p.update(json)
        if method == "POST":
            assert path.endswith("/publish.json")
            self.publish_calls.append(pid)
            action = self.on_publish
            if isinstance(action, list):
                action = action.pop(0)
            if isinstance(action, Exception):
                raise action
            if isinstance(action, FakeResponse):
                return action
            if action == "live":
                self.go_live(pid)
            elif action == "locked":
                p["is_locked"] = True
            return FakeResponse()
        return FakeResponse(body=dict(p))

    def go_live(self, pid, listing=987654321):
        self.products[pid].update(is_locked=False, external={
            "id": str(listing), "handle": f"https://www.etsy.com/listing/{listing}/test-tee"})


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "test.db")
    db.run_migrations(c)
    yield c
    c.close()


@pytest.fixture
def fake():
    return FakePrintify()


@pytest.fixture
def client(fake):
    return printify.Client("key", SHOP, session=fake, sleep=lambda s: None)


def add_product(conn, fake, pid="abc123", status="approved", **printify_over):
    fake.add(pid, **printify_over)
    lid = db.lineage_create(conn, prompt_text="p", category="Gym Flex")
    db.lineage_upsert(
        conn, lid, image_url="https://i.ibb.co/x/img.png", etsy_title="Test Tee",
        etsy_description="A great shirt.", etsy_tags_json=json.dumps(TAGS),
        price_cents=2499, mockup_urls_json=json.dumps(["https://images.printify.com/m.jpg"]),
        printify_draft_url=f"https://printify.com/app/shop/{SHOP}/products/{pid}/edit")
    db.lineage_set_prompt_status(conn, lid, "approved")
    db.lineage_set_image_status(conn, lid, "approved")
    db.lineage_set_draft_status(conn, lid, "drafted")
    set_check(conn, lid, "pass", "ok")
    if status != "unreviewed":
        db.lineage_set_publish_status(conn, lid, status)
    return lid


def set_check(conn, lid, severity, message):
    db.replace_product_checks(conn, lid, content_hash(db.lineage_get(conn, lid)),
                              [("title", severity, message)])


def lineage(conn, lid):
    return conn.execute("SELECT * FROM lineage WHERE lineage_id = ?", (lid,)).fetchone()


def state(conn, lid):
    job = publishing.job_for(conn, lid)
    return job and job["state"]


def age_job(conn, lid, by=timedelta(days=1)):
    conn.execute("UPDATE etsy_publish_jobs SET sent_at = ? WHERE lineage_id = ?",
                 ((publishing._now() - by).isoformat(), lid))
    conn.commit()


def test_approved_product_goes_live_with_url(conn, fake, client):
    lid = add_product(conn, fake)
    result = publishing.run(conn, client)
    row = lineage(conn, lid)
    assert row["etsy_listing_url"] == "https://www.etsy.com/listing/987654321"
    assert (row["publish_status"], row["draft_status"]) == ("published", "published")
    assert state(conn, lid) == "live"
    assert len(result.live) == 1 and not result.problems


@pytest.mark.parametrize("status", ["unreviewed", "rejected"])
def test_unapproved_product_is_never_sent(conn, fake, client, status):
    add_product(conn, fake, status=status)
    publishing.run(conn, client)
    assert fake.publish_calls == [] and fake.updates == []


def test_draft_from_rejected_image_is_never_sent(conn, fake, client):
    lid = add_product(conn, fake)
    db.lineage_set_image_status(conn, lid, "rejected")
    publishing.run(conn, client)
    assert fake.publish_calls == []


def test_approval_withdrawn_mid_run_stops_publish(conn, fake, client):
    lid = add_product(conn, fake)
    row = lineage(conn, lid)
    db.lineage_set_publish_status(conn, lid, "rejected")
    outcome, _ = publishing._publish_one(conn, client, row)
    assert outcome == "blocked"
    assert fake.publish_calls == [] and state(conn, lid) is None


def test_running_again_does_not_publish_twice(conn, fake, client):
    lid = add_product(conn, fake)
    publishing.run(conn, client)
    publishing.run(conn, client)
    assert fake.publish_calls == ["abc123"]
    assert state(conn, lid) == "live"


def test_product_already_on_etsy_is_linked_not_republished(conn, fake, client):
    # e.g. pod.db was never saved after the first publish
    lid = add_product(conn, fake)
    fake.go_live("abc123")
    publishing.run(conn, client)
    assert fake.publish_calls == []
    assert lineage(conn, lid)["etsy_listing_url"]


def test_product_already_publishing_is_followed_not_resent(conn, fake, client):
    lid = add_product(conn, fake, is_locked=True)
    result = publishing.run(conn, client)
    assert fake.publish_calls == [] and len(result.waiting) == 1
    fake.go_live("abc123")
    publishing.run(conn, client, send=False)
    assert state(conn, lid) == "live"


@pytest.mark.parametrize("lost", [requests.ReadTimeout(), requests.ConnectionError(),
                                  FakeResponse(502, {"error": "bad gateway"})])
def test_unclear_reply_is_never_resent(conn, fake, client, lost):
    lid = add_product(conn, fake)
    fake.on_publish = [lost]
    publishing.run(conn, client)
    publishing.run(conn, client)
    assert fake.publish_calls == ["abc123"] and state(conn, lid) == "sent"

    age_job(conn, lid)
    result = publishing.run(conn, client)
    assert state(conn, lid) == "needs_attention"
    assert "Check Printify" in result.problems[0]["message"]
    assert fake.publish_calls == ["abc123"]

    # A listing that turns up late still resolves it.
    fake.go_live("abc123")
    publishing.run(conn, client, send=False)
    assert state(conn, lid) == "live"


def test_person_can_release_a_stuck_product(conn, fake, client):
    lid = add_product(conn, fake)
    fake.on_publish = ["dropped", "live"]
    publishing.run(conn, client)
    assert not publishing.reset_for_retry(conn, lid)  # still being followed
    age_job(conn, lid)
    publishing.run(conn, client)
    assert publishing.reset_for_retry(conn, lid)
    publishing.run(conn, client)
    assert state(conn, lid) == "live" and len(fake.publish_calls) == 2


def test_connection_never_made_is_retried_next_run(conn, fake, client):
    lid = add_product(conn, fake)
    fake.on_publish = [requests.ConnectTimeout(), "live"]
    publishing.run(conn, client)
    assert state(conn, lid) == "failed"
    publishing.run(conn, client)
    assert state(conn, lid) == "live"


def test_repeated_failures_stop_for_attention(conn, fake, client):
    lid = add_product(conn, fake)
    fake.on_publish = [requests.ConnectTimeout() for _ in range(9)]
    for _ in range(8):
        publishing.run(conn, client)
    assert state(conn, lid) == "needs_attention"
    assert len(fake.publish_calls) == publishing.MAX_ATTEMPTS


def test_refused_publish_needs_attention(conn, fake, client):
    lid = add_product(conn, fake)
    fake.on_publish = [FakeResponse(400, {"error": "bad title"})]
    result = publishing.run(conn, client)
    assert state(conn, lid) == "needs_attention"
    assert "bad title" in result.problems[0]["message"]
    assert lineage(conn, lid)["publish_status"] == "approved"


def test_rate_limit_is_retried_then_stops_the_run(conn, fake, client):
    first = add_product(conn, fake, "aaa111")
    add_product(conn, fake, "bbb222")
    fake.on_publish = [FakeResponse(429) for _ in range(3)]
    result = publishing.run(conn, client)
    assert "rate limit" in result.stopped
    assert fake.publish_calls == ["aaa111"] * 3 and state(conn, first) == "failed"
    fake.on_publish = "live"
    assert len(publishing.run(conn, client).live) == 2


def test_rejected_key_stops_the_run(conn, fake, client):
    add_product(conn, fake, "aaa111")
    add_product(conn, fake, "bbb222")
    fake.on_publish = [FakeResponse(401)]
    assert "API key" in publishing.run(conn, client).stopped
    assert fake.publish_calls == ["aaa111"]


def test_one_failure_does_not_stop_the_others(conn, fake, client):
    add_product(conn, fake, "aaa111")
    add_product(conn, fake, "bbb222")
    del fake.products["aaa111"]
    result = publishing.run(conn, client)
    assert len(result.live) == 1 and len(result.problems) == 1


def test_shop_not_connected_to_etsy_stops_the_run(conn, fake, client):
    add_product(conn, fake)
    fake.channel = "disconnected"
    assert "not connected to Etsy" in publishing.run(conn, client).stopped
    assert fake.publish_calls == []


def test_approved_copy_and_price_are_sent_first(conn, fake, client):
    add_product(conn, fake, title="Old", description="Old", tags=[],
                variants=[{"id": 1, "price": 100, "is_enabled": True},
                          {"id": 2, "price": 999, "is_enabled": False}])
    publishing.run(conn, client)
    _, sent = fake.updates[0]
    assert (sent["title"], sent["description"], sent["tags"]) == ("Test Tee", "A great shirt.", TAGS)
    assert sent["variants"] == [{"id": 1, "is_enabled": True, "price": 2499},
                                {"id": 2, "is_enabled": False, "price": 999}]
    assert fake.publish_calls == ["abc123"]


def test_unsaved_copy_blocks_publish(conn, fake, client):
    lid = add_product(conn, fake, title="Old")
    fake.ignore_updates = True
    result = publishing.run(conn, client)
    assert fake.publish_calls == [] and state(conn, lid) == "failed"
    assert "title" in result.problems[0]["message"]


def test_failed_check_stops_publish(conn, fake, client):
    lid = add_product(conn, fake, title="Old")
    set_check(conn, lid, "fail", "trademark in title")
    result = publishing.run(conn, client)
    assert fake.publish_calls == [] and fake.updates == [] and state(conn, lid) is None
    assert result.problems[0]["message"] == "trademark in title"


def test_unchecked_product_is_not_published(conn, fake, client):
    lid = add_product(conn, fake)
    db.replace_product_checks(conn, lid, "older version", [("title", "pass", "ok")])
    result = publishing.run(conn, client)
    assert fake.publish_calls == [] and "have not run" in result.problems[0]["message"]


def test_two_designs_cannot_publish_the_same_printify_product(conn, fake, client):
    add_product(conn, fake)
    add_product(conn, fake)
    publishing.run(conn, client)
    assert fake.publish_calls == ["abc123"]


@pytest.mark.parametrize("external,url", [
    ({"id": "55", "handle": "https://www.etsy.com/listing/66/x"}, "https://www.etsy.com/listing/66"),
    ({"id": "55", "handle": "https://www.etsy.com/uk/listing/66"}, "https://www.etsy.com/listing/66"),
    ({"id": "55", "handle": ""}, "https://www.etsy.com/listing/55"),
    ({"id": "A1b", "handle": "/path"}, None),
])
def test_etsy_url(external, url):
    assert printify.etsy_url(external) == url
    assert printify.external_of({"external": [external]}) == external


def test_script_writes_notification(conn, fake, tmp_path, monkeypatch):
    add_product(conn, fake)
    spec = importlib.util.spec_from_file_location(
        "publish_script", Path(__file__).parent.parent / "scripts" / "08_publish_etsy.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    real = printify.Client
    monkeypatch.setattr(printify, "Client",
                        lambda k, s: real(k, s, session=fake, sleep=lambda x: None))
    monkeypatch.setenv("PRINTIFY_API_KEY", "key")
    monkeypatch.setenv("PRINTIFY_SHOP_ID", SHOP)
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.chdir(tmp_path)
    script.main([])
    ctx = json.loads((tmp_path / "notify_context.json").read_text())
    assert ctx["count"] == 1 and "etsy.com/listing/987654321" in ctx["detail"]


def test_dashboard_offers_retry_for_stuck_product(conn, fake, client, tmp_path, monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st
    lid = add_product(conn, fake)
    fake.on_publish = "dropped"
    publishing.run(conn, client)
    age_job(conn, lid)
    publishing.run(conn, client, send=False)
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "test.db"))
    st.cache_resource.clear()
    app = testing.AppTest.from_file(
        str(Path(__file__).parent.parent / "scripts" / "approve_app.py"), default_timeout=30)
    app.query_params["tab"] = "listings"
    app.run()
    assert not app.exception
    app.button(key=f"retry_{lid}").click().run()
    assert not app.exception
    assert state(conn, lid) == "failed"
