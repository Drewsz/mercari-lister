"""The spend ledger: contracts/ledger.sql in one SQLite file shared by every process.

A reservation is on disk before the call it pays for, and counts in full until it is settled. So a
crash or a timeout can only make the ledger too high, never too low. If the file cannot be read or
written, nothing may be spent: AIUnavailable.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

from contracts.config import AIConfig
from contracts.errors import AIUnavailable, BudgetExceeded, NotFound
from contracts.interfaces import Clock
from contracts.models import AIUsage, SpendEntry, SpendScope, SpendState, SpendTotals
from contracts.rules import jst_day

SCHEMA_VERSION = 1
LOCK_WAIT_SECONDS = 5.0


def _text(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds")


class SqliteLedger:
    def __init__(self, path: Path, ai: AIConfig, clock: Clock) -> None:
        self._path = path.resolve()
        self._clock = clock
        self._caps = {
            SpendScope.RUNNING: int(ai.running_cap_usd_per_day * 1_000_000),
            SpendScope.BUILD: int(ai.build_cap_usd * 1_000_000),
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(create=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript((files("contracts") / "ledger.sql").read_text(encoding="utf-8"))
            elif version != SCHEMA_VERSION:
                raise AIUnavailable(f"spend ledger has unknown version {version}")
        with suppress(sqlite3.Error), self._connect() as db:  # only a speed-up
            db.execute("PRAGMA journal_mode = WAL")

    def reserve(
        self,
        scope: SpendScope,
        purpose: str,
        ai_model: str,
        estimate_micro_usd: int,
        listing_id: str | None = None,
    ) -> int:
        if estimate_micro_usd < 0:
            raise ValueError("estimate_micro_usd is negative")
        with self._transaction() as db:
            now = self._clock.now()  # inside the lock, so the day is the one being checked
            if self._spent(db, scope, now) + estimate_micro_usd > self._caps[scope]:
                raise BudgetExceeded(f"the {scope} AI cap would be passed")
            cursor = db.execute(
                "INSERT INTO spend (scope, jst_day, purpose, ai_model, listing_id,"
                " estimate_micro_usd, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    scope.value,
                    jst_day(now).isoformat(),
                    purpose,
                    ai_model,
                    listing_id,
                    estimate_micro_usd,
                    _text(now),
                ),
            )
            if cursor.lastrowid is None:
                raise AIUnavailable("spend ledger gave no entry id")
            entry_id = cursor.lastrowid
        return entry_id

    def settle(self, entry_id: int, usage: AIUsage, actual_micro_usd: int) -> None:
        if actual_micro_usd < 0:
            raise ValueError("actual_micro_usd is negative")
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE spend SET actual_micro_usd = ?, usage_json = ?, settled_at = ?"
                " WHERE entry_id = ? AND actual_micro_usd IS NULL",
                (actual_micro_usd, usage.model_dump_json(), _text(self._clock.now()), entry_id),
            ).rowcount
            if not changed:
                if db.execute("SELECT 1 FROM spend WHERE entry_id = ?", (entry_id,)).fetchone():
                    raise ValueError("already settled")
                raise NotFound(f"spend entry {entry_id}")

    def totals(self) -> SpendTotals:
        with self._connect() as db:
            now = self._clock.now()
            return SpendTotals(
                running_today_micro_usd=self._spent(db, SpendScope.RUNNING, now),
                running_cap_micro_usd=self._caps[SpendScope.RUNNING],
                build_total_micro_usd=self._spent(db, SpendScope.BUILD, now),
                build_cap_micro_usd=self._caps[SpendScope.BUILD],
            )

    def entries(self, since: datetime) -> list[SpendEntry]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM spend WHERE created_at >= ? ORDER BY entry_id", (_text(since),)
            ).fetchall()
        return [
            SpendEntry(
                entry_id=r["entry_id"],
                scope=SpendScope(r["scope"]),
                purpose=r["purpose"],
                ai_model=r["ai_model"],
                listing_id=r["listing_id"],
                state=SpendState.RESERVED if r["settled_at"] is None else SpendState.SETTLED,
                estimate_micro_usd=r["estimate_micro_usd"],
                actual_micro_usd=r["actual_micro_usd"],
                usage=r["usage_json"] and AIUsage.model_validate_json(r["usage_json"]),
                created_at=r["created_at"],
                settled_at=r["settled_at"],
            )
            for r in rows
        ]

    @staticmethod
    def _spent(db: sqlite3.Connection, scope: SpendScope, now: datetime) -> int:
        sql = "SELECT COALESCE(SUM(COALESCE(actual_micro_usd, estimate_micro_usd)), 0) FROM spend"
        if scope is SpendScope.BUILD:
            row = db.execute(f"{sql} WHERE scope = ?", (scope.value,))
        else:
            day = jst_day(now).isoformat()
            row = db.execute(f"{sql} WHERE scope = ? AND jst_day = ?", (scope.value, day))
        return int(row.fetchone()[0])

    @contextmanager
    def _connect(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        """Only the constructor creates the file: a ledger that vanishes must not restart at 0."""
        mode = "rwc" if create else "rw"
        try:
            db = sqlite3.connect(
                f"{self._path.as_uri()}?mode={mode}",
                uri=True,
                timeout=LOCK_WAIT_SECONDS,
                autocommit=True,
            )
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous = FULL")
                db.execute("PRAGMA fullfsync = ON")  # macOS: really on disk
                yield db
            finally:
                db.close()  # rolls back an open transaction
        except sqlite3.Error as e:
            raise AIUnavailable(f"spend ledger: {type(e).__name__}") from e

    @contextmanager
    def _transaction(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        with self._connect(create=create) as db:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
