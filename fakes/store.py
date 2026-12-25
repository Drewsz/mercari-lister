"""Fake store in plain dictionaries, with the documented behaviour of every method."""

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta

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
    PriceKind,
    PurgeReport,
    ReadStage,
    RereadEntry,
    SetAside,
    SoldSample,
    StoredListing,
    UsualPrice,
    Watch,
    WatchSpec,
    WatchState,
)

Key = tuple[str, str]  # listing id, watch id


class FakeStore:
    def __init__(self, clock: Clock, retention_days: int = 30) -> None:
        self._clock = clock
        self._retention = timedelta(days=retention_days)
        self._records: dict[Key, ListingRecord] = {}
        self._content: dict[Key, tuple[ListingDetail, FilterResult]] = {}
        self._results: dict[tuple[Key, ReadStage], JudgeResult] = {}
        self._rereads: dict[Key, RereadEntry] = {}
        self._watches: dict[str, Watch] = {}
        self._revision = 1
        self._sold: dict[tuple[str, str], SoldSample] = {}
        self._usual: dict[tuple[str, PriceKind], UsualPrice] = {}
        self._alerts: dict[int, Alert] = {}
        self._feedback: dict[tuple[int, bool], Feedback] = {}
        self._global = GlobalSettings()
        self._state: dict[str, str] = {}
        self._asides: dict[Key, SetAside] = {}

    # listings
    def save_listing(
        self,
        detail: ListingDetail,
        filter_result: FilterResult,
        first_photo_hash: str | None,
        total_jpy: int,
    ) -> ListingRecord:
        key = (detail.listing_id, filter_result.watch_id)
        old = self._records.get(key)
        record = ListingRecord(
            listing_id=detail.listing_id,
            watch_id=filter_result.watch_id,
            seller_hash=detail.seller_hash,
            title=detail.title,
            first_photo_hash=first_photo_hash,
            last_total_jpy=total_jpy,
            listed_at=detail.listed_at,
            first_seen_at=old.first_seen_at if old else self._clock.now(),
            alerted_total_jpy=old.alerted_total_jpy if old else None,
            alerted_at=old.alerted_at if old else None,
        )
        self._records[key] = record
        self._content[key] = (detail, filter_result)
        return record

    def get_record(self, listing_id: str, watch_id: str) -> ListingRecord | None:
        return self._records.get((listing_id, watch_id))

    def records_by_seller(self, seller_hash: str) -> list[ListingRecord]:
        found = [r for r in self._records.values() if r.seller_hash == seller_hash]
        return sorted(found, key=lambda r: r.first_seen_at, reverse=True)

    def save_result(self, result: JudgeResult) -> None:
        key = (result.listing_id, result.watch_id)
        if key not in self._records:
            raise NotFound(result.listing_id)
        self._results[(key, result.stage)] = result

    def get_stored(self, listing_id: str, watch_id: str) -> StoredListing | None:
        key = (listing_id, watch_id)
        content = self._content.get(key)
        if content is None:
            return None
        results = [r for (k, _), r in self._results.items() if k == key]
        return StoredListing(
            detail=content[0],
            filter_result=content[1],
            results=tuple(sorted(results, key=lambda r: r.judged_at)),
        )

    def unalerted(self, watch_id: str) -> list[str]:
        alerted = {(a.listing_id, a.watch_id) for a in self._alerts.values()}
        found = [
            r
            for k, r in self._records.items()
            if k[1] == watch_id and k not in alerted and k not in self._rereads
        ]
        found.sort(key=lambda r: r.first_seen_at, reverse=True)
        return [r.listing_id for r in found]

    def forget(self, listing_id: str, watch_id: str) -> None:
        if listing_id not in self.unalerted(watch_id):
            return
        key = (listing_id, watch_id)
        del self._records[key]
        self._content.pop(key, None)
        for stage in ReadStage:
            self._results.pop((key, stage), None)

    # re-read list
    def put_reread(self, entry: RereadEntry, limit: int) -> None:
        key = (entry.listing_id, entry.watch_id)
        if key not in self._records:
            raise NotFound(entry.listing_id)
        self._rereads[key] = entry
        while len(self._rereads) > limit:
            most = Counter(k[1] for k in self._rereads).most_common(1)[0][0]
            self.remove_reread(self.reread_entries(most)[0].listing_id, most)

    def due_rereads(self, now: datetime) -> list[RereadEntry]:
        due = [w for w in self._rereads.values() if w.next_read_at <= now]
        return sorted(due, key=lambda w: w.next_read_at)

    def reread_entries(self, watch_id: str) -> list[RereadEntry]:
        mine = [w for w in self._rereads.values() if w.watch_id == watch_id]
        return sorted(mine, key=lambda w: w.added_at)

    def remove_reread(self, listing_id: str, watch_id: str) -> None:
        self._rereads.pop((listing_id, watch_id), None)

    def reread_count(self) -> int:
        return len(self._rereads)

    # prices
    def add_sold(self, samples: Sequence[SoldSample]) -> int:
        before = len(self._sold)
        for s in samples:
            old = self._sold.setdefault((s.listing_id, s.model_id), s)
            if old.title is None:
                self._sold[s.listing_id, s.model_id] = old.model_copy(update={"title": s.title})
        return len(self._sold) - before

    def drop_sold(self, listing_ids: Sequence[str], model_ids: Sequence[str]) -> int:
        keys = [(i, m) for i in listing_ids for m in model_ids if (i, m) in self._sold]
        for key in keys:
            del self._sold[key]
        return len(keys)

    def sold_since(self, model_id: str, kind: PriceKind, since: datetime) -> list[SoldSample]:
        found = [
            s
            for s in self._sold.values()
            if s.model_id == model_id and s.kind is kind and s.seen_sold_at >= since
        ]
        return sorted(found, key=lambda s: s.seen_sold_at, reverse=True)

    def save_usual(self, price: UsualPrice) -> None:
        self._usual[(price.model_id, price.kind)] = price

    def get_usual(self, model_id: str, kind: PriceKind) -> UsualPrice | None:
        return self._usual.get((model_id, kind))

    # alerts
    def create_alert(self, draft: AlertDraft) -> Alert:
        if (draft.listing_id, draft.watch_id) not in self._records:
            raise NotFound(draft.listing_id)
        for old in self._alerts.values():
            if old.state is AlertState.CANCELLED:
                continue
            if old.listing_id == draft.listing_id and (
                old.state is AlertState.PENDING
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
        alert = self._alerts.get(alert_id)
        waiting = alert is not None and any(
            a.state is AlertState.PENDING and a.listing_id == alert.listing_id
            for a in self._alerts.values()
        )
        end = AlertState.CANCELLED if waiting else AlertState.PENDING
        self._move(alert_id, AlertState.SENDING, end)

    def cancel_alert(self, alert_id: int) -> None:
        self._move(alert_id, AlertState.PENDING, AlertState.CANCELLED)

    def mark_sent(self, alert_id: int, message_id: int, at: datetime) -> None:
        alert = self._move(
            alert_id, AlertState.SENDING, AlertState.SENT, message_id=message_id, sent_at=at
        )
        key = (alert.listing_id, alert.watch_id)
        self._records[key] = self._records[key].model_copy(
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
        watch = self._watches.get(alert.watch_id)
        if not mute or watch is None:
            return
        spec = watch.spec
        if spec.pack_id is None:
            if watch.state is WatchState.ACTIVE:
                self.set_watch_state(watch.watch_id, WatchState.PAUSED)
        elif alert.model_id not in spec.muted_models:
            muted = (*spec.muted_models, alert.model_id)
            new = spec.model_copy(update={"muted_models": muted})
            self.update_watch(watch.watch_id, new, watch.revision)

    def feedback_for(self, alert_id: int) -> list[Feedback]:
        return [f for (i, _), f in self._feedback.items() if i == alert_id]

    # settings
    def global_settings(self) -> GlobalSettings:
        return self._global

    def save_global_settings(self, settings: GlobalSettings) -> None:
        self._global = settings

    def get_state(self, key: str) -> str | None:
        return self._state.get(key)

    def set_state(self, key: str, value: str) -> None:
        self._state[key] = value

    # the owner's watches
    def _put(self, watch: Watch) -> Watch:
        self._watches[watch.watch_id] = watch
        self._revision += 1
        return watch

    def _watch(self, watch_id: str) -> Watch:
        if watch_id not in self._watches:
            raise NotFound(f"watch {watch_id}")
        return self._watches[watch_id]

    def watches(self) -> list[Watch]:
        return list(self._watches.values())

    def add_watch(self, spec: WatchSpec) -> Watch:
        now = self._clock.now()
        return self._put(
            Watch(
                watch_id=f"w{len(self._watches) + 1}",
                state=WatchState.ACTIVE,
                spec=spec,
                revision=1,
                created_at=now,
                updated_at=now,
            )
        )

    def update_watch(self, watch_id: str, spec: WatchSpec, expected_revision: int) -> Watch:
        old = self._watch(watch_id)
        if old.revision != expected_revision:
            raise StaleWatch(watch_id)
        if spec == old.spec:
            return old
        if (spec.phrases, spec.pack_id) != (old.spec.phrases, old.spec.pack_id):
            self._drop_rereads(watch_id)
            for sold in [k for k in self._sold if k[1] == watch_id]:
                del self._sold[sold]
            for kind in PriceKind:
                self._usual.pop((watch_id, kind), None)
        change = {"spec": spec, "revision": old.revision + 1, "updated_at": self._clock.now()}
        return self._put(old.model_copy(update=change))

    def _drop_rereads(self, watch_id: str) -> None:
        for key in [k for k in self._rereads if k[1] == watch_id]:
            del self._rereads[key]

    def set_watch_state(self, watch_id: str, state: WatchState) -> Watch:
        old = self._watch(watch_id)
        if old.state is state:
            return old
        if state is WatchState.DELETED:
            self._drop_rereads(watch_id)
        return self._put(old.model_copy(update={"state": state, "updated_at": self._clock.now()}))

    def watches_revision(self) -> int:
        return self._revision

    # retention
    def purge(self, now: datetime) -> PurgeReport:
        cutoff = now - self._retention
        old = {k for k, r in self._records.items() if r.first_seen_at < cutoff}
        stripped = len(old & self._content.keys())
        for key in old:
            self._content.pop(key, None)
            self._rereads.pop(key, None)
            for stage in ReadStage:
                self._results.pop((key, stage), None)
            self._records[key] = self._records[key].model_copy(update={"title": ""})
        for alert in list(self._alerts.values()):
            if (alert.listing_id, alert.watch_id) in old:
                unit = alert.decision.classification
                unit = unit.model_copy(update={"mods": ("altered",) if unit.mods else ()})
                decision = alert.decision.model_copy(update={"risks": (), "classification": unit})
                self._alerts[alert.alert_id] = alert.model_copy(
                    update={"title": "", "photo_url": None, "decision": decision}
                )
        stale = [k for k, s in self._sold.items() if s.seen_sold_at < now - timedelta(days=90)]
        for sold in stale:
            del self._sold[sold]
        for key, s in self._sold.items():
            if s.seen_sold_at < cutoff and s.title:
                self._sold[key] = s.model_copy(update={"title": ""})
        self._asides = {k: e for k, e in self._asides.items() if e.at >= cutoff}
        return PurgeReport(listings_stripped=stripped, sold_samples_deleted=len(stale))

    def set_aside(self, entries: Sequence[SetAside]) -> None:
        for entry in entries:
            self._asides[entry.listing_id, entry.watch_id] = entry

    def asides(
        self, *, watch_id: str | None = None, listing_ids: Sequence[str] | None = None
    ) -> list[SetAside]:
        ids = None if listing_ids is None else set(listing_ids)
        found = [
            e
            for e in self._asides.values()
            if watch_id in (None, e.watch_id) and (ids is None or e.listing_id in ids)
        ]
        return sorted(found, key=lambda e: (e.price_jpy, e.listing_id, e.watch_id))

    def close(self) -> None:
        return None
