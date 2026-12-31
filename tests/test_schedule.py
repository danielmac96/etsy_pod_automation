"""The schedule, order tracking and the daily check. No network."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import time as clock
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import setup_schedule
from src import daily_check, db, orders, printify, publishing, schedule
from tests.test_publishing import FakePrintify, FakeResponse, add_product, set_check

ROOT = Path(__file__).resolve().parent.parent
NOON = datetime(2026, 12, 30, 12).astimezone()
KEYS = ("PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID", "ETSY_API_KEY")


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("POD_SCHEDULE_PUBLISHING", raising=False)
    for key in KEYS:
        monkeypatch.setenv(key, "1")
    c = db.connect(tmp_path / "test.db")
    db.run_migrations(c)
    yield c
    c.close()


@pytest.fixture
def scripts():
    """Stands in for running scripts. `broken` names the ones that fail."""
    class Scripts:
        def __init__(self):
            self.ran, self.broken = [], set()

        def __call__(self, step):
            self.ran.append(" ".join(step))
            return step[0] not in self.broken, f"{step[0]} says hello"
    return Scripts()


def ran_at(conn, job, when, ok=1):
    conn.execute("INSERT INTO job_runs(job, started_at, finished_at, ok, message) "
                 "VALUES (?, ?, ?, ?, 'x')", (job, when.astimezone(timezone.utc).isoformat(),
                                              when.isoformat(), ok))
    conn.commit()


def due(conn, name, now=NOON):
    return schedule.is_due(conn, schedule.BY_NAME[name], now)


# ── when ──────────────────────────────────────────────────────────────────────

def test_hourly_job(conn):
    assert due(conn, "products")
    ran_at(conn, "products", NOON - timedelta(minutes=20))
    assert not due(conn, "products")
    assert due(conn, "products", NOON + timedelta(minutes=38))


def test_daily_job_waits_for_its_time_and_catches_up_once(conn):
    ran_at(conn, "publish", NOON.replace(hour=17) - timedelta(days=1))
    assert not due(conn, "publish")
    assert due(conn, "publish", NOON.replace(hour=17, minute=5))
    late = NOON + timedelta(days=3)          # the computer was off for days
    assert due(conn, "publish", late)
    ran_at(conn, "publish", late)
    assert not due(conn, "publish", late + timedelta(hours=1))


def test_failed_daily_job_is_tried_three_times(conn):
    for hour in (6, 7):
        ran_at(conn, "stats", NOON.replace(hour=hour), ok=0)
        assert due(conn, "stats")
    ran_at(conn, "stats", NOON.replace(hour=8), ok=0)
    assert not due(conn, "stats")
    assert due(conn, "stats", NOON.replace(hour=6, minute=5) + timedelta(days=1))


def test_hourly_job_that_keeps_failing_slows_down(conn):
    for hour in (8, 9, 10):
        ran_at(conn, "products", NOON.replace(hour=hour), ok=0)
    assert not due(conn, "products")
    assert due(conn, "products", NOON + timedelta(hours=22))


# ── what ──────────────────────────────────────────────────────────────────────

def test_nothing_waiting_runs_only_orders_and_the_check(conn, scripts):
    assert list(schedule.tick(conn, run=scripts)) == ["orders", "check"]
    assert schedule.last_seen(conn)


def test_publishing_is_off_until_switched_on(conn, scripts, monkeypatch):
    add_product(conn, FakePrintify())
    schedule.tick(conn, run=scripts)
    assert not any("08_publish" in s for s in scripts.ran)
    monkeypatch.setenv("POD_SCHEDULE_PUBLISHING", "1")
    schedule.tick(conn, run=scripts)
    assert "08_publish_etsy.py" in scripts.ran


@pytest.mark.parametrize("status", ["unreviewed", "rejected"])
def test_unapproved_products_never_start_publishing(conn, scripts, monkeypatch, status):
    monkeypatch.setenv("POD_SCHEDULE_PUBLISHING", "1")
    add_product(conn, FakePrintify(), status=status)
    schedule.tick(conn, run=scripts)
    assert not any("08_publish" in s for s in scripts.ran)


def test_approval_after_publishing_time_waits_for_the_next_day(conn, scripts, monkeypatch):
    monkeypatch.setenv("POD_SCHEDULE_PUBLISHING", "1")
    schedule.tick(conn, run=scripts)
    add_product(conn, FakePrintify())
    now = datetime.now(timezone.utc)
    assert not due(conn, "publish", now)
    assert due(conn, "publish", now + timedelta(days=1))


def test_every_step_runs_and_a_failure_is_recorded(conn, scripts):
    scripts.broken = {"03_print_files.py"}
    ok, _ = schedule.run_job(conn, schedule.BY_NAME["products"], scripts)
    assert not ok and len(scripts.ran) == 3
    last = schedule.last_run(conn, schedule.BY_NAME["products"])
    assert (last["ok"], last["message"]) == (0, "03_print_files.py says hello")


def test_missing_setting_is_named_and_nothing_starts(conn, scripts, monkeypatch):
    monkeypatch.setenv("PRINTIFY_API_KEY", " ")
    ok, output = schedule.run_job(conn, schedule.BY_NAME["orders"], scripts)
    assert not ok and not scripts.ran and "PRINTIFY_API_KEY" in output


def test_only_one_run_at_a_time_even_after_a_crash(tmp_path):
    path = tmp_path / "schedule.lock"
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
            "from src import schedule\n"
            "with schedule.lock(Path(sys.argv[2])): print('held', flush=True); time.sleep(60)")
    other = subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(path)],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "held"
        with pytest.raises(schedule.Busy), schedule.lock(path):
            pass
    finally:
        other.kill()
        other.wait()
        other.stdout.close()
    with schedule.lock(path, 5):
        pass


def test_script_output_and_timeout(monkeypatch, tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "a.py").write_text(
        "import sys, time\nprint('caf\u00e9 \u2192', flush=True)\ntime.sleep(int(sys.argv[1]))\n", encoding="utf-8")
    monkeypatch.setattr(schedule, "ROOT", tmp_path)
    assert schedule.run_script(("a.py", "0")) == (True, "caf\u00e9 \u2192\n")
    monkeypatch.setattr(schedule, "STEP_TIMEOUT", 3)
    start = clock.monotonic()
    ok, text = schedule.run_script(("a.py", "50"))
    assert not ok and "stopped" in text and clock.monotonic() - start < 30


def test_the_real_runner_runs_the_real_daily_check(conn, monkeypatch, tmp_path):
    """End to end, with no keys: the runner, the lock, a child script and the result."""
    env = {**os.environ, "POD_DB_PATH": str(tmp_path / "test.db"),
           **{k: "" for k in KEYS}, "GMAIL_USER": ""}
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_schedule.py")],
                       env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    assert "orders: failed" in p.stdout and "check: done" in p.stdout
    found = json.loads(daily_check.latest(conn)["findings_json"])
    assert [f["level"] for f in found] == ["problem"] and "PRINTIFY_API_KEY" in found[0]["message"]


def test_the_real_runner_reports_stats_as_skipped_without_etsy_keys(conn, tmp_path):
    # Drafted but rejected at Check 2: the stats job has work, and no other job reads it.
    add_product(conn, FakePrintify(), status="rejected")
    env = {**os.environ, "POD_DB_PATH": str(tmp_path / "test.db"),
           **{k: "" for k in KEYS}, "GMAIL_USER": ""}
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_schedule.py")],
                       env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr
    assert "stats: skipped" in p.stdout
    found = json.loads(daily_check.latest(conn)["findings_json"])
    assert not any("Etsy" in f["message"] for f in found if f["level"] == "problem")


# ── turning it on ─────────────────────────────────────────────────────────────

def test_task_files_hold_this_python_and_runner():
    task = ET.fromstring(setup_schedule.windows_task("/a & b/python").split("\n", 1)[1])
    text = {e.tag.split("}")[1]: e.text for e in task.iter()}
    assert text["Command"].replace("\\", "/") == "/a & b/python"
    assert text["Arguments"] == f'"{setup_schedule.RUNNER}"'
    assert (text["StartWhenAvailable"], text["Interval"]) == ("true", "PT1H")
    agent = plistlib.loads(plistlib.dumps(setup_schedule.mac_agent("/p")))
    assert agent["ProgramArguments"] == ["/p", str(setup_schedule.RUNNER)]


def test_mac_folders_that_block_scheduled_programs():
    home = Path("/Users/me")
    assert "Documents" in setup_schedule.mac_folder_problem(home / "Documents/code/shop", home)
    assert setup_schedule.mac_folder_problem(home / "code/shop", home) is None


@pytest.mark.skipif(not os.environ.get("CI") or sys.platform not in ("win32", "darwin"),
                    reason="changes the computer's real scheduler, so only on test machines")
def test_real_scheduler_starts_the_runner(monkeypatch, tmp_path):
    """Turn it on for real, let the operating system start it, and turn it off."""
    marker = tmp_path / "started.txt"
    runner = tmp_path / "runner with space.py"
    runner.write_text(f"open({str(marker)!r}, 'w').write('yes')", encoding="utf-8")
    monkeypatch.setattr(setup_schedule, "NAME", f"etsy-pod-test-{uuid.uuid4().hex[:8]}")
    monkeypatch.setattr(setup_schedule, "RUNNER", runner)
    assert not setup_schedule.is_on()
    try:
        setup_schedule.turn_on()
        setup_schedule.turn_on()    # again, as after an update
        assert setup_schedule.is_on()
        if sys.platform == "win32":
            assert setup_schedule._run("schtasks", "/run", "/tn", setup_schedule.NAME).returncode == 0
        for _ in range(60):
            if marker.exists():
                break
            clock.sleep(1)
        assert marker.exists()
    finally:
        setup_schedule.turn_off()
    assert not setup_schedule.is_on()


def test_a_stopped_publishing_run_counts_as_failed(conn, monkeypatch):
    from tests.test_run_safety import load_script
    script = load_script("08_publish_etsy.py")
    monkeypatch.setattr(script.publishing, "run",
                        lambda *a, **k: publishing.Result(stopped="Printify rejected the API key."))
    with pytest.raises(SystemExit, match="API key"):
        script.main(["--check-only"])


def printify_run(conn, monkeypatch, *titles, refuse=(), timeout=(), status=400,
                 colors=("White",)):
    """Add products with these titles and run 06 against a stand-in for Printify. Products
    named in `refuse` get `status` with Printify's error, those in `timeout` get no answer.
    Returns the SystemExit, or None when the script ended normally."""
    import runpy
    from types import SimpleNamespace
    import requests
    from src import print_prep
    for title in titles:
        lid = db.lineage_create(conn, prompt_text="p", category="c")
        db.lineage_set_prompt_status(conn, lid, "approved")
        db.lineage_upsert(conn, lid, image_url="https://x/i.png", etsy_title=title,
                          etsy_description="d", etsy_tags_json='["a"]')
    monkeypatch.setattr(print_prep, "load_design", lambda url: b"png")
    monkeypatch.setattr(print_prep, "sellable_colors", lambda *a: list(colors))
    product = {"id": "abc", "images": [{"src": "https://x/m.png"}],
               "variants": [{"id": 1, "is_enabled": True, "price": 2499, "cost": 900}]}

    def answer(body, code=200):
        return SimpleNamespace(ok=code < 400, status_code=code, json=lambda: body,
                               text=json.dumps(body), raise_for_status=lambda: None)

    def post(url, json, **k):
        if "uploads" in url:
            if json["file_name"][:-4] in timeout:
                raise requests.ReadTimeout()
            return answer({"id": json["file_name"]})
        if json.get("title") in refuse:
            return answer({"code": 8150, "message": "Validation failed.",
                           "errors": {"title": "Too long"}}, status)
        return answer(product)

    monkeypatch.setattr(requests, "get", lambda url, **k: answer(
        {"variants": [{"id": 1, "title": "White / M"}]} if "variants" in url else product))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.chdir(Path(os.environ["POD_DB_PATH"]).parent)
    try:
        runpy.run_path(str(ROOT / "scripts" / "06_printify_upload.py"), run_name="__main__")
    except SystemExit as e:
        return e
    return None


def waiting_for(conn, stage):
    return [r["etsy_title"] for r in db.lineage_pending_for_stage(conn, stage)]


def test_a_product_printify_does_not_answer_does_not_stop_the_others(conn, monkeypatch):
    stopped = printify_run(conn, monkeypatch, "Bad", "Good", timeout={"Bad"})
    assert "1 of 2" in str(stopped)          # not about one product, so the run failed
    assert waiting_for(conn, "publish_review") == ["Good"]
    assert waiting_for(conn, "draft_create") == ["Bad"]
    assert db.product_failures(conn) == []


def test_a_product_printify_refuses_waits_alone_and_the_run_works(conn, monkeypatch, capsys):
    assert printify_run(conn, monkeypatch, "Bad", "Good", refuse={"Bad"}) is None
    assert waiting_for(conn, "publish_review") == ["Good"]
    (failure,) = db.product_failures(conn)
    assert (failure["etsy_title"], failure["attempts"]) == ("Bad", 1)
    assert "400" in failure["last_error"] and "Too long" in failure["last_error"]
    assert "1 product(s) wait for another try" in capsys.readouterr().out.strip().splitlines()[-1]


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
def test_a_bad_key_or_printify_down_still_fails_the_run(conn, monkeypatch, status):
    stopped = printify_run(conn, monkeypatch, "Bad", refuse={"Bad"}, status=status)
    assert "1 of 1" in str(stopped)
    assert db.product_failures(conn) == []


def test_a_refused_product_backs_off_on_its_own(conn, monkeypatch):
    printify_run(conn, monkeypatch, "Bad", refuse={"Bad"})
    for tries in (2, 3):
        assert waiting_for(conn, "draft_create") == ["Bad"]
        assert [r["etsy_title"] for r in schedule.products_for_printify(conn)] == ["Bad"]
        assert printify_run(conn, monkeypatch, refuse={"Bad"}) is None
        assert db.product_failures(conn)[0]["attempts"] == tries
    # Three in a row: once a day, like an hourly job that keeps failing.
    assert schedule.products_for_printify(conn) == []
    tomorrow = datetime.now(timezone.utc) + timedelta(hours=23, minutes=55)
    assert [r["etsy_title"] for r in schedule.products_for_printify(conn, tomorrow)] == ["Bad"]
    # Waiting, it is not sent again, while a new product is created at once.
    assert printify_run(conn, monkeypatch, "Good", refuse={"Bad"}) is None
    assert waiting_for(conn, "publish_review") == ["Good"]
    assert db.product_failures(conn)[0]["attempts"] == 3
    # Accepted at last: it goes on to Check 2 and is no longer listed.
    db.product_failure_clear(conn, db.product_failures(conn)[0]["lineage_id"])
    assert printify_run(conn, monkeypatch) is None
    assert sorted(waiting_for(conn, "publish_review")) == ["Bad", "Good"]
    assert db.product_failures(conn) == []


def test_a_design_that_cant_be_used_waits_alone(conn, monkeypatch):
    assert printify_run(conn, monkeypatch, "Faint", colors=()) is None
    (failure,) = db.product_failures(conn)
    assert "can't be seen on any of" in failure["last_error"]


def test_a_refused_product_does_not_slow_down_the_products_job(conn):
    bad, good = (add_idea(conn, title) for title in ("Bad", "Good"))
    for lid in (bad, good):
        set_check(conn, lid, "pass", "ok")        # 09 has checked them
    for _ in range(schedule.TRIES):
        db.product_failure_record(conn, bad, "Printify refused products.json: 400")
    assert schedule._products_waiting(conn)               # Good is still ready
    db.lineage_set_prompt_status(conn, good, "rejected")
    assert not schedule._products_waiting(conn)           # Bad alone waits for tomorrow


def add_idea(conn, title):
    """A product with listing text, ready for Printify."""
    lid = db.lineage_create(conn, prompt_text="p", category="c")
    db.lineage_set_prompt_status(conn, lid, "approved")
    db.lineage_upsert(conn, lid, image_url="https://x/i.png", etsy_title=title)
    return lid


# ── skipped without the optional Etsy keys ────────────────────────────────────

def test_stats_without_etsy_keys_is_skipped_not_failed(conn, scripts, monkeypatch):
    monkeypatch.setenv("ETSY_API_KEY", "")
    add_product(conn, FakePrintify(), status="unreviewed")     # waits at Check 2
    job = schedule.BY_NAME["stats"]
    assert schedule.tick(conn, run=scripts)["stats"] is True
    assert not any("07_track" in s for s in scripts.ran)
    last = schedule.last_run(conn, job)
    assert (last["ok"], last["skipped"]) == (1, 1)
    assert "Etsy API keys not set" in last["message"]
    assert not schedule.is_due(conn, job, datetime.now(timezone.utc))   # once a day
    found = levels(conn)
    assert "Etsy" not in found["problem"]
    assert "Etsy links, views and favorites: Skipped: Etsy API keys not set" in found["info"]


def test_stats_with_etsy_keys_runs_as_before(conn, scripts):
    add_product(conn, FakePrintify(), status="unreviewed")
    schedule.tick(conn, run=scripts)
    assert "07_track_stats.py" in scripts.ran
    assert schedule.last_run(conn, schedule.BY_NAME["stats"])["skipped"] == 0


def test_skipped_runs_never_count_towards_the_back_off(conn, scripts):
    job = schedule.Job("x", "X", (("x.py",),), every=timedelta(hours=1),
                       optional=("NOT_SET_ANYWHERE",), skip_reason="not set")
    for _ in range(schedule.TRIES):
        assert schedule.run_job(conn, job, scripts)[0]
    later = datetime.now(timezone.utc) + timedelta(minutes=55)
    assert schedule.is_due(conn, job, later) and not scripts.ran


def test_missing_required_setting_still_fails_when_optional_ones_are_missing(conn, scripts,
                                                                            monkeypatch):
    monkeypatch.setenv("PRINTIFY_API_KEY", "")
    job = schedule.Job("x", "X", (("x.py",),), every=timedelta(hours=1),
                       needs=("PRINTIFY_API_KEY",), optional=("NOT_SET_ANYWHERE",))
    ok, output = schedule.run_job(conn, job, scripts)
    assert not ok and "PRINTIFY_API_KEY" in output
    assert schedule.last_run(conn, job)["skipped"] == 0


def test_daily_check_names_each_product_printify_refuses(conn):
    bad, late = add_idea(conn, "Bad"), add_idea(conn, "Late")
    db.product_failure_record(conn, bad, "Printify refused products.json: 400 Too long")
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    conn.execute("UPDATE lineage SET last_updated_at = ?", (old,))
    conn.commit()
    found = levels(conn)
    assert '"Bad" could not be created in Printify and will be tried again. ' \
           "Printify refused products.json: 400 Too long" in found["info"]
    assert "1 product could not be created in Printify for more than a day" in found["problem"]
    for _ in range(schedule.TRIES - 1):
        db.product_failure_record(conn, bad, "Printify refused products.json: 400 Too long")
    found = levels(conn)
    assert '"Bad" could not be created in Printify 3 times in a row' in found["problem"]
    assert "400 Too long" in found["problem"] and "Bad" not in found["info"]
    db.lineage_set_prompt_status(conn, late, "rejected")
    assert "for more than a day" not in levels(conn)["problem"]


# ── orders ────────────────────────────────────────────────────────────────────

def order(oid="o1", status="fulfilled", product="abc123", order_type="external", **meta):
    """Shaped like the example in Printify's API reference."""
    return {
        "id": oid, "status": status, "created_at": "2026-12-20 13:24:28+00:00",
        "address_to": {"first_name": "Jane", "email": "jane@example.com", "city": "Retie"},
        "metadata": {"order_type": order_type, "shop_order_id": 137, "shop_order_label": "137",
                     **meta},
        "line_items": [{"product_id": product, "quantity": 2, "variant_id": 1, "cost": 1050,
                        "shipping_cost": 400, "status": status,
                        "metadata": {"title": "Test Tee", "price": 2499,
                                     "variant_label": "White / M", "country": "Belgium"}}],
        "total_price": 2499, "total_shipping": 400}


