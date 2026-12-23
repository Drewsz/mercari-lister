"""`Store` on SQLite. Every method is one transaction."""

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from contracts.errors import NotFound
from contracts.interfaces import Clock
from contracts.models import (
    Alert,
    AlertDraft,
    AlertState,
    Feedback,
    FeedbackKind,
    FilterResult,
    GlobalSettings,
    JudgeResult,
    ListingDetail,
    ListingRecord,
    Model,
    ModelSettings,
    PriceKind,
    PurgeReport,
    SoldSample,
    StoredListing,
    UsualPrice,
    WatchEntry,
)
from dealfinder.store.database import scrub, transaction

SOLD_RETENTION = timedelta(days=90)


def _text(at: datetime) -> str:
    """Fixed width, so that text order is time order."""
    if at.tzinfo is None:
        raise ValueError("naive datetime")
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def _params(model: Model) -> dict[str, object]:
    return {k: _text(v) if isinstance(v, datetime) else v for k, v in model}


def _alert(row: sqlite3.Row) -> Alert:
    draft = AlertDraft.model_validate_json(row["draft_json"])
    return Alert(
        **dict(draft),
        alert_id=row["alert_id"],
        state=row["state"],
        late=row["late"],
        sent_at=row["sent_at"],
        message_id=row["message_id"],
    )


