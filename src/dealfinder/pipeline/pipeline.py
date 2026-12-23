"""The loop. One task does one small piece of work at a time and then looks again at what matters
most: alerts waiting to go out, new listings, searches, older listings, prices, re-reads."""

import logging
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta

from contracts.config import Config
from contracts.errors import SourceChanged, SourceError
from contracts.interfaces import (
    Clock,
    Deduper,
    ListingFilter,
    PricingEngine,
    RateLimiter,
    SpendLedger,
    Store,
)
from contracts.models import (
    AlertDraft,
    AlertTrigger,
    DedupStatus,
    DropReason,
    FilterResult,
    HealthStatus,
    ListingDetail,
    ListingStatus,
    NoticeKind,
    Outcome,
    PriceKind,
    RunState,
    SearchPage,
    SearchQuery,
    SoldSample,
    WatchEntry,
)
from contracts.rules import JST, jst_day, poll_interval, total_price_jpy
from contracts.wiring import Packs
from dealfinder.pipeline.reading import Photos, Reader, Reading
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.state import Candidate, Memory
from dealfinder.pipeline.traffic import Halted, Traffic

LAST_POLL_KEY = "last_successful_poll_at"
TICK_SECONDS = 15.0  # the longest nap, so that /pause and waking up are noticed soon
SLEPT = timedelta(seconds=60)  # wall time that the monotonic clock did not see
RETRY_LISTING = timedelta(minutes=5)
RETRY_WATCH = timedelta(hours=1)
RETRY_PRICE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
FORGET_FAILED = timedelta(days=1)
SEARCH_FAILING = timedelta(hours=1)
STARTED_EVERY = timedelta(hours=1)  # a crash loop must not fill the chat
WOKE_EVERY = timedelta(hours=4)  # a sleeping Mac wakes briefly many times a night
MAX_QUEUE = 1000
MAX_FAILED_STEPS = 10  # in a row: give up, so that launchd starts the app again
NEW_LISTING_REQUESTS_PER_DAY = 2000  # 300 listings with photos and second reads, rounded up
PRICE_FLOOR = 200  # requests kept for searches and new listings late in a tight day
_log = logging.getLogger(__name__)