class OrdersApi:
    def __init__(self, *pages, last_page=True):
        self.pages, self.last_page, self.calls = pages, last_page, []

    def request(self, method, url, headers=None, json=None, timeout=None):
        assert method == "GET" and "/orders.json?page=" in url
        page = int(url.split("page=")[1])
        self.calls.append(page)
        body = {"current_page": page,
                "data": list(self.pages[page - 1]) if page <= len(self.pages) else []}
        if self.last_page:
            body["last_page"] = len(self.pages)
        return FakeResponse(body=body)


def sync(conn, *pages, **kw):
    api = OrdersApi(*pages, **kw)
    return orders.sync(conn, printify.Client("k", "1", session=api, sleep=lambda s: None)), api.calls


def test_orders_are_linked_to_designs_without_buyer_details(conn):
    add_product(conn, FakePrintify())
    assert sync(conn, [order()]) == ((1, 1), [1])
    assert sync(conn, [order()]) == ((1, 0), [1])
    (sale,) = orders.sales_by_design(conn)
    assert sale == {"design": "Test Tee", "category": "Gym Flex", "sold": 2,
                    "revenue_cents": 4998, "cost_cents": 2500}
    stored = " ".join(str(tuple(r)) for t in ("orders", "order_items")
                      for r in conn.execute(f"SELECT * FROM {t}"))
    for private in ("Jane", "jane@example.com", "Retie", "Belgium"):
        assert private not in stored


