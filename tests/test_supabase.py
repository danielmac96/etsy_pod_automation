"""The Supabase database: who may approve, what Claude may submit, and the move from pod.db.

Runs against a real Postgres (see conftest.py).
"""
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from src import db, publishing, quality

psycopg = pytest.importorskip("psycopg")

ROOT = Path(__file__).resolve().parent.parent
DAN = "11111111-1111-1111-1111-111111111111"
STRANGER = "22222222-2222-2222-2222-222222222222"
Refused = psycopg.Error

IDEA = {
    "headline": "SAME FOCUS", "theme": "Desk lifters", "category": "Corporate Grind",
    "visual_concept": "Two stacked words", "target_buyer": "Lifters with desk jobs",
    "why_different": "No drawing, just type", "design_prompt": "Bold text 'SAME FOCUS'",
}
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="5" height="5"/></svg>'


class World:
    def __init__(self, shop):
        self.shop = shop
        self.pipeline = db.connect(shop.pipeline_url)
        self.admin = psycopg.connect(shop.admin_url, autocommit=True)
        self.admin.execute("insert into auth.users values (%s), (%s)", (DAN, STRANGER))
        self.admin.execute("insert into private.approvers (user_id) values (%s)", (DAN,))
        self.key = self.admin.execute("select private.new_claude_key()").fetchone()[0]

    @contextmanager
    def web(self, role, user=None, key=None):
        """One web API request, the way Supabase runs it."""
        with self.admin.transaction():
            claims = json.dumps({"sub": user, "role": role}) if user else ""
            headers = json.dumps({"x-shop-key": key} if key else {})
            self.admin.execute("select set_config('request.jwt.claims', %s, true), "
                               "set_config('request.headers', %s, true)", (claims, headers))
            self.admin.execute(f"set local role {role}")
            yield self.admin

    def as_dan(self, sql, *params):
        with self.web("authenticated", DAN) as c:
            return c.execute(sql, params)

    def as_claude(self, function, *params, key=None):
        with self.web("anon", key=key or self.key) as c:
            marks = ", ".join(["%s"] * len(params))
            return c.execute(f"select public.{function}({marks})", params).fetchone()[0]

    def decide(self, lid, column, value):
        return self.as_dan(f"update lineage set {column} = %s where lineage_id = %s "
                           "and revision = %s", value, lid, self.row(lid)["revision"]).rowcount

    def row(self, lid):
        return db.lineage_get(self.pipeline, lid)

    def product(self):
        """A product waiting at check 2 with passing checks."""
        lid = db.lineage_create(self.pipeline, prompt_text="a 'JOKE' shirt")
        self.decide(lid, "prompt_status", "approved")
        db.lineage_upsert(
            self.pipeline, lid, image_url="https://img/1.png", draft_status="drafted",
            printify_draft_url="https://printify.com/app/shop/1/products/abc/edit",
            etsy_title="Lifter’s Tee", etsy_description="Nice. Made with AI.",
            etsy_tags_json=json.dumps(["gym", "café"]), price_cents=2499,
            mockup_urls_json='["https://img/m.png"]')
        self.pass_checks(lid)
        return lid

    def pass_checks(self, lid, severity="pass"):
        db.replace_product_checks(self.pipeline, lid, quality.service.content_hash(self.row(lid)),
                                  [("title", severity, "Title check.")])


@pytest.fixture
def w(shop):
    world = World(shop)
    yield world
    world.pipeline.close()
    world.admin.close()


# ── who may approve ───────────────────────────────────────────────────────────

def test_owner_decides_both_checks(w):
    lid = w.product()
    assert w.decide(lid, "publish_status", "approved") == 1
    assert [r["lineage_id"] for r in db.lineage_pending_for_stage(w.pipeline, "publish")] == [lid]


@pytest.mark.parametrize("column", ["prompt_status", "publish_status"])
@pytest.mark.parametrize("value", ["approved", "rejected"])
def test_pipeline_cannot_decide(w, column, value):
    lid = w.product()
    if column == "prompt_status":
        lid = db.lineage_create(w.pipeline, prompt_text="new")
    with pytest.raises(Refused, match="only the shop owner"):
        w.pipeline.execute(f"UPDATE lineage SET {column} = ? WHERE lineage_id = ?", (value, lid))


def test_pipeline_cannot_get_around_the_guard(w):
    lid = w.product()
    attempts = [
        "insert into lineage (lineage_id, prompt_status) values ('x', 'approved')",
        "insert into lineage (lineage_id, publish_status) values ('x', 'approved')",
        "alter table lineage disable trigger guard_lineage",
        "set session_replication_role = replica",
        "set role authenticated",
        "delete from lineage",
        "select private.new_claude_key()",
        f"insert into private.approvers (user_id) values ('{STRANGER}')",
        "update lineage set publish_status = 'published', etsy_listing_url = 'https://etsy/1'",
    ]
    for sql in attempts:
        with pytest.raises(Refused):
            w.pipeline.execute(sql)
    # Pretending to be Dan in the session settings does not help either.
    w.pipeline.execute("select set_config('request.jwt.claims', ?, false)",
                       (json.dumps({"sub": DAN}),))
    with pytest.raises(Refused, match="only the shop owner"):
        db.lineage_set_publish_status(w.pipeline, lid, "approved")


