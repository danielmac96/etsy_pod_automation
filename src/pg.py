"""Lets src/db.py talk to the shop's Supabase database the way it talks to SQLite.

Rows allow row["name"], row[0] and dict(row). Timestamps come back as ISO text, as
they are stored in pod.db. Each statement is saved at once unless begin() or a
`with conn:` block groups several.
"""
from __future__ import annotations

import re
from datetime import timezone

import psycopg
from psycopg.types.datetime import TimestamptzLoader


class Row(tuple):
    """A tuple that also answers to column names, like sqlite3.Row."""
    _names: tuple[str, ...] = ()

    def keys(self) -> list[str]:
        return list(self._names)

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                key = self._names.index(key)
            except ValueError:
                raise IndexError(f"no column {key!r}") from None
        return tuple.__getitem__(self, key)


def _row_factory(cursor):
    names = tuple(c.name for c in cursor.description or ())
    cls = type("Row", (Row,), {"_names": names})
    return cls


class _IsoTimestamp(TimestamptzLoader):
    def load(self, data):
        return super().load(data).astimezone(timezone.utc).isoformat()


def _placeholders(sql: str) -> str:
    """Turn ? into %s, leaving quoted text such as '?' alone."""
    parts = re.split(r"('(?:[^']|'')*')", sql.replace("%", "%%"))
    return "".join(p if i % 2 else p.replace("?", "%s") for i, p in enumerate(parts))


class Connection:
    is_postgres = True

    def __init__(self, url: str):
        options = {} if "sslmode=" in url else {"sslmode": "require"}
        try:
            # prepare_threshold=None: Supabase's connection pooler can't keep
            # prepared statements.
            self._conn = psycopg.connect(url, autocommit=True, row_factory=_row_factory,
                                         prepare_threshold=None, connect_timeout=20, **options)
        except psycopg.ProgrammingError:
            # The message can quote part of the URL, which holds the password.
            raise ValueError("the database URL is not a valid Postgres address") from None
        self._conn.adapters.register_loader("timestamptz", _IsoTimestamp)

    def execute(self, sql: str, params=()):
        return self._conn.execute(_placeholders(sql), tuple(params))

    def executemany(self, sql: str, rows) -> None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.executemany(_placeholders(sql), list(rows))

    def begin(self) -> None:
        self._conn.execute("BEGIN")

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        self.begin()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.rollback() if exc_type else self.commit()
