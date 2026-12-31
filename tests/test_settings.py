"""The settings in .env.example match what the code reads, and blank ones mean the default.

Setup starts by copying .env.example to .env, so every line in it must be safe to leave
as it is, and every setting the code reads must be explained there.
"""
from __future__ import annotations

import os
import re
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import db

ROOT = Path(__file__).resolve().parent.parent
READS = re.compile(
    r"""(?:environ\.get|environ\[|env_flag|env_float|_setting|getenv|switch=)\(?\s*["']([A-Z][A-Z0-9_]+)["']""")
ONLY_FOR_TESTS = {"POD_SCHEDULE_NAME"}
# Read by the separate Etsy MCP server that ETSY_MCP_CMD starts, not by this code.
FOR_OTHER_PROGRAMS = {"ETSY_DEFAULT_SHOP_ID"}


def _example() -> dict[str, str]:
    """Names in .env.example, commented-out ones included, with their values."""
    found = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if m := re.match(r"#?\s*([A-Z][A-Z0-9_]+)=(.*)$", line.strip()):
            found[m.group(1)] = m.group(2)
    return found


def _read_by_code() -> set[str]:
    names = set()
    for folder in ("src", "scripts", "claude_tasks"):
        for file in (ROOT / folder).rglob("*.py"):
            names |= set(READS.findall(file.read_text(encoding="utf-8")))
    from src.models import DEFAULTS    # MODEL_<STEP>, read by src/models.py
    return names | {f"MODEL_{step.upper()}" for step in DEFAULTS}


def test_every_setting_the_code_reads_is_in_env_example():
    missing = _read_by_code() - ONLY_FOR_TESTS - set(_example())
    assert not missing, f"add to .env.example with a comment: {sorted(missing)}"


def test_env_example_holds_no_setting_that_nothing_reads():
    unused = set(_example()) - _read_by_code() - FOR_OTHER_PROGRAMS
    assert not unused, f"nothing reads these: {sorted(unused)}"


# ── blank lines mean the default ──────────────────────────────────────────────

class FakeSmtp:
    sent: list = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, *a):
        pass

    def send_message(self, msg):
        FakeSmtp.sent.append(msg)


def test_blank_dashboard_address_links_to_the_local_dashboard(tmp_path, monkeypatch):
    import smtplib
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    monkeypatch.setenv("LOCAL_APP_URL", "")
    monkeypatch.setenv("GMAIL_USER", "shop@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notify_context.json").write_text(
        '{"stage": "daily", "count": 1, "detail": "", "items": [{"message": "Look"}]}')
    FakeSmtp.sent = []
    runpy.run_path(str(ROOT / "scripts" / "05_notify.py"), run_name="__main__")
    plain = FakeSmtp.sent[0].get_payload()[0].get_payload(decode=True).decode()
    assert "http://localhost:8501/?tab=schedule" in plain


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("POD_DB_PATH", str(tmp_path / "test.db"))
    for name in ("PRINTIFY_API_KEY", "PRINTIFY_SHOP_ID"):
        monkeypatch.setenv(name, "1")
    conn = db.connect(tmp_path / "test.db")
    db.run_migrations(conn)
    lid = db.lineage_create(conn, prompt_text="p", category="c")
    db.lineage_set_prompt_status(conn, lid, "approved")
    db.lineage_upsert(conn, lid, image_url="https://x/i.png", etsy_title="Tee",
                      etsy_description="d", etsy_tags_json='["a"]')
    monkeypatch.chdir(tmp_path)
    yield conn
    conn.close()


def _printify(monkeypatch, catalog: list[str]) -> list[dict]:
    """Printify stand-in. Returns the products that were created."""
    import requests
    from src import print_prep
    monkeypatch.setattr(print_prep, "load_design", lambda url: b"png")
    monkeypatch.setattr(print_prep, "sellable_colors", lambda data, colors, svg=None: colors)
    product = {"id": "abc", "images": [{"src": "https://x/m.png"}],
               "variants": [{"id": 1, "is_enabled": True, "price": 2499, "cost": 900}]}
    created = []

    def answer(body):
        return SimpleNamespace(ok=True, json=lambda: body, raise_for_status=lambda: None)

    def post(url, json, **k):
        if "uploads" in url:
            return answer({"id": "img"})
        created.append(json)
        return answer(product)

    variants = [{"id": i, "title": t} for i, t in enumerate(catalog, 1)]
    monkeypatch.setattr(requests, "get", lambda url, **k: answer(
        {"variants": variants} if "variants" in url else product))
    monkeypatch.setattr(requests, "post", post)
    return created


def test_blank_product_settings_mean_the_defaults(shop, monkeypatch):
    for name in ("PRINTIFY_BLUEPRINT_ID", "PRINTIFY_PRINT_PROVIDER_ID", "POD_PRICE_CENTS",
                 "POD_VARIANT_COLORS", "POD_VARIANT_SIZES", "POD_PRINT_SCALE"):
        monkeypatch.setenv(name, "")
    created = _printify(monkeypatch, ["White / M", "Red / M"])
    runpy.run_path(str(ROOT / "scripts" / "06_printify_upload.py"), run_name="__main__")
    assert len(created) == 1
    assert created[0]["blueprint_id"] == 6 and created[0]["print_provider_id"] == 99
    assert created[0]["variants"] == [{"id": 1, "price": 2499, "is_enabled": True}]


def test_no_matching_shirt_is_a_failed_run(shop, monkeypatch):
    monkeypatch.setenv("POD_VARIANT_COLORS", "Navy")
    created = _printify(monkeypatch, ["White / M"])
    with pytest.raises(SystemExit, match="No Printify variants match"):
        runpy.run_path(str(ROOT / "scripts" / "06_printify_upload.py"), run_name="__main__")
    assert created == []
    assert [r["etsy_title"] for r in db.lineage_pending_for_stage(shop, "draft_create")] == ["Tee"]
