"""`Store` on SQLite. Every method is one transaction."""

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from contracts.errors import NotFound, StaleWatch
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
    PriceKind,
    PurgeReport,
    RereadEntry,
    SetAside,
    SoldSample,
    StoredListing,
    UsualPrice,
    Watch,
    WatchSpec,
    WatchState,
)
from dealfinder.store import aside
from dealfinder.store.database import scrub, transaction, translated_errors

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


_NUMBER = "CAST(substr(watch_id, 2) AS INTEGER)"  # w10 comes after w9


def _spec_json(spec: WatchSpec) -> str:
    """ValueError for a spec that could not be read back (model_copy does not validate): one such
    row would take all watches down."""
    text = spec.model_dump_json()
    WatchSpec.model_validate_json(text)
    return text


def _watch(row: sqlite3.Row) -> Watch:
    fields = dict(row)
    spec = WatchSpec.model_validate_json(fields.pop("spec_json"))
    return Watch(spec=spec, **fields)


def _find_watch(db: sqlite3.Connection, watch_id: str) -> Watch | None:
    row = db.execute("SELECT * FROM watches WHERE watch_id = ?", (watch_id,)).fetchone()
    return None if row is None else _watch(row)


def _changed(db: sqlite3.Connection, watch_id: str) -> Watch:
    """Ends every change to a watch, in its transaction: Targets sees nothing without this."""
    db.execute("UPDATE watches_revision SET revision = revision + 1")
    return _watch(db.execute("SELECT * FROM watches WHERE watch_id = ?", (watch_id,)).fetchone())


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
            watch_id=filter_result.watch_id,
            seller_hash=detail.seller_hash,
            title=detail.title,
            first_photo_hash=first_photo_hash,
            last_total_jpy=total_jpy,
            listed_at=detail.listed_at,
            first_seen_at=self._clock.now(),
        )
        with transaction(self._db) as db:
            row = db.execute(
                """INSERT INTO listings VALUES (:listing_id, :watch_id, :seller_hash, :title,
                    :first_photo_hash, :last_total_jpy, :listed_at, :first_seen_at, NULL, NULL)
                ON CONFLICT (listing_id, watch_id) DO UPDATE SET
                    seller_hash = excluded.seller_hash, title = excluded.title,
                    first_photo_hash = excluded.first_photo_hash,
                    last_total_jpy = excluded.last_total_jpy, listed_at = excluded.listed_at
                RETURNING *""",
                _params(record),
            ).fetchall()[0]
            db.execute(
                """INSERT INTO listing_content VALUES (?, ?, ?, ?)
                ON CONFLICT (listing_id, watch_id) DO UPDATE SET
                    detail_json = excluded.detail_json,
                    filter_result_json = excluded.filter_result_json""",
                (
                    detail.listing_id,
                    filter_result.watch_id,
                    detail.model_dump_json(),
                    filter_result.model_dump_json(),
                ),
            )
            return ListingRecord(**dict(row))

    def get_record(self, listing_id: str, watch_id: str) -> ListingRecord | None:
        with transaction(self._db) as db:
            row = db.execute(
                "SELECT * FROM listings WHERE listing_id = ? AND watch_id = ?",
                (listing_id, watch_id),
            ).fetchone()
            return None if row is None else ListingRecord(**dict(row))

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
                """INSERT INTO judge_results VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (listing_id, watch_id, stage) DO UPDATE SET
                    result_json = excluded.result_json, judged_at = excluded.judged_at""",
                (
                    result.listing_id,
                    result.watch_id,
                    result.stage,
                    result.model_dump_json(),
                    _text(result.judged_at),
                ),
            )

    def get_stored(self, listing_id: str, watch_id: str) -> StoredListing | None:
        with transaction(self._db) as db:
            content = db.execute(
                "SELECT * FROM listing_content WHERE listing_id = ? AND watch_id = ?",
                (listing_id, watch_id),
            ).fetchone()
            if content is None:
                return None
            results = db.execute(
                "SELECT result_json FROM judge_results WHERE listing_id = ? AND watch_id = ?"
                " ORDER BY judged_at, stage",
                (listing_id, watch_id),
            )
            return StoredListing(
                detail=ListingDetail.model_validate_json(content["detail_json"]),
                filter_result=FilterResult.model_validate_json(content["filter_result_json"]),
                results=tuple(JudgeResult.model_validate_json(r["result_json"]) for r in results),
            )

    def unalerted(self, watch_id: str) -> list[str]:
        with transaction(self._db) as db:
            rows = db.execute(
                """SELECT listing_id FROM listings AS l WHERE watch_id = ? AND alerted_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM alerts AS a
                    WHERE a.listing_id = l.listing_id AND a.watch_id = l.watch_id)
                AND NOT EXISTS (SELECT 1 FROM rereads AS r
                    WHERE r.listing_id = l.listing_id AND r.watch_id = l.watch_id)
                ORDER BY first_seen_at DESC, rowid""",
                (watch_id,),
            )
            return [r["listing_id"] for r in rows]

    def forget(self, listing_id: str, watch_id: str) -> None:
        with transaction(self._db) as db:
            db.execute(
                """DELETE FROM listings AS l
                WHERE listing_id = ? AND watch_id = ? AND alerted_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM alerts AS a
                    WHERE a.listing_id = l.listing_id AND a.watch_id = l.watch_id)
                AND NOT EXISTS (SELECT 1 FROM rereads AS r
                    WHERE r.listing_id = l.listing_id AND r.watch_id = l.watch_id)""",
                (listing_id, watch_id),
            )

    def set_aside(self, entries: Sequence[SetAside]) -> None:
        with transaction(self._db) as db:
            aside.put(db, entries)

    def asides(
        self, *, watch_id: str | None = None, listing_ids: Sequence[str] | None = None
    ) -> list[SetAside]:
        with transaction(self._db) as db:
            return aside.find(db, watch_id, listing_ids)

    # re-read list
    def put_reread(self, entry: RereadEntry, limit: int) -> None:
        with transaction(self._db) as db:
            db.execute(
                """INSERT INTO rereads VALUES (:listing_id, :watch_id, :model_id,
                    :last_total_jpy, :added_at, :next_read_at)
                ON CONFLICT (listing_id, watch_id) DO UPDATE SET
                    model_id = excluded.model_id, last_total_jpy = excluded.last_total_jpy,
                    added_at = excluded.added_at, next_read_at = excluded.next_read_at""",
                _params(entry),
            )
            count = db.execute("SELECT count(*) FROM rereads").fetchone()[0]
            for _ in range(count - limit):  # normally one at most
                db.execute(
                    """DELETE FROM rereads WHERE rowid = (
                        SELECT rowid FROM rereads WHERE watch_id = (
                            SELECT watch_id FROM rereads GROUP BY watch_id
                            ORDER BY count(*) DESC, min(rowid) LIMIT 1)
                        ORDER BY added_at, rowid LIMIT 1)"""
                )

    def due_rereads(self, now: datetime) -> list[RereadEntry]:
        with transaction(self._db) as db:
            rows = db.execute(
                "SELECT * FROM rereads WHERE next_read_at <= ? ORDER BY next_read_at, rowid",
                (_text(now),),
            )
            return [RereadEntry(**dict(r)) for r in rows]

    def reread_entries(self, watch_id: str) -> list[RereadEntry]:
        with transaction(self._db) as db:
            rows = db.execute(
                "SELECT * FROM rereads WHERE watch_id = ? ORDER BY added_at, rowid", (watch_id,)
            )
            return [RereadEntry(**dict(r)) for r in rows]

    def remove_reread(self, listing_id: str, watch_id: str) -> None:
        with transaction(self._db) as db:
            db.execute(
                "DELETE FROM rereads WHERE listing_id = ? AND watch_id = ?", (listing_id, watch_id)
            )

    def reread_count(self) -> int:
        with transaction(self._db) as db:
            return int(db.execute("SELECT count(*) FROM rereads").fetchone()[0])

    # prices
    def add_sold(self, samples: Sequence[SoldSample]) -> int:
        """A known one only gets its title, if it had none: then it has been checked again."""
        count = "SELECT count(*) FROM sold_samples"
        with transaction(self._db) as db:
            before = db.execute(count).fetchone()[0]
            db.executemany(
                """INSERT INTO sold_samples
                    (listing_id, model_id, kind, total_jpy, seen_sold_at, title)
                VALUES (:listing_id, :model_id, :kind, :total_jpy, :seen_sold_at, :title)
                ON CONFLICT (listing_id, model_id) DO UPDATE SET title = excluded.title
                    WHERE sold_samples.title IS NULL""",
                [_params(s) for s in samples],
            )
            return int(db.execute(count).fetchone()[0] - before)

    def drop_sold(self, listing_ids: Sequence[str], model_ids: Sequence[str]) -> int:
        with transaction(self._db) as db:
            before = db.total_changes
            for model_id in model_ids:
                db.executemany(
                    "DELETE FROM sold_samples WHERE listing_id = ? AND model_id = ?",
                    [(listing_id, model_id) for listing_id in listing_ids],
                )
            return db.total_changes - before

    def sold_since(self, model_id: str, kind: PriceKind, since: datetime) -> list[SoldSample]:
        with transaction(self._db) as db:
            rows = db.execute(
                """SELECT * FROM sold_samples WHERE model_id = ? AND kind = ? AND seen_sold_at >= ?
                ORDER BY seen_sold_at DESC, rowid""",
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
        """The search for an earlier alert ignores the watch: two watches that find one listing
        must not both alert."""
        with transaction(self._db) as db:
            if not db.execute(
                "SELECT 1 FROM listings WHERE listing_id = ? AND watch_id = ?",
                (draft.listing_id, draft.watch_id),
            ).fetchone():
                raise NotFound(f"listing {draft.listing_id} for watch {draft.watch_id}")
            row = db.execute(
                """SELECT * FROM alerts WHERE listing_id = ?
                AND (state = 'pending' OR (state IN ('sending', 'sent') AND total_jpy <= ?))
                ORDER BY alert_id LIMIT 1""",
                (draft.listing_id, draft.decision.total_jpy),
            ).fetchone()
            if row is None:
                row = db.execute(
                    """INSERT INTO alerts
                        (listing_id, watch_id, model_id, total_jpy, draft_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?) RETURNING *""",
                    (
                        draft.listing_id,
                        draft.watch_id,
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
            alert = _expect(db, alert_id, AlertState.SENDING)
            # A cheaper alert may have been made meanwhile. It replaces this one: only one can wait.
            replaced = db.execute(
                "SELECT 1 FROM alerts WHERE listing_id = ? AND state = 'pending'",
                (alert["listing_id"],),
            ).fetchone()
            state = AlertState.CANCELLED if replaced else AlertState.PENDING
            db.execute("UPDATE alerts SET state = ? WHERE alert_id = ?", (state, alert_id))

    def cancel_alert(self, alert_id: int) -> None:
        with transaction(self._db) as db:
            _expect(db, alert_id, AlertState.PENDING)
            db.execute("UPDATE alerts SET state = 'cancelled' WHERE alert_id = ?", (alert_id,))

    def mark_sent(self, alert_id: int, message_id: int, at: datetime) -> None:
        with transaction(self._db) as db:
            alert = _expect(db, alert_id, AlertState.SENDING)
            db.execute(
                "UPDATE alerts SET state = 'sent', message_id = ?, sent_at = ? WHERE alert_id = ?",
                (message_id, _text(at), alert_id),
            )
            db.execute(
                """UPDATE listings SET alerted_total_jpy = ?, alerted_at = ?
                WHERE listing_id = ? AND watch_id = ?""",
                (alert["total_jpy"], _text(at), alert["listing_id"], alert["watch_id"]),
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
                self._mute(db, alert["watch_id"], alert["model_id"])

    def _mute(self, db: sqlite3.Connection, watch_id: str, model_id: str) -> None:
        watch = _find_watch(db, watch_id)
        if watch is None:
            return
        spec = watch.spec
        if spec.pack_id is None:
            if watch.state is WatchState.ACTIVE:  # a deleted watch must not come back as paused
                self._set_state(db, watch, WatchState.PAUSED)
        elif model_id not in spec.muted_models:
            muted = (*spec.muted_models, model_id)
            self._set_spec(db, watch, spec.model_copy(update={"muted_models": muted}))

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
            row = dict(db.execute("SELECT * FROM global_settings").fetchone())
            del row["id"]
            return GlobalSettings(**row)

    def save_global_settings(self, settings: GlobalSettings) -> None:
        with transaction(self._db) as db:
            db.execute(
                """UPDATE global_settings SET junk_on = :junk_on, modded_on = :modded_on,
                    paused = :paused, blocked_reason = :blocked_reason,
                    quiet_start_hour_jst = :quiet_start_hour_jst,
                    quiet_end_hour_jst = :quiet_end_hour_jst, poll_minutes = :poll_minutes""",
                _params(settings),
            )

    def get_state(self, key: str) -> str | None:
        with transaction(self._db) as db:
            row = db.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
            return None if row is None else str(row["value"])

    def set_state(self, key: str, value: str) -> None:
        with transaction(self._db) as db:
            db.execute("INSERT OR REPLACE INTO app_state VALUES (?, ?)", (key, value))

    # the owner's watches
    def watches(self) -> list[Watch]:
        with transaction(self._db) as db:
            rows = db.execute(f"SELECT * FROM watches ORDER BY {_NUMBER}")  # noqa: S608
            return [_watch(r) for r in rows]

    def add_watch(self, spec: WatchSpec) -> Watch:
        now = self._clock.now()
        with transaction(self._db) as db:
            last = db.execute(f"SELECT coalesce(max({_NUMBER}), 0) FROM watches").fetchone()[0]  # noqa: S608
            watch_id = f"w{last + 1}"
            db.execute(
                "INSERT INTO watches VALUES (?, 'active', ?, 1, ?, ?)",
                (watch_id, _spec_json(spec), _text(now), _text(now)),
            )
            return _changed(db, watch_id)

    def update_watch(self, watch_id: str, spec: WatchSpec, expected_revision: int) -> Watch:
        with transaction(self._db) as db:
            old = _find_watch(db, watch_id)
            if old is None:
                raise NotFound(f"watch {watch_id}")
            if old.revision != expected_revision:
                raise StaleWatch(
                    f"watch {watch_id} is at revision {old.revision}, not {expected_revision}"
                )
            return old if spec == old.spec else self._set_spec(db, old, spec)

    def set_watch_state(self, watch_id: str, state: WatchState) -> Watch:
        with transaction(self._db) as db:
            old = _find_watch(db, watch_id)
            if old is None:
                raise NotFound(f"watch {watch_id}")
            return old if state is old.state else self._set_state(db, old, state)

    def watches_revision(self) -> int:
        with translated_errors():  # one read is a transaction by itself, and this one runs often
            return int(self._db.execute("SELECT revision FROM watches_revision").fetchone()[0])

    # These two run inside the caller's transaction.
    def _set_spec(self, db: sqlite3.Connection, old: Watch, spec: WatchSpec) -> Watch:
        watch_id = old.watch_id
        db.execute(
            """UPDATE watches SET spec_json = ?, revision = revision + 1, updated_at = ?
            WHERE watch_id = ?""",
            (_spec_json(spec), _text(self._clock.now()), watch_id),
        )
        if (spec.phrases, spec.pack_id) != (old.spec.phrases, old.spec.pack_id):
            db.execute("DELETE FROM rereads WHERE watch_id = ?", (watch_id,))
            db.execute("DELETE FROM sold_samples WHERE model_id = ?", (watch_id,))
            db.execute("DELETE FROM usual_prices WHERE model_id = ?", (watch_id,))
        return _changed(db, watch_id)

    def _set_state(self, db: sqlite3.Connection, old: Watch, state: WatchState) -> Watch:
        db.execute(
            "UPDATE watches SET state = ?, updated_at = ? WHERE watch_id = ?",
            (state, _text(self._clock.now()), old.watch_id),
        )
        if state is WatchState.DELETED:
            db.execute("DELETE FROM rereads WHERE watch_id = ?", (old.watch_id,))
        return _changed(db, old.watch_id)

    # retention
    def purge(self, now: datetime) -> PurgeReport:
        """Goes by the listing's age alone, not by whether its content is still there: a verdict
        or an alert may have been saved after an earlier purge."""
        cutoff = (_text(now - self._retention),)
        with transaction(self._db) as db:
            stripped = db.execute(
                """DELETE FROM listing_content WHERE (listing_id, watch_id) IN
                    (SELECT listing_id, watch_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            ).rowcount
            db.execute(
                """DELETE FROM judge_results WHERE (listing_id, watch_id) IN
                    (SELECT listing_id, watch_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            )
            db.execute(
                """DELETE FROM rereads WHERE (listing_id, watch_id) IN
                    (SELECT listing_id, watch_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            )
            db.execute(
                # `mods` can hold the judge's words, which may quote the description. One neutral
                # word in their place keeps the alert's heading.
                """UPDATE alerts SET draft_json = json_set(
                    draft_json, '$.title', '', '$.photo_url', NULL, '$.decision.risks', json('[]'),
                    '$.decision.classification.mods', json(iif(json_array_length(
                        draft_json, '$.decision.classification.mods') > 0, '["altered"]', '[]')))
                WHERE (listing_id, watch_id) IN
                    (SELECT listing_id, watch_id FROM listings WHERE first_seen_at < ?)""",
                cutoff,
            )
            db.execute(  # some titles name a buyer
                "UPDATE listings SET title = '' WHERE first_seen_at < ? AND title != ''", cutoff
            )
            sold = db.execute(
                "DELETE FROM sold_samples WHERE seen_sold_at < ?", (_text(now - SOLD_RETENTION),)
            ).rowcount
            db.execute(  # seller text like any other; '' and not NULL, so that it still counts
                "UPDATE sold_samples SET title = '' WHERE seen_sold_at < ? AND title != ''", cutoff
            )
            aside.purge(db, now - self._retention)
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
