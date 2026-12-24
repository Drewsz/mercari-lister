"""What happens to one listing for one watch: opened, checked, read, decided, and read again."""

import asyncio
import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from contracts.config import Config
from contracts.errors import SourceError
from contracts.interfaces import Clock, Deduper, ListingFilter, PricingEngine, Store
from contracts.models import (
    Alert,
    AlertDraft,
    AlertTrigger,
    DealDecision,
    DealInput,
    DedupStatus,
    DropReason,
    FilterResult,
    JudgeResult,
    ListingDetail,
    ListingRecord,
    ListingStatus,
    ListingSummary,
    MustHaves,
    NoticeKind,
    Outcome,
    RereadEntry,
    StoredListing,
    WatchSpec,
)
from contracts.rules import owner_max_jpy, total_price_jpy
from dealfinder.pipeline.prices import Prices
from dealfinder.pipeline.reach import cheap_enough, highest_price, price_models
from dealfinder.pipeline.reading import Photos, Reader, Reading
from dealfinder.pipeline.schedule import Changed, Schedule
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.shares import Shares
from dealfinder.pipeline.state import Candidate, Memory, Review
from dealfinder.pipeline.traffic import Halted, Traffic, reason

RETRY_LISTING = timedelta(minutes=5)
RETRY_REREAD = timedelta(hours=1)
MAX_ATTEMPTS = 3
FORGET = timedelta(days=1)  # listings that failed, or were over the share
MAX_QUEUE = 1000
REVIEW_AT_ONCE = 50
KEEP_PAGE = timedelta(minutes=10)  # so that watches that overlap share one opened page
MAX_PAGES = 10
MAX_NAMES = 20  # in one notice
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Page:
    listing: ListingDetail
    read_at: datetime
    photos: Photos = field(default_factory=dict)


