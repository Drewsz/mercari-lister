"""A read-only look into the database, also while the app runs. It cannot change anything: the
file is opened read-only, and nothing here writes."""

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from contracts.errors import ConfigError
from contracts.models import (
    FilterResult,
    JudgeResult,
    ListingRecord,
    RereadEntry,
    SetAside,
)
from dealfinder.store import aside


class Lookup:
    def __init__(self, path: Path) -> None:
        try:
            self._db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self._db.row_factory = sqlite3.Row
            self._db.execute("SELECT 1 FROM listings LIMIT 1")
        except sqlite3.Error as e:
            raise ConfigError(f"cannot read the database {path}: {e}") from e

    def close(self) -> None:
        self._db.close()

    def watch_names(self) -> dict[str, str]:
        rows = self._db.execute("SELECT watch_id, spec_json ->> '$.name' AS name FROM watches")
        return {r["watch_id"]: r["name"] for r in rows}

    def records(self, listing_id: str) -> list[ListingRecord]:
        rows = self._db.execute("SELECT * FROM listings WHERE listing_id = ?", (listing_id,))
        return [ListingRecord(**dict(r)) for r in rows]

    def filter_result(self, listing_id: str, watch_id: str) -> FilterResult | None:
        row = self._db.execute(
            "SELECT filter_result_json FROM listing_content WHERE listing_id = ? AND watch_id = ?",
            (listing_id, watch_id),
        ).fetchone()
        return FilterResult.model_validate_json(row[0]) if row else None

    def results(self, listing_id: str, watch_id: str) -> list[JudgeResult]:
        rows = self._db.execute(
            "SELECT result_json FROM judge_results WHERE listing_id = ? AND watch_id = ?"
            " ORDER BY judged_at, stage",
            (listing_id, watch_id),
        )
        return [JudgeResult.model_validate_json(r[0]) for r in rows]

    def rereads(self, listing_id: str) -> list[RereadEntry]:
        rows = self._db.execute("SELECT * FROM rereads WHERE listing_id = ?", (listing_id,))
        return [RereadEntry(**dict(r)) for r in rows]

    def alerts(self, listing_id: str) -> list[tuple[str, str, int, str]]:
        """Watch, state, total and when it was made."""
        rows = self._db.execute(
            "SELECT watch_id, state, total_jpy, created_at FROM alerts WHERE listing_id = ?"
            " ORDER BY alert_id",
            (listing_id,),
        )
        return [tuple(r) for r in rows]

    def asides(
        self,
        *,
        watch_id: str | None = None,
        listing_ids: Sequence[str] | None = None,
        unopened: bool = False,
    ) -> list[SetAside]:
        return aside.find(self._db, watch_id, listing_ids, unopened=unopened)

    def state(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else None