@pytest.mark.parametrize("last_page,calls", [(True, [1, 2]), (False, [1, 2, 3])])
def test_every_page_is_read(conn, last_page, calls):
    got = sync(conn, [order("a"), order("b")], [order("b"), order("c")], last_page=last_page)
    assert got == ((3, 3), calls)


def test_samples_reprints_and_canceled_orders_are_not_sales(conn):
    sync(conn, [order("a", order_type="sample"), order("b", is_reprint=True),
                order("c", status="canceled"), order("d", product="unknown")])
    assert [s["sold"] for s in orders.sales_by_design(conn)] == [2]
    assert len(orders.recent(conn)) == 4


def test_orders_that_need_the_owner(conn):
    sync(conn, [order("a", "on-hold"), order("b", "Payment Not Received"), order("c", "pending"),
                order("d", "in-production")])
    assert [o["status"] for o in orders.need_attention(conn)] == ["on-hold", "payment-not-received"]
    conn.execute("UPDATE orders SET status_since = '2026-01-01T00:00:00+00:00'")
    conn.commit()
    sync(conn, [order("c", "pending"), order("a", "in-production")])
    assert [o["status"] for o in orders.need_attention(conn)] == ["payment-not-received", "pending"]


# ── daily check ───────────────────────────────────────────────────────────────

