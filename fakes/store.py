"""Fake store in plain dictionaries, with the documented behaviour of every method."""

from collections.abc import Sequence
from datetime import datetime, timedelta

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
    ModelSettings,
    PriceKind,
    PurgeReport,
    ReadStage,
    SoldSample,
    StoredListing,
    UsualPrice,
    WatchEntry,
)


class FakeStore:
    def __init__(self, clock: Clock, retention_days: int = 30) -> None:
        self._clock = clock
        self._retention = timedelta(days=retention_days)
        self._records: dict[str, ListingRecord] = {}
        self._content: dict[str, tuple[ListingDetail, FilterResult]] = {}
        self._results: dict[tuple[str, ReadStage], JudgeResult] = {}
        self._watches: dict[str, WatchEntry] = {}
        self._sold: dict[tuple[str, str], SoldSample] = {}
        self._usual: dict[tuple[str, PriceKind], UsualPrice] = {}
        self._alerts: dict[int, Alert] = {}
        self._feedback: dict[tuple[int, bool], Feedback] = {}
        self._models: dict[str, ModelSettings] = {}
        self._global = GlobalSettings()
        self._state: dict[str, str] = {}

    # listings
    def save_listing(
        self,
        detail: ListingDetail,
        filter_result: FilterResult,
        first_photo_hash: str | None,
        total_jpy: int,
    ) -> ListingRecord:
        old = self._records.get(detail.listing_id)
        record = ListingRecord(
            listing_id=detail.listing_id,
            pack_id=filter_result.pack_id,
            seller_hash=detail.seller_hash,
            title=detail.title,
            first_photo_hash=first_photo_hash,
            last_total_jpy=total_jpy,
            listed_at=detail.listed_at,
            first_seen_at=old.first_seen_at if old else self._clock.now(),
            alerted_total_jpy=old.alerted_total_jpy if old else None,
            alerted_at=old.alerted_at if old else None,
        )
        self._records[detail.listing_id] = record
        self._content[detail.listing_id] = (detail, filter_result)
        return record

    def get_record(self, listing_id: str) -> ListingRecord | None:
        return self._records.get(listing_id)

    def records_by_seller(self, seller_hash: str) -> list[ListingRecord]:
        found = [r for r in self._records.values() if r.seller_hash == seller_hash]
        return sorted(found, key=lambda r: r.first_seen_at, reverse=True)

    def save_result(self, result: JudgeResult) -> None:
        if result.listing_id not in self._records:
            raise NotFound(result.listing_id)
        self._results[(result.listing_id, result.stage)] = result

    def get_stored(self, listing_id: str) -> StoredListing | None:
        content = self._content.get(listing_id)
        if content is None:
            return None
        results = [self._results.get((listing_id, stage)) for stage in ReadStage]
        return StoredListing(
            detail=content[0],
            filter_result=content[1],
            results=tuple(r for r in results if r is not None),
        )

    # re-read list
    def put_watch(self, entry: WatchEntry, limit: int) -> None:
        if entry.listing_id not in self._records:
            raise NotFound(entry.listing_id)
        self._watches[entry.listing_id] = entry
        for old in sorted(self._watches.values(), key=lambda w: w.added_at)[: -limit or None]:
            del self._watches[old.listing_id]

    def due_watches(self, now: datetime) -> list[WatchEntry]:
        due = [w for w in self._watches.values() if w.next_read_at <= now]
        return sorted(due, key=lambda w: w.next_read_at)

    def remove_watch(self, listing_id: str) -> None:
        self._watches.pop(listing_id, None)

    def watch_count(self) -> int:
        return len(self._watches)

    # prices
    def add_sold(self, samples: Sequence[SoldSample]) -> int:
        before = len(self._sold)
        for s in samples:
            self._sold.setdefault((s.listing_id, s.model_id), s)
        return len(self._sold) - before

    def sold_since(self, model_id: str, kind: PriceKind, since: datetime) -> list[SoldSample]:
        found = [
            s
            for s in self._sold.values()
            if s.model_id == model_id and s.kind is kind and s.sold_at >= since
        ]
        return sorted(found, key=lambda s: s.sold_at, reverse=True)

    def save_usual(self, price: UsualPrice) -> None:
        self._usual[(price.model_id, price.kind)] = price

    def get_usual(self, model_id: str, kind: PriceKind) -> UsualPrice | None:
        return self._usual.get((model_id, kind))

    # alerts
    def create_alert(self, draft: AlertDraft) -> Alert:
        if draft.listing_id not in self._records:
            raise NotFound(draft.listing_id)
        for old in self._alerts.values():
            if old.listing_id == draft.listing_id and (
                old.state is not AlertState.SENT
                or old.decision.total_jpy <= draft.decision.total_jpy
            ):
                return old
        alert = Alert(alert_id=len(self._alerts) + 1, **dict(draft))
        self._alerts[alert.alert_id] = alert
        return alert

    def _move(self, alert_id: int, start: AlertState, end: AlertState, **more: object) -> Alert:
        alert = self._alerts.get(alert_id)
        if alert is None:
            raise NotFound(f"alert {alert_id}")
        if alert.state is not start:
            raise ValueError(f"alert {alert_id} is {alert.state}, not {start}")
        moved = alert.model_copy(update={"state": end, **more})
        self._alerts[alert_id] = moved
        return moved

    def mark_sending(self, alert_id: int, *, late: bool) -> None:
        self._move(alert_id, AlertState.PENDING, AlertState.SENDING, late=late)

    def mark_pending(self, alert_id: int) -> None:
        self._move(alert_id, AlertState.SENDING, AlertState.PENDING)

    def mark_sent(self, alert_id: int, message_id: int, at: datetime) -> None:
        alert = self._move(
            alert_id, AlertState.SENDING, AlertState.SENT, message_id=message_id, sent_at=at
        )
        self._records[alert.listing_id] = self._records[alert.listing_id].model_copy(
            update={"alerted_total_jpy": alert.decision.total_jpy, "alerted_at": at}
        )

    def get_alert(self, alert_id: int) -> Alert | None:
        return self._alerts.get(alert_id)

    def _in_state(self, state: AlertState) -> list[Alert]:
        return sorted(
            (a for a in self._alerts.values() if a.state is state), key=lambda a: a.created_at
        )

    def pending_alerts(self) -> list[Alert]:
        return self._in_state(AlertState.PENDING)

    def unknown_delivery_alerts(self) -> list[Alert]:
        return self._in_state(AlertState.SENDING)

    def late_alerts_since(self, since: datetime) -> int:
        return sum(
            a.late and a.sent_at is not None and a.sent_at >= since for a in self._alerts.values()
        )

    def add_feedback(self, alert_id: int, kind: FeedbackKind, at: datetime) -> None:
        alert = self._alerts.get(alert_id)
        if alert is None:
            raise NotFound(f"alert {alert_id}")
        mute = kind is FeedbackKind.MUTE
        self._feedback[(alert_id, mute)] = Feedback(alert_id=alert_id, kind=kind, at=at)
        if mute:
            settings = self.model_settings(alert.model_id)
            self.save_model_settings(settings.model_copy(update={"muted": True}))

    def feedback_for(self, alert_id: int) -> list[Feedback]:
        return [f for (i, _), f in self._feedback.items() if i == alert_id]

    # settings
    def global_settings(self) -> GlobalSettings:
        return self._global

    def save_global_settings(self, settings: GlobalSettings) -> None:
        self._global = settings

    def model_settings(self, model_id: str) -> ModelSettings:
        return self._models.get(model_id, ModelSettings(model_id=model_id))

    def save_model_settings(self, settings: ModelSettings) -> None:
        self._models[settings.model_id] = settings

    def get_state(self, key: str) -> str | None:
        return self._state.get(key)

    def set_state(self, key: str, value: str) -> None:
        self._state[key] = value

    # retention
    def purge(self, now: datetime) -> PurgeReport:
        cutoff = now - self._retention
        old = {i for i in self._content if self._records[i].first_seen_at < cutoff}
        for listing_id in old:
            del self._content[listing_id]
            self._watches.pop(listing_id, None)
            for stage in ReadStage:
                self._results.pop((listing_id, stage), None)
        for alert in list(self._alerts.values()):
            if alert.listing_id in old:
                self._alerts[alert.alert_id] = alert.model_copy(
                    update={
                        "photo_url": None,
                        "decision": alert.decision.model_copy(update={"risks": ()}),
                    }
                )
        stale = [k for k, s in self._sold.items() if s.sold_at < now - timedelta(days=90)]
        for key in stale:
            del self._sold[key]
        return PurgeReport(listings_stripped=len(old), sold_samples_deleted=len(stale))

    def close(self) -> None:
        return None
