"""A throwaway copy of the Supabase database for tests that ask for `shop`.

Set TEST_POSTGRES_URL to a superuser login on Postgres 16 or newer that holds
nothing important. Without it those tests are skipped.
"""
import os
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ADMIN_URL = os.environ.get("TEST_POSTGRES_URL")
PIPELINE_PASSWORD = "test-only"


def _url(dbname: str, user: str | None = None) -> str:
    from psycopg.conninfo import conninfo_to_dict
    p = conninfo_to_dict(ADMIN_URL)
    login = f"{user}:{PIPELINE_PASSWORD}" if user else f"{p['user']}:{p.get('password', '')}"
    return (f"postgresql://{login}@{p.get('host', 'localhost')}:{p.get('port', 5432)}"
            f"/{dbname}?sslmode=disable")


@pytest.fixture(scope="session")
def shop_template():
    if not ADMIN_URL:
        pytest.skip("TEST_POSTGRES_URL is not set")
    import psycopg
    name = f"shop_template_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"create database {name}")
    with psycopg.connect(_url(name)) as c:
        c.execute((ROOT / "tests" / "supabase_stub.sql").read_text())
        c.execute("set role shop_owner")
        for f in sorted((ROOT / "supabase" / "migrations").glob("*.sql")):
            c.execute(f.read_text())
        c.execute("reset role")
        c.execute(f"alter role pod_pipeline login password '{PIPELINE_PASSWORD}'")
    yield name
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"drop database {name} with (force)")


class Shop:
    def __init__(self, name: str):
        self.pipeline_url = _url(name, "pod_pipeline")
        self.admin_url = _url(name)


@pytest.fixture
def shop(shop_template):
    import psycopg
    name = f"shop_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"create database {name} template {shop_template}")
        yield Shop(name)
        admin.execute(f"drop database {name} with (force)")