def levels(conn):
    return {level: " ".join(f["message"] for f in daily_check.findings(conn) if f["level"] == level)
            for level in ("problem", "decision", "info")}


def test_quiet_shop_has_nothing_to_say(conn):
    assert daily_check.findings(conn) == []


def test_failed_and_interrupted_runs_are_reported_until_they_work(conn, scripts):
    job = schedule.BY_NAME["orders"]
    scripts.broken = {"10_track_orders.py"}
    schedule.run_job(conn, job, scripts)
    conn.execute("INSERT INTO job_runs(job, started_at) VALUES ('stats', ?)", (db._now(),))
    conn.commit()
    text = levels(conn)["problem"]
    assert "says hello" in text and "cut off" in text
    scripts.broken = set()
    schedule.run_job(conn, job, scripts)
    assert "says hello" not in levels(conn)["problem"]


def test_stuck_work_is_reported(conn):
    lid = db.lineage_create(conn, prompt_text="p", category="c")
    db.lineage_set_prompt_status(conn, lid, "approved")
    assert daily_check.findings(conn) == []
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    conn.execute("UPDATE lineage SET last_updated_at = ?", (old,))
    db.create_run(conn, "r", {"source": "claude"}, "claude")
    conn.execute("UPDATE research_runs SET started_at = '2026-01-01T00:00:00+00:00'")
    text = levels(conn)["problem"]
    assert "shop-designs" in text and "shop-ideas" in text and "shop-report" not in text