def test_database_owner_cannot_approve_by_accident(w):
    lid = w.product()
    with pytest.raises(Refused, match="only the shop owner"):
        w.admin.execute("update lineage set publish_status = 'approved' where lineage_id = %s", (lid,))


def test_other_signed_in_users_see_and_change_nothing(w):
    lid = w.product()
    with w.web("authenticated", STRANGER) as c:
        assert c.execute("select * from lineage").fetchall() == []
        assert c.execute("update lineage set publish_status = 'approved'").rowcount == 0
    assert w.row(lid)["publish_status"] == "unreviewed"


@pytest.mark.parametrize("role", ["anon", "service_role"])
def test_web_roles_have_no_table_access(w, role):
    tables = [r[0] for r in w.admin.execute(
        "select schemaname || '.' || tablename from pg_tables where schemaname in ('public','private')")]
    assert len(tables) == 13
    for table in tables:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), w.web(role) as c:
            c.execute(f"select * from {table}")
    for call in ("review_problems(null)", "claude_work()"):
        if role == "anon" and call == "claude_work()":
            continue
        with pytest.raises(psycopg.errors.InsufficientPrivilege), w.web(role) as c:
            c.execute(f"select public.{call}")


def test_owner_can_only_edit_reviewed_fields(w):
    w.product()
    for change in ("draft_status = 'published'", "image_url = 'https://x'", "revision = 1"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            w.as_dan(f"update lineage set {change}")


# ── what an approval covers ───────────────────────────────────────────────────

def test_approval_of_an_older_version_is_ignored(w):
    lid = w.product()
    seen = w.row(lid)["revision"]
    db.lineage_upsert(w.pipeline, lid, etsy_title="Changed meanwhile")
    w.pass_checks(lid)
    changed = w.as_dan("update lineage set publish_status = 'approved' "
                       "where lineage_id = %s and revision = %s", lid, seen)
    assert changed.rowcount == 0


def test_an_edit_withdraws_approval_and_old_check_results(w):
    lid = w.product()
    w.decide(lid, "publish_status", "approved")
    w.as_dan("update lineage set price_cents = 2999 where lineage_id = %s", lid)
    assert w.row(lid)["publish_status"] == "unreviewed"
    assert not quality.publish_blockers(w.pipeline, lid)  # price is not part of the checks
    w.as_dan("update lineage set etsy_title = 'New' where lineage_id = %s", lid)
    assert quality.publish_blockers(w.pipeline, lid)
    with pytest.raises(Refused, match="checks have not run"):
        w.decide(lid, "publish_status", "approved")


def test_a_direct_change_cannot_keep_the_approval(w):
    lid = w.product()
    w.decide(lid, "publish_status", "approved")
    w.pipeline.execute("UPDATE lineage SET image_url = 'https://img/other.png', "
                       "publish_status = 'published', etsy_listing_url = 'https://etsy/1' "
                       "WHERE lineage_id = ?", (lid,))
    assert w.row(lid)["publish_status"] == "unreviewed"


def test_new_prompt_goes_back_to_check_1(w):
    lid = db.lineage_create(w.pipeline, prompt_text="one")
    w.decide(lid, "prompt_status", "approved")
    w.pipeline.execute("UPDATE lineage SET prompt_text = 'two' WHERE lineage_id = ?", (lid,))
    assert w.row(lid)["prompt_status"] == "unreviewed"


def test_incomplete_or_failing_products_cannot_be_approved(w):
    lid = w.product()
    w.pass_checks(lid, "fail")
    with pytest.raises(Refused, match="Title check"):
        w.decide(lid, "publish_status", "approved")
    w.pass_checks(lid, "warn")
    w.pipeline.execute("UPDATE lineage SET mockup_urls_json = '[]' WHERE lineage_id = ?", (lid,))
    with pytest.raises(Refused, match="mockups are missing"):
        w.decide(lid, "publish_status", "approved")


def test_database_and_python_agree_on_what_is_missing(w):
    ready = w.product()
    bare = db.lineage_create(w.pipeline, prompt_text="x")
    bad = db.lineage_create(w.pipeline, prompt_text="x")
    db.lineage_upsert(w.pipeline, bad, etsy_title="t" * 141, price_cents=0,
                      etsy_tags_json=json.dumps(["x" * 21] + ["ok"] * 13))
    for lid in (ready, bare, bad):
        with w.web("authenticated", DAN) as c:
            found = c.execute("select l.review_problems from lineage l where lineage_id = %s",
                              (lid,)).fetchone()[0]
        expected = db.product_review_problems(w.row(lid)) + quality.publish_blockers(w.pipeline, lid)
        assert found == expected


def test_published_is_final_and_recorded_by_the_pipeline(w):
    lid = w.product()
    w.decide(lid, "publish_status", "approved")
    publishing.record_live(w.pipeline, lid, "https://www.etsy.com/listing/1")
    assert w.row(lid)["publish_status"] == "published"
    for sql in ("publish_status = 'rejected'", "etsy_title = 'x'"):
        with pytest.raises(Refused, match="already published"):
            w.as_dan(f"update lineage set {sql} where lineage_id = %s", lid)


def test_only_one_publisher_can_claim_a_product(w):
    lid = w.product()
    w.decide(lid, "publish_status", "approved")
    row = db.lineage_assert_approved(w.pipeline, lid, "publish")
    other = db.connect(w.shop.pipeline_url)
    assert publishing._claim(w.pipeline, row, "abc") is True
    assert publishing._claim(other, row, "abc") is False
    other.close()


def test_claim_waits_for_a_withdrawal_in_progress(w):
    lid = w.product()
    w.decide(lid, "publish_status", "approved")
    row = db.lineage_assert_approved(w.pipeline, lid, "publish")
    w.pipeline.execute("SET lock_timeout = '200ms'")
    with w.web("authenticated", DAN) as c:
        c.execute("update lineage set publish_status = 'unreviewed'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            publishing._claim(w.pipeline, row, "abc")
    with pytest.raises(db.ApprovalRequired):
        publishing._claim(w.pipeline, row, "abc")


def test_owner_can_allow_a_stuck_listing_another_try(w):
    lid = w.product()
    w.pipeline.execute("INSERT INTO etsy_publish_jobs(lineage_id, product_id, state, updated_at) "
                       "VALUES (?, 'abc', 'needs_attention', ?)", (lid, db._now()))
    with pytest.raises(Refused):
        w.as_dan("update etsy_publish_jobs set state = 'live'")
    assert w.as_dan("update etsy_publish_jobs set state = 'failed', attempts = 0, "
                    "sent_at = null").rowcount == 1
    assert w.as_dan("update etsy_publish_jobs set state = 'failed'").rowcount == 0


# ── what scheduled Claude work may do ─────────────────────────────────────────

def submit(w, *ideas):
    return w.as_claude("claude_submit_ideas", json.dumps(ideas or [IDEA]))


def test_claude_takes_an_idea_to_listing_text(w):
    lid = submit(w)["created"][0]["lineage_id"]
    assert w.row(lid)["prompt_status"] == "unreviewed"
    assert db.lineage_research_context(w.pipeline, lid)["target_buyer"] == IDEA["target_buyer"]
    assert w.as_claude("claude_work")["needs_design"] == []

    w.decide(lid, "prompt_status", "approved")
    assert w.as_claude("claude_work")["needs_design"][0]["headline"] == "SAME FOCUS"
    w.as_claude("claude_submit_design", lid, SVG)
    assert w.as_claude("claude_work")["needs_design"] == []
    assert w.pipeline.execute("SELECT svg FROM designs").fetchone()["svg"] == SVG

    db.lineage_upsert(w.pipeline, lid, image_url="https://img/1.png")
    assert w.as_claude("claude_work")["needs_copy"][0]["lineage_id"] == lid
    w.as_claude("claude_submit_copy", lid, "Title", "Description", ["gym", "café"])
    row = w.row(lid)
    assert json.loads(row["etsy_tags_json"]) == ["gym", "café"]
    assert (row["prompt_status"], row["publish_status"]) == ("approved", "unreviewed")


@pytest.mark.parametrize("key", [None, "shop_wrong"])
def test_claude_functions_need_the_key(w, key):
    calls = [("claude_work", ()), ("claude_submit_ideas", ("[]",)),
             ("claude_submit_design", ("x", SVG)), ("claude_submit_copy", ("x", "t", "d", ["a"]))]
    for name, params in calls:
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="x-shop-key"):
            with w.web("anon", key=key) as c:
                c.execute(f"select public.{name}({', '.join(['%s'] * len(params))})", params)


def test_a_new_key_replaces_the_old_one(w):
    w.admin.execute("select private.new_claude_key()")
    with pytest.raises(Refused, match="x-shop-key"):
        w.as_claude("claude_work")


def test_claude_cannot_work_on_unapproved_ideas(w):
    lid = submit(w)["created"][0]["lineage_id"]
    with pytest.raises(Refused, match="not waiting for a design"):
        w.as_claude("claude_submit_design", lid, SVG)
    with pytest.raises(Refused, match="not waiting for listing text"):
        w.as_claude("claude_submit_copy", lid, "t", "d", ["a"])


def test_claude_cannot_rewrite_a_finished_product(w):
    lid = w.product()
    w.decide(lid, "publish_status", "approved")
    with pytest.raises(Refused):
        w.as_claude("claude_submit_design", lid, SVG)
    with pytest.raises(Refused):
        w.as_claude("claude_submit_copy", lid, "t", "d", ["a"])
    assert w.row(lid)["publish_status"] == "approved"


def test_sending_the_same_ideas_twice_adds_them_once(w):
    submit(w)
    assert submit(w, IDEA | {"headline": "same focus"}) == {"created": [], "skipped": ["same focus"]}
    assert w.pipeline.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0] == 1