class SqliteStore:
    def __init__(self, db: sqlite3.Connection, clock: Clock, retention_days: int) -> None:
        self._db = db
        self._clock = clock
        self._retention = timedelta(days=retention_days)

    def close(self) -> None:
        self._db.close()

    # listings
    def save_listing(
        self,
        detail: ListingDetail,
        filter_result: FilterResult,
        first_photo_hash: str | None,
        total_jpy: int,
    ) -> ListingRecord:
        record = ListingRecord(
            listing_id=detail.listing_id,
            pack_id=filter_result.pack_id,
            seller_hash=detail.seller_hash,
            title=detail.title,
            first_photo_hash=first_photo_hash,
            last_total_jpy=total_jpy,
            listed_at=detail.listed_at,
            first_seen_at=self._clock.now(),
        )
        with transaction(self._db) as db:
            row = db.execute(
                """INSERT INTO listings VALUES (:listing_id, :pack_id, :seller_hash, :title,
                    :first_photo_hash, :last_total_jpy, :listed_at, :first_seen_at, NULL, NULL)
                ON CONFLICT (listing_id) DO UPDATE SET
                    pack_id = excluded.pack_id, seller_hash = excluded.seller_hash,
                    title = excluded.title, first_photo_hash = excluded.first_photo_hash,
                    last_total_jpy = excluded.last_total_jpy, listed_at = excluded.listed_at
                RETURNING *""",
                _params(record),
            ).fetchall()[0]
            db.execute(
                """INSERT INTO listing_content VALUES (?, ?, ?)
                ON CONFLICT (listing_id) DO UPDATE SET
                    detail_json = excluded.detail_json,
                    filter_result_json = excluded.filter_result_json""",
                (detail.listing_id, detail.model_dump_json(), filter_result.model_dump_json()),
            )
            return ListingRecord(**dict(row))

    def get_record(self, listing_id: str) -> ListingRecord | None:
        with transaction(self._db) as db:
            row = db.execute("SELECT * FROM listings WHERE listing_id = ?", (listing_id,))
            return next((ListingRecord(**dict(r)) for r in row.fetchall()), None)

    def records_by_seller(self, seller_hash: str) -> list[ListingRecord]:
        with transaction(self._db) as db:
            rows = db.execute(
                "SELECT * FROM listings WHERE seller_hash = ? ORDER BY first_seen_at DESC, rowid",
                (seller_hash,),
            )
            return [ListingRecord(**dict(r)) for r in rows]

    def save_result(self, result: JudgeResult) -> None:
        with transaction(self._db) as db:
            db.execute(
                """INSERT INTO judge_results VALUES (?, ?, ?, ?)
                ON CONFLICT (listing_id, stage) DO UPDATE SET
                    result_json = excluded.result_json, judged_at = excluded.judged_at""",
                (
                    result.listing_id,
                    result.stage,
                    result.model_dump_json(),
                    _text(result.judged_at),
                ),
            )

    def get_stored(self, listing_id: str) -> StoredListing | None:
        with transaction(self._db) as db:
            content = db.execute(
                "SELECT * FROM listing_content WHERE listing_id = ?", (listing_id,)
            ).fetchone()
            if content is None:
                return None
            results = db.execute(
                "SELECT result_json FROM judge_results WHERE listing_id = ?"
                " ORDER BY judged_at, stage",
                (listing_id,),
            )
            return StoredListing(
                detail=ListingDetail.model_validate_json(content["detail_json"]),
                filter_result=FilterResult.model_validate_json(content["filter_result_json"]),
                results=tuple(JudgeResult.model_validate_json(r["result_json"]) for r in results),
            )

    # re-read list
    def put_watch(self, entry: WatchEntry, limit: int) -> None:
        with transaction(self._db) as db:
            db.execute(
                """INSERT INTO watchlist VALUES
                    (:listing_id, :model_id, :last_total_jpy, :added_at, :next_read_at)
                ON CONFLICT (listing_id) DO UPDATE SET
                    model_id = excluded.model_id, last_total_jpy = excluded.last_total_jpy,
                    added_at = excluded.added_at, next_read_at = excluded.next_read_at""",
                _params(entry),
            )
            db.execute(
                """DELETE FROM watchlist WHERE rowid IN (
                    SELECT rowid FROM watchlist ORDER BY added_at DESC, rowid DESC
                    LIMIT -1 OFFSET ?)""",
                (limit,),
            )

    def due_watches(self, now: datetime) -> list[WatchEntry]:
        with transaction(self._db) as db:
            rows = db.execute(
                "SELECT * FROM watchlist WHERE next_read_at <= ? ORDER BY next_read_at, rowid",
                (_text(now),),
            )
            return [WatchEntry(**dict(r)) for r in rows]

    def remove_watch(self, listing_id: str) -> None:
        with transaction(self._db) as db:
            db.execute("DELETE FROM watchlist WHERE listing_id = ?", (listing_id,))

    def watch_count(self) -> int:
        with transaction(self._db) as db:
            return int(db.execute("SELECT count(*) FROM watchlist").fetchone()[0])

    # prices
    def add_sold(self, samples: Sequence[SoldSample]) -> int:
        with transaction(self._db) as db:
            before = db.total_changes
            db.executemany(
                """INSERT INTO sold_samples VALUES
                    (:listing_id, :model_id, :kind, :total_jpy, :sold_at)
                ON CONFLICT (listing_id, model_id) DO NOTHING""",
                [_params(s) for s in samples],
            )
            return db.total_changes - before

    def sold_since(self, model_id: str, kind: PriceKind, since: datetime) -> list[SoldSample]:
        with transaction(self._db) as db:
            rows = db.execute(
                """SELECT * FROM sold_samples WHERE model_id = ? AND kind = ? AND sold_at >= ?
                ORDER BY sold_at DESC, rowid""",
                (model_id, kind, _text(since)),
            )
            return [SoldSample(**dict(r)) for r in rows]

    def save_usual(self, price: UsualPrice) -> None:
        with transaction(self._db) as db:
            db.execute(
                """INSERT OR REPLACE INTO usual_prices VALUES
                    (:model_id, :kind, :median_jpy, :sample_count, :computed_at)""",
                _params(price),
            )

    def get_usual(self, model_id: str, kind: PriceKind) -> UsualPrice | None:
        with transaction(self._db) as db:
            row = db.execute(
                "SELECT * FROM usual_prices WHERE model_id = ? AND kind = ?", (model_id, kind)
            ).fetchone()
            return None if row is None else UsualPrice(**dict(row))

    # alerts
    def create_alert(self, draft: AlertDraft) -> Alert:
        with transaction(self._db) as db:
            row = db.execute(
                """SELECT * FROM alerts
                WHERE listing_id = ? AND (state != 'sent' OR total_jpy <= ?)
                ORDER BY alert_id LIMIT 1""",
                (draft.listing_id, draft.decision.total_jpy),
            ).fetchone()
            if row is None:
                row = db.execute(
                    """INSERT INTO alerts (listing_id, model_id, total_jpy, draft_json, created_at)
                    VALUES (?, ?, ?, ?, ?) RETURNING *""",
                    (
                        draft.listing_id,
                        draft.model_id,
                        draft.decision.total_jpy,
                        draft.model_dump_json(),
                        _text(draft.created_at),
                    ),
                ).fetchall()[0]
            return _alert(row)

    def mark_sending(self, alert_id: int, *, late: bool) -> None:
        with transaction(self._db) as db:
            _expect(db, alert_id, AlertState.PENDING)
            db.execute(
                "UPDATE alerts SET state = 'sending', late = ? WHERE alert_id = ?",
                (late, alert_id),
            )

    def mark_pending(self, alert_id: int) -> None:
        with transaction(self._db) as db:
            _expect(db, alert_id, AlertState.SENDING)
            db.execute("UPDATE alerts SET state = 'pending' WHERE alert_id = ?", (alert_id,))

    def mark_sent(self, alert_id: int, message_id: int, at: datetime) -> None:
        with transaction(self._db) as db:
            alert = _expect(db, alert_id, AlertState.SENDING)
            db.execute(
                "UPDATE alerts SET state = 'sent', message_id = ?, sent_at = ? WHERE alert_id = ?",
                (message_id, _text(at), alert_id),
            )
            db.execute(
                "UPDATE listings SET alerted_total_jpy = ?, alerted_at = ? WHERE listing_id = ?",
                (alert["total_jpy"], _text(at), alert["listing_id"]),
            )

    def get_alert(self, alert_id: int) -> Alert | None:
        with transaction(self._db) as db:
            row = db.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
            return None if row is None else _alert(row)

    def pending_alerts(self) -> list[Alert]:
        return self._in_state(AlertState.PENDING)

    def unknown_delivery_alerts(self) -> list[Alert]:
        return self._in_state(AlertState.SENDING)

    def _in_state(self, state: AlertState) -> list[Alert]:
        with transaction(self._db) as db:
            rows = db.execute(
                "SELECT * FROM alerts WHERE state = ? ORDER BY created_at, alert_id", (state,)
            )
            return [_alert(r) for r in rows]

    def late_alerts_since(self, since: datetime) -> int:
        with transaction(self._db) as db:
            row = db.execute(
                "SELECT count(*) FROM alerts WHERE late = 1 AND sent_at >= ?", (_text(since),)
            ).fetchone()
            return int(row[0])

    def add_feedback(self, alert_id: int, kind: FeedbackKind, at: datetime) -> None:
        mute = kind is FeedbackKind.MUTE
        with transaction(self._db) as db:
            alert = _expect(db, alert_id)
            db.execute(
                """INSERT INTO feedback VALUES (?, ?, ?, ?)
                ON CONFLICT (alert_id, slot) DO UPDATE SET
                    kind = excluded.kind, at = excluded.at""",
                (alert_id, "mute" if mute else "rating", kind, _text(at)),
            )
            if mute:
                db.execute(
                    """INSERT INTO model_settings (model_id, muted) VALUES (?, 1)
                    ON CONFLICT (model_id) DO UPDATE SET muted = 1""",
                    (alert["model_id"],),
                )

    def feedback_for(self, alert_id: int) -> list[Feedback]:
        with transaction(self._db) as db:
            rows = db.execute(
                "SELECT alert_id, kind, at FROM feedback WHERE alert_id = ? ORDER BY rowid",
                (alert_id,),
            )
            return [Feedback(**dict(r)) for r in rows]

    # settings
    def global_settings(self) -> GlobalSettings:
        with transaction(self._db) as db:
            row = db.execute(
                "SELECT junk_on, modded_on, paused, blocked_reason FROM global_settings"
            ).fetchone()
            return GlobalSettings(**dict(row))

    def save_global_settings(self, settings: GlobalSettings) -> None:
        with transaction(self._db) as db:
            db.execute(
                """UPDATE global_settings SET junk_on = :junk_on, modded_on = :modded_on,
                    paused = :paused, blocked_reason = :blocked_reason""",
                _params(settings),
            )

    def model_settings(self, model_id: str) -> ModelSettings:
        with transaction(self._db) as db:
            row = db.execute(
                "SELECT * FROM model_settings WHERE model_id = ?", (model_id,)
            ).fetchone()
            return ModelSettings(model_id=model_id) if row is None else ModelSettings(**dict(row))

    def save_model_settings(self, settings: ModelSettings) -> None:
        with transaction(self._db) as db:
            db.execute(
                """INSERT OR REPLACE INTO model_settings VALUES
                    (:model_id, :muted, :max_normal_jpy, :max_junk_jpy)""",
                _params(settings),
            )

    def get_state(self, key: str) -> str | None:
        with transaction(self._db) as db:
            row = db.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
            return None if row is None else str(row["value"])

    def set_state(self, key: str, value: str) -> None:
        with transaction(self._db) as db:
            db.execute("INSERT OR REPLACE INTO app_state VALUES (?, ?)", (key, value))

    # retention
    def purge(self, now: datetime) -> PurgeReport:
        """Goes by the listing's age alone, not by whether its content is still there: a verdict
        or an alert may have been saved after an earlier purge."""
        cutoff = (_text(now - self._retention),)
        with transaction(self._db) as db:
            stripped = db.execute(
                """DELETE FROM listing_content WHERE listing_id IN
                    (SELECT listing_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            ).rowcount
            db.execute(
                """DELETE FROM judge_results WHERE listing_id IN
                    (SELECT listing_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            )
            db.execute(
                """DELETE FROM watchlist WHERE listing_id IN
                    (SELECT listing_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            )
            db.execute(
                """UPDATE alerts SET draft_json = json_set(
                    draft_json, '$.photo_url', NULL, '$.decision.risks', json('[]'))
                WHERE listing_id IN
                    (SELECT listing_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            )
            sold = db.execute(
                "DELETE FROM sold_samples WHERE sold_at < ?", (_text(now - SOLD_RETENTION),)
            ).rowcount
        scrub(self._db)
        return PurgeReport(listings_stripped=stripped, sold_samples_deleted=sold)


def _expect(db: sqlite3.Connection, alert_id: int, state: AlertState | None = None) -> sqlite3.Row:
    row: sqlite3.Row | None = db.execute(
        "SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"alert {alert_id}")
    if state is not None and row["state"] != state:
        raise ValueError(f"alert {alert_id} is {row['state']}, not {state}")
    return row