class DealPipeline:
    def __init__(
        self,
        *,
        traffic: Traffic,
        limiter: RateLimiter,
        listing_filter: ListingFilter,
        deduper: Deduper,
        pricing: PricingEngine,
        ledger: SpendLedger,
        store: Store,
        packs: Packs,
        config: Config,
        clock: Clock,
        memory: Memory,
        sender: Sender,
        reader: Reader,
    ) -> None:
        self._traffic = traffic
        self._source = traffic.source
        self._limiter = limiter
        self._filter = listing_filter
        self._deduper = deduper
        self._pricing = pricing
        self._ledger = ledger
        self._store = store
        self._packs = packs
        self._config = config
        self._pace = config.pace
        self._clock = clock
        self._memory = memory
        self._saved = memory.saved
        self._sender = sender
        self._reader = reader

        self._gap = timedelta(minutes=config.pace.no_poll_warning_minutes)
        self._searches = {
            f"{p.id}:{s.keywords}": (p, s) for p in packs.values() for s in p.searches
        }
        self._models = {m.id: m for p in packs.values() for m in p.models}
        self._started_at = clock.now()
        self._seen_wall = self._started_at
        self._seen_mono = clock.monotonic()
        self._watch_from = self._started_at  # "no poll for 15 min" counts from here at the earliest
        self._was_paused = False  # since the last successful poll
        last = store.get_state(LAST_POLL_KEY)
        self._last_poll = datetime.fromisoformat(last) if last else None
        # Not at once after a restart: a crash loop would search all the time.
        self._poll_started = max(self._saved.searches.values(), default=None)
        self._todo: deque[str] = deque()  # searches left in this poll
        self._price_retry_at = self._started_at

    # --- the loop ---------------------------------------------------------------------------

    async def run(self) -> None:
        self._say_started()
        failed = 0
        while True:
            worked = False
            try:
                worked = await self._step()
                failed = 0
            except Exception as e:
                failed += 1
                if failed == MAX_FAILED_STEPS:
                    raise
                _log.exception("a step failed")
                with suppress(Exception):
                    self._sender.error(e)
            if not worked:
                await self._clock.sleep(self._nap())

    async def _step(self) -> bool:
        """Do one piece of work. False = nothing to do now."""
        self._notice_sleep()
        now = self._clock.now()
        settings = self._store.global_settings()
        blocked = settings.blocked_reason
        if (blocked is not None) != self._saved.block_told:
            self._saved.block_told = blocked is not None
            self._memory.save()
            if blocked is not None:
                self._sender.notice(NoticeKind.BLOCKED, _blocked_text(blocked))
        if settings.paused or blocked is not None:
            self._watch_from = now
            self._was_paused = self._was_paused or settings.paused
        else:
            self._warn_if_no_poll(now)
        self._purge_if_due(now)
        await self._sender.deliver(alerts=not settings.paused)
        if not self._traffic.is_open:
            return False
        try:
            return await self._work()
        except Halted:
            return True  # look again at once: a block has to be told

    async def _work(self) -> bool:
        now = self._clock.now()
        if self._poll_due(now):
            self._poll_started = now
            left = list(self._todo)  # a slow poll's leftovers go first, so none is starved
            self._todo = deque([*left, *(k for k in self._searches if k not in left)])
        # Without any usual price every listing would be dropped as "not enough data".
        if model := self._next_price(now, never_known=True):
            await self._refresh_price(model)
        elif self._todo:
            fresh = self._next_candidate(now, fresh_only=True)
            if fresh and self._has_slack(now):
                await self._open(fresh)
            else:
                await self._search(self._todo.popleft())
        elif self._traffic.outage:
            return False
        elif candidate := self._next_candidate(now):
            await self._open(candidate)
        elif model := self._next_price(now):
            await self._refresh_price(model)
        elif self._can_spare(now) and (due := self._store.due_watches(now)):
            await self._reread(due[0])
        else:
            return False
        return True

    def _nap(self) -> float:
        if self._poll_started is None or not self._traffic.is_open:
            return TICK_SECONDS
        now = self._clock.now()
        left = (self._poll_started + poll_interval(now, self._pace) - now).total_seconds()
        return min(TICK_SECONDS, left) if left > 0 else TICK_SECONDS

    def _poll_due(self, now: datetime) -> bool:
        """Asks for the pace of the present hour, so 02:00 and 06:00 JST count at once."""
        start = self._poll_started
        return start is None or now < start or now - start >= poll_interval(now, self._pace)

    def _has_slack(self, now: datetime) -> bool:
        """Can one more listing go before the searches left, and they still end in time?"""
        if self._poll_started is None:
            return False
        needed = 60 + 2 * self._pace.seconds_per_request * len(self._todo)
        end = self._poll_started + poll_interval(now, self._pace)
        return (end - now).total_seconds() > needed

    def _can_spare(self, now: datetime) -> bool:
        """Re-reads get only what searches and new listings will not need before 00:00 JST."""
        local = now.astimezone(JST)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        share = (midnight - local) / timedelta(days=1)
        polls, at = 0, now
        while at < midnight:
            polls += 1
            at += poll_interval(at, self._pace)
        needed = polls * len(self._searches) + share * NEW_LISTING_REQUESTS_PER_DAY
        return self._requests_left() > needed

    def _requests_left(self) -> int:
        return self._pace.max_requests_per_day - self._limiter.requests_today().count

    # --- searches ---------------------------------------------------------------------------

    async def _search(self, key: str) -> None:
        pack, search = self._searches[key]
        now = self._clock.now()
        last = self._saved.searches.get(key)
        # A gap stays open until all its pages were read, so a failure on page 3 loses nothing.
        pages = self._pace.catch_up_max_pages if last and now - last > self._gap else 1
        try:
            for number in range(1, pages + 1):
                query = SearchQuery(
                    keywords=search.keywords,
                    price_min_jpy=search.price_min_jpy,
                    price_max_jpy=search.price_max_jpy,
                    page=number,
                )
                try:
                    page = await self._traffic.ask(self._source.search, query)
                except SourceChanged:
                    if number == 1:
                        raise
                    break  # trying again would not help
                self._poll_worked()
                if self._take(page, pack.id, last) or not page.has_more:
                    break
        except Halted:
            self._todo.appendleft(key)
            raise
        except SourceError as e:
            _log.warning("search %s failed: %s", key, type(e).__name__)
            self._warn_if_search_fails(key, last)
            return
        self._saved.searches[key] = now
        if key in self._saved.searches_told:
            self._saved.searches_told.remove(key)
        self._memory.save()

    def _take(self, page: SearchPage, pack_id: str, last: datetime | None) -> bool:
        """Queue what is new. True if a listing was known before `last`, the last good search."""
        now, queue, known = self._clock.now(), self._saved.queue, False
        for listing in page.listings:
            listing_id = listing.listing_id
            if waiting := queue.get(listing_id):
                known = known or (last is not None and waiting.found_at <= last)
            elif self._deduper.is_seen(listing_id):
                record = self._store.get_record(listing_id)
                known = known or bool(record and last and record.first_seen_at <= last)
            elif self._filter.check_summary(listing, pack_id).passed:
                queue[listing_id] = Candidate(
                    listing_id=listing_id,
                    pack_id=pack_id,
                    at=min(listing.listed_at or now, now),
                    found_at=now,
                )
        for old in sorted(queue.values(), key=lambda c: c.at)[: max(0, len(queue) - MAX_QUEUE)]:
            _log.warning("queue full: %s dropped", old.listing_id)
            del queue[old.listing_id]
        self._memory.save()
        return known

    def _poll_worked(self) -> None:
        now, last = self._clock.now(), self._last_poll
        self._last_poll = now
        self._store.set_state(LAST_POLL_KEY, now.isoformat())
        if last and now - last > self._gap and not self._was_paused:
            self._saved.gap_from, self._saved.gap_to = last, now
        self._was_paused = False
        if self._saved.outage_told:
            self._saved.outage_told = False
            self._sender.notice(NoticeKind.RECOVERED, "Searches work again. Catching up.")

    # --- one new listing --------------------------------------------------------------------

    def _next_candidate(self, now: datetime, *, fresh_only: bool = False) -> Candidate | None:
        """The newest first."""
        for old in [c for c in self._saved.queue.values() if now - c.found_at > FORGET_FAILED]:
            if old.attempts >= MAX_ATTEMPTS:
                del self._saved.queue[old.listing_id]
        fresh_from = now - timedelta(minutes=self._pace.late_after_minutes)
        ready = (
            c
            for c in self._saved.queue.values()
            if c.attempts < MAX_ATTEMPTS
            and (c.not_before is None or c.not_before <= now)
            and (not fresh_only or c.at >= fresh_from)
        )
        return max(ready, key=lambda c: c.at, default=None)

    async def _open(self, candidate: Candidate) -> None:
        try:
            await self._read_new(candidate)
        except Halted:
            raise
        except Exception as e:
            now = self._clock.now()
            candidate.not_before = now + RETRY_LISTING
            if not self._traffic.outage:
                candidate.attempts += 1
            self._memory.save()
            _log.warning("listing %s failed: %s", candidate.listing_id, type(e).__name__)
            if not isinstance(e, SourceError):
                _log.exception("unexpected")
                self._sender.error(e)
        else:
            self._saved.queue.pop(candidate.listing_id, None)
            self._memory.save()

    async def _read_new(self, candidate: Candidate) -> None:
        """Returns when nothing is left to do for this listing."""
        listing_id = candidate.listing_id
        record = self._store.get_record(listing_id)
        if record and (candidate.trigger is None or record.alerted_at):
            return  # finished just before a crash
        listing = await self._traffic.ask(self._source.fetch_detail, listing_id)
        if listing is None:
            return
        found = self._check(listing, candidate.pack_id)
        total = total_price_jpy(listing, self._config.deal)
        photos: Photos = {}
        photo_hash = record.first_photo_hash if record else None
        if not found.passed:
            self._store.save_listing(listing, found, photo_hash, total)
            return
        trigger = candidate.trigger
        if record is None or trigger is None:
            photo_hash = await self._first_photo_hash(listing, photos)
            same = self._deduper.check(listing, photo_hash, total)
            if not same.proceed:
                self._store.save_listing(listing, found, photo_hash, total)
                return
            cheaper = same.status is DedupStatus.RELIST_CHEAPER
            trigger = AlertTrigger.RELIST_CHEAPER if cheaper else AlertTrigger.NEW_LISTING
            candidate.trigger = trigger
            self._memory.save()
        record = self._store.save_listing(listing, found, photo_hash, total)
        stored = self._store.get_stored(listing_id)
        reading = await self._reader.read(listing, found, stored.results if stored else (), photos)
        event_at = listing.listed_at or record.first_seen_at
        self._act(listing, reading, trigger, photos, event_at=event_at, watched_since=None)

    def _check(self, listing: ListingDetail, pack_id: str) -> FilterResult:
        """If it is another pack's console after all, let that pack have it: it is opened once."""
        found = self._filter.check_detail(listing, pack_id)
        if found.drop_reason is DropReason.WRONG_MODEL:
            for other in self._packs:
                again = self._filter.check_detail(listing, other)
                if again.passed and again.model_id:
                    return again
        return found

    async def _first_photo_hash(self, listing: ListingDetail, photos: Photos) -> str | None:
        first = listing.photo_urls[:1]
        await self._reader.fetch(first, photos)
        photo = photos.get(first[0]) if first else None
        try:
            return self._deduper.photo_hash(photo) if photo else None
        except ValueError:
            return None

    def _act(
        self,
        listing: ListingDetail,
        reading: Reading,
        trigger: AlertTrigger,
        photos: Photos,
        *,
        event_at: datetime,
        watched_since: datetime | None,
    ) -> None:
        now, decision = self._clock.now(), reading.decision
        model_id = decision.classification.model_id
        if decision.outcome is Outcome.ALERT and model_id:
            photo_url = next(iter(listing.photo_urls), listing.thumbnail_url)
            alert = self._store.create_alert(
                AlertDraft(
                    listing_id=listing.listing_id,
                    trigger=trigger,
                    title=listing.title,
                    url=listing.url,
                    photo_url=photo_url,
                    model_id=model_id,
                    model_name=self._models[model_id].name,
                    decision=decision,
                    price_jpy=listing.price_jpy,
                    shipping=listing.shipping,
                    judged=reading.judged,
                    event_at=event_at,
                    created_at=now,
                )
            )
            self._sender.keep_photo(alert.alert_id, photos.get(photo_url) if photo_url else None)
        if decision.outcome is Outcome.TOO_EXPENSIVE and model_id:
            self._watch(
                WatchEntry(
                    listing_id=listing.listing_id,
                    model_id=model_id,
                    last_total_jpy=decision.total_jpy,
                    added_at=watched_since or now,
                    next_read_at=now + timedelta(hours=self._pace.reread_hours),
                )
            )
        elif watched_since:
            self._store.remove_watch(listing.listing_id)

    # --- re-reads ---------------------------------------------------------------------------

    def _watch(self, entry: WatchEntry) -> None:
        self._store.put_watch(entry, self._pace.reread_max_listings)

    async def _reread(self, entry: WatchEntry) -> None:
        try:
            await self._read_again(entry)
        except Halted:
            raise
        except Exception as e:
            later = self._clock.now() + RETRY_WATCH  # out of the way of the others
            self._watch(entry.model_copy(update={"next_read_at": later}))
            if not isinstance(e, SourceError):
                raise
            _log.info("re-read of %s failed: %s", entry.listing_id, type(e).__name__)

    async def _read_again(self, entry: WatchEntry) -> None:
        stored = self._store.get_stored(entry.listing_id)
        age = self._clock.now() - entry.added_at
        if stored is None or age > timedelta(days=self._config.storage.retention_days):
            self._store.remove_watch(entry.listing_id)
            return
        listing = await self._traffic.ask(self._source.fetch_detail, entry.listing_id)
        if listing is None or listing.status is not ListingStatus.ON_SALE:
            self._store.remove_watch(entry.listing_id)
            return
        now, total = self._clock.now(), total_price_jpy(listing, self._config.deal)
        if total >= entry.last_total_jpy:
            later = now + timedelta(hours=self._pace.reread_hours)
            update = {"next_read_at": later, "last_total_jpy": total}
            self._watch(entry.model_copy(update=update))
            return
        found = self._filter.check_detail(listing, stored.filter_result.pack_id)
        if found.drop_reason is DropReason.PRICE_RANGE:
            found = stored.filter_result  # it fell out of the search range: that is no fault
        record = self._store.get_record(entry.listing_id)
        photo_hash = record.first_photo_hash if record else None
        self._store.save_listing(listing, found, photo_hash, total)
        photos: Photos = {}
        reading = await self._reader.read(listing, found, stored.results, photos)
        # The watch entry changes last: after a crash the drop is found again.
        self._act(
            listing,
            reading,
            AlertTrigger.PRICE_DROP,
            photos,
            event_at=now,
            watched_since=entry.added_at,
        )

    # --- prices and purge, once per JST day ---------------------------------------------------

    def _next_price(self, now: datetime, *, never_known: bool = False) -> str | None:
        """A base model whose sold page is still to be read today."""
        saved = self._saved
        if saved.prices_day != jst_day(now):
            saved.prices_day, saved.prices_done, saved.prices_tries = jst_day(now), [], {}
            self._memory.save()
        if self._requests_left() < PRICE_FLOOR:
            return None
        open_ = [m for m in self._base_models() if self._price_open(m, now)]
        if never_known:
            open_ = [
                m
                for m in open_
                if m not in saved.prices_tries
                and self._store.get_usual(m, PriceKind.NORMAL) is None
            ]
        return min(open_, key=lambda m: saved.prices_tries.get(m, 0), default=None)

    def _base_models(self) -> list[str]:
        return [m.id for m in self._models.values() if m.sold_keywords]

    def _price_open(self, model_id: str, now: datetime) -> bool:
        tries = self._saved.prices_tries.get(model_id, 0)
        return (
            model_id not in self._saved.prices_done
            and tries < MAX_ATTEMPTS
            and (tries == 0 or now >= self._price_retry_at)
        )

    async def _refresh_price(self, model_id: str) -> None:
        pack = next(p for p in self._packs.values() if p.model(model_id))
        keywords = self._models[model_id].sold_keywords or ""
        query = SearchQuery(keywords=keywords, status=ListingStatus.SOLD)
        tries = self._saved.prices_tries
        try:
            page = await self._traffic.ask(self._source.search, query)
        except SourceError as e:
            tries[model_id] = tries.get(model_id, 0) + 1
            self._memory.save()
            self._price_retry_at = self._clock.now() + RETRY_PRICE
            _log.warning("sold page of %s failed: %s", model_id, type(e).__name__)
            return
        tries[model_id] = tries.get(model_id, 0) + 1  # before the rest, in case that fails
        samples = []
        for listing in page.listings:
            if sold := self._filter.classify_sold(listing, pack.id):
                sample = SoldSample(
                    listing_id=listing.listing_id,
                    model_id=sold.model_id,
                    kind=sold.kind,
                    total_jpy=total_price_jpy(listing, self._config.deal),
                    sold_at=listing.sold_at or listing.observed_at,
                )
                samples.append(sample)
        self._pricing.record_sold(samples)
        own = {m.id for m in pack.models if m.variant_of == model_id and m.pricing == "own"}
        for changed in sorted({model_id} | own | {s.model_id for s in samples}):
            self._pricing.refresh(changed)
        self._saved.prices_done.append(model_id)
        self._memory.save()

    def _purge_if_due(self, now: datetime) -> None:
        """After the day's prices, or a day later at most, whatever else is stuck or paused."""
        saved, today = self._saved, jst_day(now)
        if saved.purge_day == today:
            return
        finished = saved.prices_day == today and all(
            m in saved.prices_done or saved.prices_tries.get(m, 0) >= MAX_ATTEMPTS
            for m in self._base_models()
        )
        if finished or saved.purge_day is None or (today - saved.purge_day).days > 1:
            report = self._store.purge(now)
            saved.purge_day = today
            self._memory.save()
            _log.info("purged %d old listings", report.listings_stripped)

    # --- what the owner is told -------------------------------------------------------------

    def _say_started(self) -> None:
        now, told = self._clock.now(), self._saved.started_told_at
        if told and timedelta(0) <= now - told < STARTED_EVERY:
            return
        self._saved.started_told_at = now
        text = "Started."
        if lost := len(self._store.unknown_delivery_alerts()):
            text += f" {lost} earlier alert(s) may not have arrived; they are not sent again."
        self._sender.notice(NoticeKind.STARTED, text)

    def _notice_sleep(self) -> None:
        now, mono = self._clock.now(), self._clock.monotonic()
        before, away = self._seen_wall, now - self._seen_wall
        unseen = away - timedelta(seconds=mono - self._seen_mono)
        self._seen_wall, self._seen_mono = now, mono
        # The monotonic clock may also run on during sleep: then a long nap gives it away.
        if unseen <= SLEPT and away <= self._gap:
            return
        self._watch_from = now
        told = self._saved.woke_told_at
        settings = self._store.global_settings()
        quiet = settings.paused or settings.blocked_reason is not None
        if away > self._gap and not quiet and not (told and now - told < WOKE_EVERY):
            self._saved.woke_told_at = now
            text = (
                f"The Mac slept from {_hour(before)} to {_hour(now)} JST. Catching up; "
                f"alerts over {self._pace.late_after_minutes} minutes old are marked late."
            )
            self._sender.notice(NoticeKind.WOKE_UP, text)

    def _warn_if_no_poll(self, now: datetime) -> None:
        since = max(self._watch_from, self._last_poll or self._watch_from)
        if self._saved.outage_told or now - since <= self._gap:
            return
        self._saved.outage_told = True
        last = f"{_hour(self._last_poll)} JST" if self._last_poll else "the start"
        text = f"No search has worked since {last}: {self._traffic.problem}."
        self._sender.notice(NoticeKind.NO_POLL, text)

    def _warn_if_search_fails(self, key: str, last: datetime | None) -> None:
        """One search that fails for long while the others work would otherwise go unseen."""
        now = self._clock.now()
        others_work = self._last_poll is not None and now - self._last_poll <= self._gap
        since = max(last or self._watch_from, self._watch_from)
        if key in self._saved.searches_told or not others_work or now - since < SEARCH_FAILING:
            return
        self._saved.searches_told.append(key)
        self._sender.notice(NoticeKind.ERROR, f"The search {key} has failed for over an hour.")

    def status(self) -> HealthStatus:
        now, settings = self._clock.now(), self._store.global_settings()
        state = RunState.PAUSED if settings.paused else RunState.RUNNING
        if settings.blocked_reason is not None:
            state = RunState.BLOCKED
        return HealthStatus(
            now=now,
            started_at=self._started_at,
            state=state,
            last_successful_poll_at=self._last_poll,
            last_gap_from=self._saved.gap_from,
            last_gap_to=self._saved.gap_to,
            requests_today=self._limiter.requests_today().count,
            requests_cap=self._pace.max_requests_per_day,
            text_only_reason=self._reader.text_only_reason,
            spend=self._ledger.totals(),
            watch_count=self._store.watch_count(),
            late_alerts_24h=self._store.late_alerts_since(now - timedelta(days=1)),
            undelivered_alerts=len(self._store.pending_alerts()),
            unknown_delivery_alerts=len(self._store.unknown_delivery_alerts()),
        )


def _hour(at: datetime) -> str:
    return at.astimezone(JST).strftime("%H:%M")


def _blocked_text(reason: str) -> str:
    return (
        f"Mercari blocked the app: {reason}. All requests have stopped and will not start again "
        "by themselves. Look at Mercari in your own browser first, then send /pause off. If the "
        "block is reported again at once, restart the app."
    )