def test_bad_or_too_many_ideas_save_nothing(w):
    with pytest.raises(Refused, match="target_buyer is missing"):
        submit(w, IDEA, IDEA | {"headline": "B", "target_buyer": " "})
    with pytest.raises(Refused, match="1 to 20"):
        submit(w, *[IDEA] * 21)
    for batch in range(3):
        submit(w, *[IDEA | {"headline": f"{batch}-{i}"} for i in range(20)])
    with pytest.raises(Refused, match="already waiting"):
        submit(w, IDEA)
    assert w.pipeline.execute("SELECT COUNT(*) FROM lineage").fetchone()[0] == 60


def test_claude_work_holds_no_etsy_numbers(w):
    lid = w.product()
    db.record_stats(w.pipeline, lid, 98765, 43210)
    text = json.dumps(w.as_claude("claude_work"))
    assert "98765" not in text and "43210" not in text and "favorite" not in text


@pytest.mark.parametrize("bad", [
    "not svg", "<svg>", "<svg><script>x</script></svg>", '<svg onload="x()"></svg>',
    '<svg><image href="https://evil/x.png"/></svg>', '<svg><style>@import "x";</style></svg>',
    '<svg><rect fill="url(http://evil)"/></svg>', '<!DOCTYPE svg><svg></svg>',
    '<svg><image xlink:href="data:image/svg+xml;base64,AA"/></svg>',
])
def test_unsafe_drawings_are_refused(w, bad):
    lid = submit(w)["created"][0]["lineage_id"]
    w.decide(lid, "prompt_status", "approved")
    with pytest.raises(Refused):
        w.as_claude("claude_submit_design", lid, bad)