class Listings:
    def __init__(
        self,
        *,
        traffic: Traffic,
        listing_filter: ListingFilter,
        deduper: Deduper,
        pricing: PricingEngine,
        store: Store,
        config: Config,
        clock: Clock,
        memory: Memory,
        sender: Sender,
        reader: Reader,
        schedule: Schedule,
        shares: Shares,
        prices: Prices,
    ) -> None:
        self._traffic = traffic
        self._filter = listing_filter
        self._deduper = deduper
        self._pricing = pricing
        self._store = store
        self._config = config
        self._clock = clock
        self._memory = memory
        self._saved = memory.saved
        self._sender = sender
        self._reader = reader
        self._schedule = schedule
        self._targets = schedule.targets
        self._shares = shares
        self._prices = prices
        self._reviewing: dict[str, list[str]] = {}  # watch -> listings still to look at
        self._pages: dict[str, Page] = {}
        self._recheck_after: dict[tuple[str, str], datetime] = {}

    # --- the queue --------------------------------------------------------------------------

    def take(
        self,
        listings: Sequence[ListingSummary],
        watch_id: str,
        search: str,
        last: datetime | None,
    ) -> bool:
        """Queue what is new on one page. True if a listing was known before `last`, the last good
        search."""
        now, queue, known = self._clock.now(), self._saved.queue, False
        left = self._saved.left.setdefault(search, {})
        highest: dict[tuple[str | None, bool], int | None] = {}
        before, relook = set(self._saved.shown.get(search, ())), search in self._saved.relook
        # The page has the newest first. What comes below all that was there last time has only
        # moved up because others were sold. After an edit, all below the first of them is old.
        there = [n for n, x in enumerate(listings) if x.listing_id in before]
        new_above = len(listings)
        if last is None:
            new_above = 0
        elif relook:
            new_above = min(there, default=0)
        elif there:
            new_above = max(there)
        for place, listing in enumerate(listings):
            again, price = listing.listing_id in before, listing.price_jpy
            known = known or again
            lowest = left.get(listing.listing_id)
            cheaper = lowest is not None and price < lowest
            new = Candidate(
                listing_id=listing.listing_id,
                watch_id=watch_id,
                search=search,
                at=now if cheaper else min(listing.listed_at or now, now),
                found_at=now,
                price_jpy=price,
                cheaper=cheaper,
                backlog=place >= new_above and not cheaper,
            )
            if waiting := queue.get(new.key):
                known = known or (last is not None and waiting.found_at <= last)
                if waiting.price_jpy is not None and price < waiting.price_jpy:
                    waiting.backlog, waiting.closed = False, False
                    waiting.cheaper, waiting.at = True, now
                waiting.price_jpy = price
            elif self._deduper.is_seen(new.listing_id, watch_id):
                record = self._store.get_record(new.listing_id, watch_id)
                known = known or bool(record and last and record.first_seen_at <= last)
            elif (again or lowest is not None) and not relook and not cheaper:
                left.setdefault(listing.listing_id, price)
            elif (found := self._filter.check_summary(listing, watch_id)).passed:
                new.model_id, new.junk = found.model_id, found.junk
                kind = (new.model_id, new.junk)
                if kind not in highest:
                    highest[kind] = self._highest(watch_id, *kind)
                if _above(price, highest[kind]):
                    left[listing.listing_id] = min(price, lowest or price)
                else:
                    left.pop(listing.listing_id, None)
                    queue[new.key] = new
        self._shorten_queue(now)
        self._memory.save()
        return known

    def _highest(self, watch_id: str, model_id: str | None, junk: bool) -> int | None:
        now = self._clock.now()
        return highest_price(
            self._targets[watch_id],
            model_id,
            junk=junk,
            usual=self._prices.usual,
            expected=lambda model: self._prices.expected(model, now),
            max_percent=self._config.deal.max_percent_of_usual,
        )

    def _looks_cheap(self, c: Candidate) -> bool:
        return cheap_enough(
            self._targets[c.watch_id],
            c.model_id,
            c.price_jpy,
            junk=c.junk,
            usual=self._prices.usual,
            max_percent=self._config.deal.max_percent_of_usual,
        )

    def _leave_dear(self) -> None:
        """Take out of the queue what is out of reach by the prices and rules of now."""
        highest: dict[tuple[str, str | None, bool], int | None] = {}
        dear = []
        for c in self._saved.queue.values():
            if c.trigger or c.price_jpy is None or not self._targets.is_active(c.watch_id):
                continue
            kind = (c.watch_id, c.model_id, c.junk)
            if kind not in highest:
                highest[kind] = self._highest(*kind)
            if _above(c.price_jpy, highest[kind]):
                dear.append(c)
        for c in dear:
            self._leave(c, c.price_jpy or 0)
            del self._saved.queue[c.key]
        if dear:
            self._memory.save()

    def _leave(self, candidate: Candidate, price_jpy: int) -> None:
        """Not again before it gets cheaper, whichever search of the watch shows it."""
        for search in self._targets[candidate.watch_id].searches:
            key = f"{candidate.watch_id}:{search.keywords}"
            self._saved.left.setdefault(key, {})[candidate.listing_id] = price_jpy

    def _shorten_queue(self, now: datetime) -> None:
        """What is old or closed gives way first, then what waits for a price. Of these the watch
        with the most loses its oldest, so that it cannot push the others out."""
        queue = self._saved.queue
        if len(queue) <= MAX_QUEUE:
            return
        waiting = {c.key for c in self._without_price(queue.values(), now)}

        def worth(c: Candidate) -> int:
            return 0 if c.backlog or c.closed else 1 if c.key in waiting else 2

        _log.warning("queue full: %d listings dropped", len(queue) - MAX_QUEUE)
        while len(queue) > MAX_QUEUE:
            least = min(worth(c) for c in queue.values())
            pool = [c for c in queue.values() if worth(c) == least]
            most = Counter(c.watch_id for c in pool).most_common(1)[0][0]
            oldest = min((c for c in pool if c.watch_id == most), key=lambda c: c.at)
            del queue[oldest.key]

    def _ready(self, now: datetime, *, backlog: bool) -> list[Candidate]:
        """Newest first."""
        self._forget_old(now)
        self._leave_dear()
        found = [
            c
            for c in self._saved.queue.values()
            if c.backlog is backlog
            and c.attempts < MAX_ATTEMPTS
            and not (c.not_before and c.not_before > now)
            and self._targets.is_active(c.watch_id)
        ]
        waiting = {c.key for c in self._without_price(found, now)}
        return sorted((c for c in found if c.key not in waiting), key=lambda c: c.at, reverse=True)

    def _without_price(self, candidates: Iterable[Candidate], now: datetime) -> list[Candidate]:
        """Those that could not alert yet, whatever Claude says, while a price may still come
        today."""
        cache: dict[tuple[str, str | None, bool], bool] = {}

        def waits(c: Candidate) -> bool:
            target = self._targets.get(c.watch_id)
            if target is None or c.trigger:
                return False
            models = price_models(target, c.model_id)
            if any(
                owner_max_jpy(target.rules, m, junk=c.junk) is not None or self._prices.known(m)
                for m in models
            ):
                return False
            return any(self._prices.expected(m, now) for m in models)

        found = []
        for c in candidates:
            kind = (c.watch_id, c.model_id, c.junk)
            if c.trigger is None and kind not in cache:
                cache[kind] = waits(c)
            if c.trigger is None and cache[kind]:
                found.append(c)
        return found

    def next_backlog(self, now: datetime) -> Candidate | None:
        """Those that look like a deal first, by turns among the watches; then the newest."""
        opened = self._saved.opened_backlog

        def order(c: Candidate) -> tuple[int, int]:
            if c.watch_id not in self._targets or not self._looks_cheap(c):
                return 1, 0
            return 0, opened[c.watch_id]

        for c in sorted(self._ready(now, backlog=True), key=order):
            begun = c.trigger or self._recent(c.listing_id)
            if begun or self._shares.may_open_backlog(c.watch_id):
                return c
        return None

    def next(self, now: datetime) -> Candidate | None:
        """The newest that may be opened, backlog aside."""
        for c in self._ready(now, backlog=False):
            fresh = now - c.at <= self._schedule.late_after(c.watch_id, now)
            # Over the share it waits for room only while it is fresh. Else a broad watch's old
            # listings would use up the next day's share before the new ones come.
            if not fresh and c.closed:
                continue
            # Work begun before a restart has been counted already.
            if c.trigger or self._recent(c.listing_id) or self._shares.may_open(c.watch_id):
                return c
            self._leave_closed(c)
        return None

    def unopened(self) -> dict[str, int]:
        """By watch: how many wait closed because the watch is over its share."""
        return dict(Counter(c.watch_id for c in self._saved.queue.values() if c.closed))

    def _leave_closed(self, candidate: Candidate) -> None:
        """It stays in the queue: while fresh it may get what the others leave over."""
        if candidate.closed:
            return
        candidate.closed = True
        self._shares.note_too_broad(candidate.watch_id)
        self._memory.save()

    def tell_too_broad(self) -> None:
        found = self._shares.take_too_broad()
        if not found:
            return
        names = ", ".join(f'"{self._targets[i].name}"' for i in found[:MAX_NAMES])
        more = f" and {len(found) - MAX_NAMES} more" if len(found) > MAX_NAMES else ""
        text = (
            f"More listings than today's share of openings: {names}{more}. The newest are opened "
            "first and the rest stay closed. Narrower words or prices help. /status has the counts."
        )
        self._sender.notice(NoticeKind.TOO_BROAD, text)

    def _forget_old(self, now: datetime) -> None:
        old = [
            c.key
            for c in self._saved.queue.values()
            if now - c.found_at > FORGET and (c.closed or c.backlog or c.attempts >= MAX_ATTEMPTS)
        ]
        for key in old:
            del self._saved.queue[key]

    # --- the owner's edits ------------------------------------------------------------------

    def put_down(self, candidates: Iterable[Candidate]) -> None:
        """Drop them because their watch or search has stopped. Should it come back, they count as
        not seen, the one half read included. The caller saves."""
        saved = self._saved
        for c in list(candidates):
            if c.trigger:
                self._store.forget(c.listing_id, c.watch_id)
            for key, ids in saved.shown.items():
                if key.startswith(f"{c.watch_id}:"):
                    if c.backlog:
                        self._look_anew(key)
                    elif c.listing_id in ids:
                        ids.remove(c.listing_id)
            del saved.queue[c.key]

    def _look_anew(self, search: str) -> None:
        if search not in self._saved.relook:
            self._saved.relook.append(search)

    def start_review(self, watch_id: str, change: Review) -> None:
        """The caller saves. Until it is through, nothing else is done."""
        saved = self._saved
        # An edit before this one may not be dealt with yet: the wider of the two counts.
        change = max(change, saved.review.get(watch_id, change), key=list(Review).index)
        saved.review[watch_id] = change
        self._reviewing.pop(watch_id, None)
        entries = self._store.reread_entries(watch_id)
        saved.recheck = [x for x in saved.recheck if x[1] != watch_id]
        saved.recheck += [(e.listing_id, watch_id) for e in entries]
        if change is not Review.MUTES:
            for search in self._targets[watch_id].searches:
                self._look_anew(f"{watch_id}:{search.keywords}")

    def review(self) -> bool:
        """Go through some of the listings that did not alert under the old rules, free of charge.
        False if there is nothing to do. After a crash it starts again: that does no harm."""
        watch_id = next((i for i in self._saved.review if self._targets.is_active(i)), None)
        if watch_id is None:
            return False
        change = self._saved.review[watch_id]
        if watch_id not in self._reviewing:
            self._reviewing[watch_id] = self._store.unalerted(watch_id)
        left = self._reviewing[watch_id]
        for listing_id in left[:REVIEW_AT_ONCE]:
            try:
                if change is Review.WORDS:
                    self._store.forget(listing_id, watch_id)
                else:
                    self._look_again(listing_id, watch_id, mutes_only=change is Review.MUTES)
            except Exception:  # one odd listing must not stop all the work
                _log.exception("could not decide %s again", listing_id)
        del left[:REVIEW_AT_ONCE]
        if not left:
            del self._reviewing[watch_id], self._saved.review[watch_id]
        self._memory.save()
        return True

    def _look_again(self, listing_id: str, watch_id: str, *, mutes_only: bool = False) -> None:
        """An alert goes on the re-read list, so that its page is opened once before it is sent. One
        that was never judged counts as new. The caller saves."""
        stored = self._store.get_stored(listing_id, watch_id)
        record = self._store.get_record(listing_id, watch_id)
        if stored is None or record is None:
            return
        if not _valid_results(stored):
            passes = self._filter.check_detail(stored.detail, watch_id).passed
            if passes and not (mutes_only and stored.filter_result.passed):
                self._store.forget(listing_id, watch_id)
            return
        decision = self._decide_stored(listing_id, watch_id)
        if decision is None or decision.outcome is not Outcome.ALERT:
            return
        now = self._clock.now()
        self._put(
            RereadEntry(
                listing_id=listing_id,
                watch_id=watch_id,
                model_id=decision.classification.model_id or watch_id,
                last_total_jpy=record.last_total_jpy,
                added_at=now,
                next_read_at=now + timedelta(hours=self._config.pace.reread_hours),
            )
        )
        self._saved.recheck.append((listing_id, watch_id))  # this is what opens it now

    def hand_over(self, alert: Alert) -> None:
        """This alert is about to be cancelled. Other watches that found the listing were given it
        in place of their own, so they look again."""
        listing_id, now = alert.listing_id, self._clock.now()
        for target in self._targets.active():
            watch_id = target.watch_id
            new = Candidate(listing_id=listing_id, watch_id=watch_id, at=now, found_at=now)
            record = self._store.get_record(listing_id, watch_id)
            if watch_id == alert.watch_id or new.key in self._saved.queue:
                continue
            if record is None or record.alerted_at or (listing_id, watch_id) in self._saved.recheck:
                continue
            if any(e.listing_id == listing_id for e in self._store.reread_entries(watch_id)):
                continue
            self._look_again(listing_id, watch_id)
            if self._store.get_record(listing_id, watch_id) is None:  # never judged
                new.search = f"{watch_id}:{target.searches[0].keywords}"
                self._saved.queue[new.key] = new
        self._memory.save()

    # --- one new listing --------------------------------------------------------------------

    async def open(self, candidate: Candidate) -> None:
        candidate.attempts += 1  # saved first: it may be the listing that kills the app
        self._memory.save()
        try:
            await self._read_new(candidate)
        except (Halted, Changed, asyncio.CancelledError):
            candidate.attempts -= 1
            self._memory.save()
            raise
        except Exception as e:
            candidate.not_before = self._clock.now() + RETRY_LISTING
            if self._traffic.outage:
                candidate.attempts -= 1
            self._memory.save()
            _log.warning("listing %s failed: %s", candidate.key, reason(e))
            if not isinstance(e, SourceError):
                _log.exception("unexpected")
                self._sender.error(e)
        else:
            self._saved.queue.pop(candidate.key, None)
            self._memory.save()

    async def _read_new(self, candidate: Candidate) -> None:
        """Returns when nothing is left to do for this listing and watch."""
        listing_id, watch_id = candidate.listing_id, candidate.watch_id
        record = self._store.get_record(listing_id, watch_id)
        if record and (candidate.trigger is None or record.alerted_at):
            return  # finished just before a crash
        stamp = self._schedule.stamp(watch_id)
        page = self._recent(listing_id)
        if page is None:
            if candidate.trigger is None:
                self._shares.count_opening(watch_id, backlog=candidate.backlog)
            page = await self._fetch(listing_id)
            self._schedule.check(watch_id, stamp)
        if page is None:
            return
        listing, photos = page.listing, page.photos
        found = self._filter.check_detail(listing, watch_id)
        total = total_price_jpy(listing, self._config.deal)
        photo_hash = record.first_photo_hash if record else None
        if not found.passed:
            self._save(listing, found, photo_hash, total)
            return
        if record is None or candidate.trigger is None:
            if _above(total, self._highest(watch_id, found.model_id, found.junk)):
                self._leave(candidate, listing.price_jpy)  # the caller saves
                return
            photo_hash = await self._first_photo_hash(listing, photos, watch_id, stamp)
            self._schedule.check(watch_id, stamp)
            same = self._deduper.check(listing, watch_id, photo_hash, total)
            if not same.proceed:
                self._save(listing, found, photo_hash, total)
                return
            candidate.trigger = AlertTrigger.NEW_LISTING
            if same.status is DedupStatus.RELIST_CHEAPER:
                candidate.trigger = AlertTrigger.RELIST_CHEAPER
            elif candidate.cheaper:
                candidate.trigger = AlertTrigger.PRICE_DROP
            candidate.possible_relist = same.status is DedupStatus.POSSIBLE_RELIST
            self._memory.save()
        record, results = self._save(listing, found, photo_hash, total)
        reading = await self._reader.read(listing, found, results, photos)
        self._schedule.check(watch_id, stamp)
        self._act(
            listing,
            reading,
            watch_id,
            candidate.trigger or AlertTrigger.NEW_LISTING,
            photos,
            possible_relist=candidate.possible_relist,
            event_at=candidate.at
            if candidate.cheaper
            else listing.listed_at or record.first_seen_at,
        )

    def _save(
        self, listing: ListingDetail, found: FilterResult, photo_hash: str | None, total: int
    ) -> tuple[ListingRecord, tuple[JudgeResult, ...]]:
        """Save the page and give the verdicts that still hold for it. The stored observed_at is
        when this content was first read: a verdict from before then is about another text or other
        photos. So old verdicts stay void also after a crash right here."""
        old = self._store.get_stored(listing.listing_id, found.watch_id)
        same = old is not None and _content(old.detail) == _content(listing)
        if old and same:
            listing = listing.model_copy(update={"observed_at": old.detail.observed_at})
        record = self._store.save_listing(listing, found, photo_hash, total)
        return record, _valid_results(old) if old and same else ()

    def _recent(self, listing_id: str) -> Page | None:
        page = self._pages.get(listing_id)
        age = self._clock.now() - page.read_at if page else KEEP_PAGE
        return page if timedelta(0) <= age < KEEP_PAGE else None

    async def _fetch(self, listing_id: str) -> Page | None:
        listing = await self._traffic.ask(self._traffic.source.fetch_detail, listing_id)
        self._pages.pop(listing_id, None)
        if listing is None:
            return None
        page = self._pages[listing_id] = Page(listing, self._clock.now())
        while len(self._pages) > MAX_PAGES:
            del self._pages[next(iter(self._pages))]
        return page

    async def _first_photo_hash(
        self, listing: ListingDetail, photos: Photos, watch_id: str, stamp: WatchSpec
    ) -> str | None:
        first = listing.photo_urls[:1]
        await self._reader.fetch(first, photos, watch_id, stamp)
        photo = photos.get(first[0]) if first else None
        try:
            return self._deduper.photo_hash(photo) if photo else None
        except ValueError:
            return None

    def _act(
        self,
        listing: ListingDetail,
        reading: Reading,
        watch_id: str,
        trigger: AlertTrigger,
        photos: Photos,
        *,
        event_at: datetime,
        possible_relist: bool = False,
        listed_since: datetime | None = None,
    ) -> None:
        """`listed_since`: added_at of its entry, if it is on the re-read list."""
        now, decision = self._clock.now(), reading.decision
        target = self._targets[watch_id]
        model = target.model(decision.classification.model_id or "")
        if decision.outcome is Outcome.ALERT and model:
            usable = (u for u in listing.photo_urls if photos.get(u))
            photo_url = next(usable, None) or next(iter(listing.photo_urls), listing.thumbnail_url)
            alert = self._store.create_alert(
                AlertDraft(
                    listing_id=listing.listing_id,
                    watch_id=watch_id,
                    watch_name=target.name,
                    trigger=trigger,
                    title=listing.title,
                    url=listing.url,
                    photo_url=photo_url,
                    model_id=model.id,
                    model_name=model.name,
                    decision=decision,
                    price_jpy=listing.price_jpy,
                    shipping=listing.shipping,
                    judged=reading.judged,
                    possible_relist=possible_relist,
                    event_at=event_at,
                    created_at=now,
                )
            )
            if photo_url in photos:  # one that could not be had is not asked for again
                self._sender.keep_photo(alert.alert_id, photos[photo_url])
        if decision.outcome is Outcome.TOO_EXPENSIVE and model:
            self._put(
                RereadEntry(
                    listing_id=listing.listing_id,
                    watch_id=watch_id,
                    model_id=model.id,
                    last_total_jpy=decision.total_jpy,
                    added_at=listed_since or now,
                    next_read_at=now + timedelta(hours=self._config.pace.reread_hours),
                )
            )
        elif listed_since:
            self._store.remove_reread(listing.listing_id, watch_id)

    # --- the re-read list -------------------------------------------------------------------

    def _put(self, entry: RereadEntry) -> None:
        self._store.put_reread(entry, self._config.pace.reread_max_listings)

    def next_reread(self, now: datetime) -> RereadEntry | None:
        due = self._store.due_rereads(now)
        return next((e for e in due if self._targets.is_active(e.watch_id)), None)

    def next_recheck(self, now: datetime) -> tuple[str, str] | None:
        """An entry whose watch was edited."""
        for item in self._saved.recheck:
            later = self._recheck_after.get(item)
            if self._targets.is_active(item[1]) and (later is None or later <= now):
                return item
        return None

    async def recheck(self, item: tuple[str, str]) -> None:
        """Decide again from what is stored, free of charge. Only if that says ALERT is the page
        opened again, because the listing may be gone or changed."""
        listing_id, watch_id = item
        self._recheck_after[item] = self._clock.now() + RETRY_REREAD  # should it fail
        entries = self._store.reread_entries(watch_id)
        entry = next((e for e in entries if e.listing_id == listing_id), None)
        if entry:
            decision = self._decide_stored(listing_id, watch_id)
            outcome = decision.outcome if decision else None
            if outcome is Outcome.ALERT:
                try:
                    if not await self.reread(entry, edited=True):
                        return
                except (Halted, Changed):
                    del self._recheck_after[item]
                    raise
            elif outcome is not Outcome.TOO_EXPENSIVE:
                self._store.remove_reread(listing_id, watch_id)
        del self._recheck_after[item]
        self._saved.recheck = [x for x in self._saved.recheck if x != item]
        self._memory.save()

    def _decide_stored(self, listing_id: str, watch_id: str) -> DealDecision | None:
        stored = self._store.get_stored(listing_id, watch_id)
        if stored is None:
            return None
        found = self._filter.check_detail(stored.detail, watch_id)
        results = _valid_results(stored)
        verdict = results[-1].verdict if results else None
        must_have = self._targets[watch_id].rules.must_have
        if verdict and results[-1].must_have != must_have:
            # It says nothing on the new wishes. Hope for the best; an alert is read again first.
            met = MustHaves.MET if must_have else MustHaves.NONE_ASKED
            verdict = verdict.model_copy(update={"must_haves": met, "unmet": ()})
        deal = DealInput(listing=stored.detail, filter_result=found, verdict=verdict)
        return self._pricing.decide(deal)

    async def reread(self, entry: RereadEntry, *, edited: bool = False) -> bool:
        """False if the page could not be read; it is tried again later."""
        stamp = self._schedule.stamp(entry.watch_id)
        try:
            await self._read_again(entry, edited=edited)
        except (Halted, Changed):
            raise
        except Exception as e:
            later = self._clock.now() + RETRY_REREAD  # out of the way of the others
            # An edit may have emptied the list meanwhile: then it must not come back.
            self._schedule.check(entry.watch_id, stamp)
            self._put(entry.model_copy(update={"next_read_at": later}))
            if not isinstance(e, SourceError):
                raise
            _log.info("re-read of %s failed: %s", entry.listing_id, reason(e))
            return False
        return True

    async def _read_again(self, entry: RereadEntry, *, edited: bool) -> None:
        listing_id, watch_id = entry.listing_id, entry.watch_id
        stamp = self._schedule.stamp(watch_id)
        stored = self._store.get_stored(listing_id, watch_id)
        age = self._clock.now() - entry.added_at
        if stored is None or age > timedelta(days=self._config.storage.retention_days):
            self._store.remove_reread(listing_id, watch_id)
            return
        page = await self._fetch(listing_id)
        self._schedule.check(watch_id, stamp)
        if page is None or page.listing.status is not ListingStatus.ON_SALE:
            self._store.remove_reread(listing_id, watch_id)
            return
        listing = page.listing
        now, total = self._clock.now(), total_price_jpy(listing, self._config.deal)
        fell = total < entry.last_total_jpy
        if not fell and not edited:
            later = now + timedelta(hours=self._config.pace.reread_hours)
            self._put(entry.model_copy(update={"next_read_at": later, "last_total_jpy": total}))
            return
        found = self._filter.check_detail(listing, watch_id)
        if fell and found.drop_reason is DropReason.PRICE_RANGE:
            lowest = min(s.price_min_jpy for s in self._targets[watch_id].searches)
            if listing.price_jpy < lowest:  # it fell out of the search range: that is no fault
                usual_range = listing.model_copy(update={"price_jpy": stored.detail.price_jpy})
                found = self._filter.check_detail(usual_range, watch_id)
        record = self._store.get_record(listing_id, watch_id)
        photo_hash = record.first_photo_hash if record else None
        if listing.photo_urls[:1] != stored.detail.photo_urls[:1]:
            photo_hash = await self._first_photo_hash(listing, page.photos, watch_id, stamp)
            self._schedule.check(watch_id, stamp)
        _, results = self._save(listing, found, photo_hash, total)
        reading = await self._reader.read(listing, found, results, page.photos)
        self._schedule.check(watch_id, stamp)
        # The re-read entry changes last: after a crash the drop is found again.
        self._act(
            listing,
            reading,
            watch_id,
            AlertTrigger.PRICE_DROP if fell else AlertTrigger.NEW_LISTING,
            page.photos,
            event_at=now,
            listed_since=entry.added_at,
        )


def _above(price_jpy: int, highest: int | None) -> bool:
    return highest is not None and price_jpy > highest


def _content(listing: ListingDetail) -> tuple[object, ...]:
    """What a verdict is about."""
    return listing.title, listing.description, listing.condition, listing.photo_urls


def _valid_results(stored: StoredListing) -> tuple[JudgeResult, ...]:
    return tuple(r for r in stored.results if r.judged_at >= stored.detail.observed_at)