def test_products_waiting_for_the_owner(conn, monkeypatch):
    fake = FakePrintify()
    add_product(conn, fake, "aa1", status="unreviewed")
    set_check(conn, add_product(conn, fake, "aa2", status="unreviewed"), "fail", "bad")
    approved = add_product(conn, fake, "aa3")
    found = levels(conn)
    assert "1 finished product waits for you at Check 2" in found["decision"]
    assert "1 product at Check 2 can't be approved yet" in found["decision"]
    assert "Publishing on the schedule is off" in found["decision"] and not found["problem"]
    monkeypatch.setenv("POD_SCHEDULE_PUBLISHING", "1")
    assert "schedule is off" not in levels(conn)["decision"]
    set_check(conn, approved, "fail", "trademark")
    assert "can't be published. trademark" in levels(conn)["problem"]


def test_publishing_and_order_problems(conn):
    fake = FakePrintify()
    lid = add_product(conn, fake)
    publishing._record_failure(conn, db.lineage_get(conn, lid), "abc123", "refused", permanent=True)
    sync(conn, [order("a", "on-hold")])
    text = levels(conn)["problem"]
    assert "refused" in text and "Order 137 is on hold" in text


def test_claude_gets_no_sales_numbers(conn):
    from src import claude_work
    sync(conn, [order()])
    facts = json.dumps(claude_work.report_facts(conn))
    assert "4998" not in facts and '"sold"' not in facts and "revenue" not in facts