def test_drawings_may_use_their_own_parts(w):
    lid = submit(w)["created"][0]["lineage_id"]
    w.decide(lid, "prompt_status", "approved")
    ok = ('<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"><defs><path id="a"/></defs>'
          '<use href="#a" fill="url(#g)"/><text>Turn on = off</text></svg>\n')
    w.as_claude("claude_submit_design", lid, ok)


# ── moving pod.db ─────────────────────────────────────────────────────────────

def test_copy_keeps_every_row_and_decision(shop, tmp_path):
    import shutil
    old = tmp_path / "pod.db"
    shutil.copy(ROOT / "pod.db", old)
    source = db.connect(old)
    before = old.read_bytes()
    sql = subprocess.run([sys.executable, str(ROOT / "scripts" / "copy_to_supabase.py"), str(old)],
                         capture_output=True, text=True, check=True).stdout
    assert old.read_bytes() == before
    with psycopg.connect(shop.admin_url, autocommit=True) as admin:
        admin.execute(sql)
        with pytest.raises(Refused, match="already holds designs"):
            admin.execute(sql)
    target = db.connect(shop.pipeline_url)
    for table, key in [("research_runs", "run_id"), ("themes", "theme_id"),
                       ("etsy_probes", "probe_id"), ("lineage", "lineage_id")]:
        a = [dict(r) for r in source.execute(f"SELECT * FROM {table} ORDER BY {key}")]
        b = {r[key]: dict(r) for r in target.execute(f"SELECT * FROM {table}")}
        assert len(a) == len(b) > 0
        for row in a:
            assert row == {k: b[row[key]][k] for k in row}
    lid = target.execute("SELECT lineage_id FROM lineage LIMIT 1").fetchone()[0]
    with pytest.raises(Refused):  # the guard is back on
        target.execute("UPDATE lineage SET publish_status = 'approved' WHERE lineage_id = ?", (lid,))
    source.close()
    target.close()


# ── the login address stays private ───────────────────────────────────────────

def test_the_address_is_never_shown():
    url = "postgresql://pod_pipeline:hunter2@host/db"
    assert "hunter2" not in db.describe_path(url)
    with pytest.raises(ValueError) as e:
        db.connect("postgresql://pod_pipeline:hunter2@host:bad port/db")
    assert "hunter2" not in str(e.value)
