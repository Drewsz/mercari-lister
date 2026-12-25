"""What happens to one listing for one watch: opened, checked, read, decided, and read again."""

import asyncio
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from contracts.config import Config
from contracts.errors import SourceError
from contracts.interfaces import Clock, Deduper, ListingFilter, PricingEngine, Store
from contracts.matching import looks_like_extra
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
    NearMiss,
    NoticeKind,
    Outcome,
    ReadStage,
    RereadEntry,
    StoredListing,
    WatchSpec,
    Works,
)
from contracts.rules import owner_max_jpy, total_price_jpy
from dealfinder.pipeline.days import Days, Fate
from dealfinder.pipeline.prices import Prices
from dealfinder.pipeline.reach import (
    MARGIN_PERCENT,
    alert_price,
    deal_price,
    price_models,
    reach_price,
    surely_junk,
)
from dealfinder.pipeline.reading import NoAnswer, Photos, Reader, Reading
from dealfinder.pipeline.schedule import Changed, Schedule
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.state import Candidate, Followed, Glances, Memory, Review
from dealfinder.pipeline.traffic import Halted, Traffic, reason

RETRY_LISTING = timedelta(minutes=5)
RETRY_REREAD = timedelta(hours=1)
MAX_ATTEMPTS = 3
MAX_UNANSWERED = 3  # times a listing waits for Claude, before its text has to do
NEW_FOR = timedelta(hours=3)  # then a listing waits with the old ones, unless it looks like a deal
GONE_AFTER = timedelta(days=1)  # without being on its search page
NEAR_PERCENT = 140  # of the price at which it would alert: worth reading again
MAX_QUEUE = 1000
REVIEW_AT_ONCE = 50
KEEP_PAGE = timedelta(minutes=10)  # so that watches that overlap share one opened page
MAX_PAGES = 10
# When the page of a listing that alerted is opened again, counted from the alert.
FOLLOW_AFTER = tuple(timedelta(hours=h) for h in (1, 4, 12, 24))
FOLLOW_UNTIL = timedelta(days=2)  # after a long stop: too late, and its text may be purged
_WORKS: dict[Works | None, str] = {
    Works.YES: "works",
    Works.NO: "does not work",
    Works.UNTESTED: "untested",
    Works.UNCLEAR: "unclear if it works",
}
# What the day's report says of a listing that did not alert.
_FATES: dict[Outcome, Fate] = {
    Outcome.REJECTED: "not_wanted",
    Outcome.SWITCHED_OFF: "not_wanted",
    Outcome.MUTED: "not_wanted",
    Outcome.TOO_EXPENSIVE: "too_dear",
    Outcome.UNKNOWN_MODEL: "no_price",
    Outcome.NOT_ENOUGH_DATA: "no_price",
}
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
        days: Days,
        glances: Glances,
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
        self._days = days
        self._glances = glances
        self._prices = prices
        self._reviewing: dict[str, list[str]] = {}  # watch -> listings still to look at
        self._pages: dict[str, Page] = {}
        self._recheck_after: dict[tuple[str, str], datetime] = {}
        self._unanswered: Counter[tuple[str, str]] = Counter()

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
            again, real = listing.listing_id in before, listing.price_jpy
            # Per unit of a lot, and less its extras: what the search-page rules compare.
            price = reach_price(self._targets[watch_id], listing.title, real, self._prices.usual)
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
                extra=looks_like_extra(self._targets[watch_id], listing.title),
                seen_at=now,
            )
            if waiting := queue.get(new.key):
                known = known or (last is not None and waiting.found_at <= last)
                if waiting.price_jpy is not None and price < waiting.price_jpy:
                    waiting.backlog, waiting.cheaper, waiting.at = False, True, now
                waiting.price_jpy, waiting.seen_at = price, now
                waiting.extra = new.extra  # the rule may have changed with an update
            elif self._deduper.is_seen(new.listing_id, watch_id):
                record = self._store.get_record(new.listing_id, watch_id)
                known = known or bool(record and last and record.first_seen_at <= last)
                if (lowest is None or cheaper) and record and self._has_fallen(real, record):
                    left[listing.listing_id] = price  # so that it is read again only once
                    self._saved.fallen.append((listing.listing_id, watch_id))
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
        """A listing dearer than this is out of reach. None = nothing is."""
        price = self._alerts_up_to(watch_id, model_id, junk)
        return None if price is None else price * 100 // MARGIN_PERCENT

    def _alerts_up_to(self, watch_id: str, model_id: str | None, junk: bool) -> int | None:
        now = self._clock.now()
        return alert_price(
            self._targets[watch_id],
            model_id,
            junk=junk,
            usual=self._prices.usual,
            expected=lambda model: self._prices.expected(model, now),
            max_percent=self._config.deal.max_percent_of_usual,
        )

    def _has_fallen(self, price_jpy: int, record: ListingRecord) -> bool:
        """It was opened at a higher price and would alert at this one, by what is known of it."""
        if record.alerted_at or price_jpy >= record.last_total_jpy:
            return False
        stored = self._store.get_stored(record.listing_id, record.watch_id)
        if stored is None or price_jpy >= stored.detail.price_jpy:  # the total has the shipping too
            return False
        now = stored.detail.model_copy(update={"price_jpy": price_jpy})
        return self._may_alert(stored.model_copy(update={"detail": now}))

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
        """What is opened last gives way first, then what waits for a price, deals at the very end.
        Of these the watch with the most loses the one not seen for longest, so that it cannot push
        the others out."""
        queue = self._saved.queue
        if len(queue) <= MAX_QUEUE:
            return
        waiting = {c.key for c in self._without_price(queue.values(), now)}
        deal = self._deals()
        pools: dict[int, list[Candidate]] = {}
        for c in queue.values():
            soon = deal(c) or c.trigger
            rank = 3 if soon else 1 if c.key in waiting else 2 if _is_new(c, now) else 0
            pools.setdefault(rank, []).append(c)
        _log.warning("queue full: %d listings dropped", len(queue) - MAX_QUEUE)
        for _, pool in sorted(pools.items()):
            while pool and len(queue) > MAX_QUEUE:
                most = Counter(c.watch_id for c in pool).most_common(1)[0][0]
                oldest = min(
                    (c for c in pool if c.watch_id == most), key=lambda c: (c.seen_at or c.at, c.at)
                )
                pool.remove(oldest)
                del queue[oldest.key]

    def _deals(self) -> Callable[[Candidate], bool]:
        """Tells whether a listing has become cheaper or would alert by its title and price. One
        that looks like an extra is cheap for that reason."""
        prices: dict[tuple[str, str | None, bool], int | None] = {}

        def looks(c: Candidate) -> bool:
            if c.extra or c.watch_id not in self._targets:
                return False
            kind = (c.watch_id, c.model_id, c.junk)
            if kind not in prices:
                prices[kind] = deal_price(
                    self._targets[c.watch_id],
                    c.model_id,
                    junk=c.junk,
                    usual=self._prices.usual,
                    max_percent=self._config.deal.max_percent_of_usual,
                )
            limit = prices[kind]
            cheap = limit is not None and c.price_jpy is not None and c.price_jpy <= limit
            return c.cheaper or cheap

        return looks

    def _ready(self, now: datetime) -> list[Candidate]:
        self._forget_gone(now)
        self._leave_dear()
        found = [
            c
            for c in self._saved.queue.values()
            if c.attempts < MAX_ATTEMPTS
            and not (c.not_before and c.not_before > now)
            and self._targets.is_active(c.watch_id)
        ]
        waiting = {c.key for c in self._without_price(found, now)}
        return [c for c in found if c.key not in waiting]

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

    def next(self, now: datetime, *, urgent: bool = False) -> Candidate | None:
        """What was begun is finished first. Then the watch with the fewest openings today has its
        turn: its deals by the look of them, then its other new ones, the newest first. The rest
        waits until no watch has any of these. `urgent`: only what was begun and new deals, which
        others may buy any minute."""
        ready = self._ready(now)
        if begun := [c for c in ready if c.trigger or self._recent(c.listing_id)]:
            return max(begun, key=lambda c: c.at)
        deal = self._deals()
        if urgent:
            # Not for a watch far above the average: it would use up the later hours of the others.
            active = [t.watch_id for t in self._targets.active()]
            most = 2 * sum(self._days.openings(i) for i in active) / max(1, len(active))
            pool = [
                c
                for c in ready
                if deal(c) and _is_new(c, now) and self._days.openings(c.watch_id) <= most
            ]
        else:
            pool = [c for c in ready if deal(c) or _is_new(c, now)] or ready
        if not pool:
            return None
        turn = min({c.watch_id for c in pool}, key=lambda i: (self._days.openings(i), i))
        return max((c for c in pool if c.watch_id == turn), key=lambda c: (deal(c), c.at))

    def _forget_gone(self, now: datetime) -> None:
        """Counted up to the last good search: while none works, nothing can be seen."""
        queue, searches = self._saved.queue, self._saved.searches
        for c in list(queue.values()):
            if c.seen_at is None:  # queued by an earlier version
                c.seen_at = now
            if not c.trigger and searches.get(c.search, c.seen_at) - c.seen_at > GONE_AFTER:
                del queue[c.key]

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
        if not self._may_alert(stored):
            return
        decision = self._decide_stored(stored)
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
                new.search, new.seen_at = f"{watch_id}:{target.searches[0].keywords}", now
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
        except NoAnswer:
            candidate.attempts -= 1
            candidate.not_before = self._clock.now() + RETRY_LISTING
            self._memory.save()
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
            self._days.opened(candidate.watch_id)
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
            page = await self._fetch(listing_id)
            self._schedule.check(watch_id, stamp)
        if page is None:
            return
        listing, photos = page.listing, page.photos
        found = self._filter.check_detail(listing, watch_id)
        total = total_price_jpy(listing, self._config.deal)
        photo_hash = record.first_photo_hash if record else None
        if not found.passed:
            if found.drop_reason is DropReason.PRICE_RANGE:
                self._days.count(watch_id, "too_dear")
            elif found.drop_reason is not DropReason.NOT_ON_SALE:
                self._days.count(watch_id, "not_wanted")
            self._save(listing, found, photo_hash, total)
            return
        if record is None or candidate.trigger is None:
            target = self._targets[watch_id]
            reach = reach_price(target, listing.title, total, self._prices.usual)
            if _above(reach, self._highest(watch_id, found.model_id, surely_junk(found))):
                self._leave(candidate, reach - (total - listing.price_jpy))  # the caller saves
                self._days.count(watch_id, "too_dear")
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
        wait = (self._clock.now() - candidate.found_at).total_seconds() / 60
        _log.info("%s read %.0f minutes after a search showed it", candidate.key, wait)
        record, results = self._save(listing, found, photo_hash, total)
        reading = await self._read(listing, found, results, photos)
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

    async def _read(
        self,
        listing: ListingDetail,
        found: FilterResult,
        results: Sequence[JudgeResult],
        photos: Photos,
    ) -> Reading:
        key = (listing.listing_id, found.watch_id)
        last_try = self._unanswered[key] >= MAX_UNANSWERED
        limit = self._alerts_up_to(found.watch_id, found.model_id, found.junk)
        try:
            reading = await self._reader.read(
                listing,
                found,
                results,
                photos,
                may_alert=not _above(total_price_jpy(listing, self._config.deal), limit),
                last_try=last_try,
            )
        except NoAnswer:
            self._unanswered[key] += 1
            raise
        del self._unanswered[key]
        return reading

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
        """None if it is gone, or was refused before: only the owner lifts a block, and the same
        page would bring the next one."""
        if listing_id in self._saved.refused:
            return None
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
                    works=reading.works,
                    condition=listing.condition,
                    listed_at=listing.listed_at,
                )
            )
            if alert.created_at == now and alert.watch_id == watch_id:  # not an earlier one
                self._days.alerted(watch_id, listing.url)
                _log.info(
                    "alert %d: listed %s, event %s", alert.alert_id, listing.listed_at, event_at
                )
                followed = Followed(
                    listing_id=listing.listing_id,
                    watch_id=watch_id,
                    model_name=model.name,
                    total_jpy=decision.total_jpy,
                    works=reading.works,
                    alerted_at=now,
                    next_at=now + FOLLOW_AFTER[0],
                )
                self._saved.followed[followed.key] = followed
            if photo_url in photos:  # one that could not be had is not asked for again
                self._sender.keep_photo(alert.alert_id, photos[photo_url])
        line = self._alert_price(decision, watch_id)
        if model and line is not None and _is_near(decision, line):
            total = decision.total_jpy
            miss = NearMiss(
                watch_id=watch_id,
                model_name=model.name,
                total_jpy=total,
                alert_at_jpy=line,
                url=listing.url,
            )
            self._days.miss(miss)
            self._put(
                RereadEntry(
                    listing_id=listing.listing_id,
                    watch_id=watch_id,
                    model_id=model.id,
                    last_total_jpy=total,
                    added_at=listed_since or now,
                    next_read_at=now + timedelta(hours=self._config.pace.reread_hours),
                )
            )
        elif listed_since:
            self._store.remove_reread(listing.listing_id, watch_id)
        if listed_since is None and (fate := _FATES.get(decision.outcome)):
            self._days.count(watch_id, fate)
        self._memory.save()

    def _alert_price(self, decision: DealDecision, watch_id: str) -> int | None:
        """The highest total at which it would have alerted."""
        rules, prices = self._targets[watch_id].rules, []
        usual = decision.usual.median_jpy if decision.usual else None
        worth = usual if decision.worth_jpy is None else decision.worth_jpy
        if worth is not None:
            percent = rules.percent_of_usual or self._config.deal.max_percent_of_usual
            prices.append(worth * percent // 100)
        if decision.owner_max_jpy is not None:
            prices.append(decision.owner_max_jpy)
        return max(prices, default=None)

    # --- after an alert ---------------------------------------------------------------------

    def next_followed(self, now: datetime) -> Followed | None:
        followed = self._saved.followed
        for key in [k for k, f in followed.items() if now - f.alerted_at > FOLLOW_UNTIL]:
            del followed[key]  # saved with the next change; until then it is only dropped again
        due = (f for f in followed.values() if f.next_at <= now)
        return next((f for f in due if self._targets.is_active(f.watch_id)), None)

    async def follow(self, followed: Followed) -> None:
        """Tell the owner if the listing no longer reads as the alert said."""
        now, key = self._clock.now(), followed.key
        later = (followed.alerted_at + after for after in FOLLOW_AFTER)
        following = next((at for at in later if at > now), None)
        try:
            goes_on = await self._read_followed(followed)
        except (Halted, Changed):
            raise
        except Exception as e:
            waits = RETRY_LISTING if isinstance(e, NoAnswer) else RETRY_REREAD
            followed.next_at = now + waits
            self._memory.save()
            if not isinstance(e, SourceError | NoAnswer):
                raise
            _log.info("a look back at %s failed: %s", followed.listing_id, reason(e))
            return
        if goes_on and following:
            followed.next_at = following
        else:
            self._saved.followed.pop(key, None)
        self._memory.save()

    async def _read_followed(self, followed: Followed) -> bool:
        """False if there is nothing more to follow. Claude is asked only if the seller has
        changed the listing or written a comment."""
        listing_id, watch_id = followed.listing_id, followed.watch_id
        stamp = self._schedule.stamp(watch_id)
        record = self._store.get_record(listing_id, watch_id)
        if record is None:
            return False
        page = await self._fetch(listing_id)
        self._schedule.check(watch_id, stamp)
        if page is None or page.listing.status is not ListingStatus.ON_SALE:
            return False
        listing = page.listing
        found = self._filter.check_detail(listing, watch_id)
        total = total_price_jpy(listing, self._config.deal)
        _, results = self._save(listing, found, record.first_photo_hash, total)
        # Compared, not only looked for: a crash before the notice must not lose it.
        if found.passed and results and results[-1].verdict.works == followed.works:
            return True
        works, good = None, False
        if found.passed:
            reading = await self._read(listing, found, results, page.photos)
            self._schedule.check(watch_id, stamp)
            if not reading.judged:
                return True
            works, good = reading.works, reading.decision.outcome is Outcome.ALERT
        if good and works == followed.works:
            return True
        self._sender.notice(
            NoticeKind.FOLLOW_UP, _changed_text(followed, works, listing.url, good=good)
        )
        followed.works = works
        return good

    # --- the re-read list -------------------------------------------------------------------

    def _put(self, entry: RereadEntry) -> None:
        self._store.put_reread(entry, self._config.pace.reread_max_listings)

    def next_reread(self, now: datetime) -> RereadEntry | None:
        """The others that are due have become too dear for the list, and leave it."""
        for entry in self._store.due_rereads(now):
            if not self._targets.is_active(entry.watch_id):
                continue
            if self._is_worth_it(entry) or self._unanswered[entry.listing_id, entry.watch_id]:
                return entry
            self._store.remove_reread(entry.listing_id, entry.watch_id)
        return None

    def _is_worth_it(self, entry: RereadEntry) -> bool:
        stored = self._store.get_stored(entry.listing_id, entry.watch_id)
        if stored is None:
            return False
        decision = self._decide_stored(stored)
        line = self._alert_price(decision, entry.watch_id)
        return self._may_alert(stored) or _is_near(decision, line)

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
            stored = self._store.get_stored(listing_id, watch_id)
            outcome = self._decide_stored(stored).outcome if stored else None
            if stored and self._may_alert(stored):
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

    def next_fallen(self, now: datetime) -> tuple[str, str] | None:
        for item in self._saved.fallen:
            later = self._recheck_after.get(item)
            if self._targets.is_active(item[1]) and (later is None or later <= now):
                return item
        return None

    async def read_fallen(self, item: tuple[str, str]) -> None:
        """A search page shows it cheaper than when it was opened."""
        listing_id, watch_id = item
        now, record = self._clock.now(), self._store.get_record(listing_id, watch_id)
        entries = self._store.reread_entries(watch_id)
        entry = next((e for e in entries if e.listing_id == listing_id), None)
        if entry is None and record:
            entry = RereadEntry(
                listing_id=listing_id,
                watch_id=watch_id,
                model_id=watch_id,
                last_total_jpy=record.last_total_jpy,
                added_at=now,
                next_read_at=now,
            )
        wanted = record is not None and record.alerted_at is None
        if entry and wanted and not await self.reread(entry):
            waits = RETRY_LISTING if self._unanswered[item] else RETRY_REREAD
            self._recheck_after[item] = self._clock.now() + waits
            return
        self._recheck_after.pop(item, None)
        self._saved.fallen = [x for x in self._saved.fallen if x != item]
        self._memory.save()

    def _decide_stored(self, stored: StoredListing) -> DealDecision:
        """What the rules of now say of it, free of charge."""
        watch_id = stored.filter_result.watch_id
        found = self._filter.check_detail(stored.detail, watch_id)
        results = _valid_results(stored)
        verdict = results[-1].verdict if results else None
        must_have = self._targets[watch_id].rules.must_have
        if verdict and results[-1].must_have != must_have:
            # It says nothing on the new wishes. Hope for the best; an alert is read again first.
            met = MustHaves.MET if must_have else MustHaves.NONE_ASKED
            verdict = verdict.model_copy(update={"must_haves": met, "unmet": ()})
        second = bool(results) and results[-1].stage is ReadStage.SECOND
        deal = DealInput(
            listing=stored.detail, filter_result=found, verdict=verdict, second_read=second
        )
        return self._pricing.decide(deal)

    def _may_alert(self, stored: StoredListing) -> bool:
        """By what is stored. A verdict on one photo does not count: then the text decides, or the
        price alone if the text names no model."""
        key = (stored.detail.listing_id, stored.filter_result.watch_id)
        if key not in self._glances:
            return self._decide_stored(stored).outcome is Outcome.ALERT
        outcome = self._decide_stored(stored.model_copy(update={"results": ()})).outcome
        if outcome is not Outcome.UNKNOWN_MODEL:
            return outcome is Outcome.ALERT
        found = self._filter.check_detail(stored.detail, key[1])
        limit = self._alerts_up_to(key[1], found.model_id, found.junk)
        total = total_price_jpy(stored.detail, self._config.deal)
        return found.passed and limit is not None and total <= limit

    async def reread(self, entry: RereadEntry, *, edited: bool = False) -> bool:
        """False if the page could not be read; it is tried again later."""
        stamp = self._schedule.stamp(entry.watch_id)
        try:
            await self._read_again(entry, edited=edited)
        except (Halted, Changed):
            raise
        except Exception as e:
            waits = RETRY_LISTING if isinstance(e, NoAnswer) else RETRY_REREAD
            later = self._clock.now() + waits  # out of the way of the others
            # An edit may have emptied the list meanwhile: then it must not come back.
            self._schedule.check(entry.watch_id, stamp)
            self._put(entry.model_copy(update={"next_read_at": later}))
            if not isinstance(e, SourceError | NoAnswer):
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
        # The usual price may have risen since: then the same price is a deal now.
        if not fell and not edited and not self._may_alert(stored):
            if self._is_worth_it(entry):
                later = now + timedelta(hours=self._config.pace.reread_hours)
                self._put(entry.model_copy(update={"next_read_at": later, "last_total_jpy": total}))
            else:
                self._store.remove_reread(listing_id, watch_id)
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
        reading = await self._read(listing, found, results, page.photos)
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


def _changed_text(followed: Followed, works: Works | None, url: str, *, good: bool) -> str:
    """No word of the seller's in it."""
    lines = [
        f"Changed since the alert: {followed.model_name}, ¥{followed.total_jpy:,}.",
        "The seller has edited the listing or written a comment."
        if followed.works
        else "Claude could not read it then and has read it now.",
    ]
    was, now = _WORKS.get(followed.works), _WORKS.get(works)
    if now and now != was:
        lines.append(f"Now: {now}." + (f" The alert said: {was}." if was else ""))
    lines.append("Still a deal at this price." if good else "By your rules it is no longer a deal.")
    return "\n".join([*lines, url])


def _above(price_jpy: int, highest: int | None) -> bool:
    return highest is not None and price_jpy > highest


def _content(listing: ListingDetail) -> tuple[object, ...]:
    """What a verdict is about. Of the comments only the seller's: others only ask."""
    said = tuple(c.text for c in listing.comments if c.by_seller)
    return listing.title, listing.description, listing.condition, listing.photo_urls, said


def _valid_results(stored: StoredListing) -> tuple[JudgeResult, ...]:
    return tuple(r for r in stored.results if r.judged_at >= stored.detail.observed_at)


def _is_new(c: Candidate, now: datetime) -> bool:
    return not c.backlog and not c.extra and now - c.at <= NEW_FOR


def _is_near(decision: DealDecision, line: int | None) -> bool:
    """Too dear, but not by much."""
    if decision.outcome is not Outcome.TOO_EXPENSIVE or line is None:
        return False
    return decision.total_jpy * 100 <= line * NEAR_PERCENT