# ── dashboard ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("page", ["orders", "schedule", "products"])
def test_dashboard_pages(conn, scripts, page):
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st
    add_product(conn, FakePrintify())
    sync(conn, [order(), order("b", "on-hold")])
    schedule.run_job(conn, schedule.BY_NAME["orders"], scripts)
    daily_check.save(conn, daily_check.findings(conn))
    st.cache_resource.clear()
    app = testing.AppTest.from_file(str(ROOT / "scripts" / "approve_app.py"), default_timeout=30)
    app.query_params["tab"] = page
    app.run()
    assert not app.exception
    if page != "products":
        shown = " ".join(e.value for e in [*app.warning, *app.error])
        assert "is on hold" in shown
    else:
        assert app.button(key="run_publish")


@pytest.mark.parametrize("page", ["listings", "schedule"])
def test_dashboard_shows_refused_products_and_skipped_jobs(conn, scripts, monkeypatch, page):
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st
    monkeypatch.setenv("ETSY_API_KEY", "")
    bad = add_idea(conn, "Bad")
    for _ in range(schedule.TRIES):
        db.product_failure_record(conn, bad, "Printify refused products.json: 400 Too long")
    schedule.run_job(conn, schedule.BY_NAME["stats"], scripts)
    daily_check.save(conn, daily_check.findings(conn))
    st.cache_resource.clear()
    app = testing.AppTest.from_file(str(ROOT / "scripts" / "approve_app.py"), default_timeout=30)
    app.query_params["tab"] = page
    app.run()
    assert not app.exception
    shown = " ".join(e.value for e in [*app.warning, *app.error, *app.info])
    assert "400 Too long" in shown
    if page == "listings":
        assert "Bad" in " ".join(m.value for m in app.markdown)
        app.button(key=f"pfy_{bad}").click().run()
        assert db.product_failures(conn) == []
    else:
        assert any(e.label.startswith("Etsy links, views and favorites: daily at 06:00, skipped")
                   for e in app.expander)
        assert "Skipped: Etsy API keys not set" in shown
