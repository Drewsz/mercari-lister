"""Listings that were set aside without being judged, and why. A table of its own, made when it is
missing, so that a database of the version before needs no conversion."""

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime

from contracts.models import SetAside

TABLE = """CREATE TABLE IF NOT EXISTS set_aside (
    listing_id TEXT NOT NULL,
    watch_id   TEXT NOT NULL,
    title      TEXT NOT NULL,
    price_jpy  INTEGER NOT NULL,
    reason     TEXT NOT NULL,
    detail     TEXT NOT NULL,
    limit_jpy  INTEGER,
    at         TEXT NOT NULL,
    PRIMARY KEY (listing_id, watch_id)
) STRICT"""
INDEX = "CREATE INDEX IF NOT EXISTS set_aside_by_watch ON set_aside (watch_id, price_jpy)"
_MOST = 500  # ids in one question


def _text(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def ensure(db: sqlite3.Connection) -> None:
    db.execute(TABLE)
    db.execute(INDEX)


def put(db: sqlite3.Connection, entries: Sequence[SetAside]) -> None:
    db.executemany(
        "INSERT OR REPLACE INTO set_aside VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (e.listing_id, e.watch_id, e.title, e.price_jpy, e.reason, e.detail, e.limit_jpy,
             _text(e.at))
            for e in entries
        ],
    )  # fmt: skip


def find(
    db: sqlite3.Connection,
    watch_id: str | None,
    listing_ids: Sequence[str] | None,
    *,
    unopened: bool = False,
) -> list[SetAside]:
    """Empty if the table is not there yet: a database that the new version has not opened.
    `unopened`: without those whose page was read later after all."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'set_aside'").fetchone():
        return []
    found: list[SetAside] = []
    ids = list(listing_ids) if listing_ids is not None else None
    for start in range(0, len(ids) if ids is not None else 1, _MOST):
        where, values = [], []
        if watch_id is not None:
            where.append("watch_id = ?")
            values.append(watch_id)
        if ids is not None:
            part = ids[start : start + _MOST]
            where.append(f"listing_id IN ({', '.join('?' * len(part))})")
            values += part
        if unopened:
            where.append(
                "NOT EXISTS (SELECT 1 FROM listings AS l WHERE l.listing_id = set_aside.listing_id"
                " AND l.watch_id = set_aside.watch_id)"
            )
        rows = db.execute(
            f"SELECT * FROM set_aside WHERE {' AND '.join(where) or '1'}",  # noqa: S608
            values,
        )
        found += [SetAside(**dict(r)) for r in rows]
    return sorted(found, key=lambda e: (e.price_jpy, e.listing_id, e.watch_id))


def purge(db: sqlite3.Connection, before: datetime) -> None:
    db.execute("DELETE FROM set_aside WHERE at < ?", (_text(before),))
