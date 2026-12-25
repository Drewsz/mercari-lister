"""The loop. One task does one small piece of work at a time and then looks again at what matters
most: "Work order" in contracts/README.md."""

import logging
from contextlib import suppress
from datetime import datetime, timedelta

from contracts.config import Config
from contracts.errors import SourceChanged, SourceError, SourceUnavailable
from contracts.interfaces import Clock, RateLimiter, SpendLedger, Store
from contracts.models import HealthStatus, NoticeKind, RunState, SearchQuery, WatchState
from contracts.rules import JST, catch_up_after, jst_day
from dealfinder.pipeline.budget import Budget
from dealfinder.pipeline.days import Days
from dealfinder.pipeline.listings import Listings
from dealfinder.pipeline.prices import Prices
from dealfinder.pipeline.reading import Reader
from dealfinder.pipeline.schedule import Changed, DueSearch, Schedule
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.state import Memory, Review
from dealfinder.pipeline.traffic import Halted, Traffic, reason

LAST_POLL_KEY = "last_successful_poll_at"
TICK_SECONDS = 15.0  # the longest nap, so that edits, /pause and waking up are noticed soon
SLEPT = timedelta(seconds=60)  # wall time that the monotonic clock did not see
RETRY_SEARCH = timedelta(minutes=3)  # the network may only just be back after waking
SEARCH_FAILING = timedelta(hours=1)
STARTED_EVERY = timedelta(hours=1)
WOKE_EVERY = timedelta(hours=4)  # a sleeping Mac wakes briefly many times a night
MAX_FAILED_STEPS = 10  # in a row: give up, so that the app is started again
# With nothing else to do, the pages after the first of each search are read so often, as far as
# after a stop. Not at night, when the owner's pace is slower and few sellers change a price.
FURTHER_EVERY = timedelta(hours=3)
_log = logging.getLogger(__name__)


class DealPipeline:
    def __init__(
        self,
        *,
        traffic: Traffic,
        limiter: RateLimiter,
        ledger: SpendLedger,
        store: Store,
        config: Config,
        clock: Clock,
        memory: Memory,
        schedule: Schedule,
        sender: Sender,
        reader: Reader,
        listings: Listings,
        prices: Prices,
        budget: Budget,
        days: Days,
    ) -> None:
        self._traffic = traffic
        self._limiter = limiter
        self._ledger = ledger
        self._store = store
        self._pace = config.pace
        self._clock = clock
        self._memory = memory
        self._saved = memory.saved
        self._schedule = schedule
        self._targets = schedule.targets
        self._sender = sender
        self._reader = reader
        self._listings = listings
        self._prices = prices
        self._budget = budget
        self._days = days

        self._started_at = clock.now()
        self._seen_wall = self._started_at
        self._seen_mono = clock.monotonic()
        self._watch_from = self._started_at  # "no poll for so long" counts from here at the least
        self._was_off = False  # paused or without a watch since the last successful poll
        last = store.get_state(LAST_POLL_KEY)
        self._last_poll = datetime.fromisoformat(last) if last else None
        self._seen_revision: int | None = None
        self._seen_plan = schedule.plan()
        self._searched = False  # since the last listing that was opened between two searches
        self._more: dict[str, bool] = {}  # by search: its first page was full
        self._further: tuple[str, int] | None = None  # the search and page to go on with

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
        self._follow_edits()
        self._listings.follow_prices()
        if self._listings.review():
            await self._clock.sleep(0)  # let the others run
            return True
        self._notice_sleep()
        self._traffic.follow_block()
        now = self._clock.now()
        settings = self._store.global_settings()
        blocked = settings.blocked_reason
        if (blocked is not None) != self._saved.block_told:
            self._saved.block_told = blocked is not None
            self._memory.save()
            if blocked is not None:
                self._sender.notice(NoticeKind.BLOCKED, _blocked_text(blocked))
        idle = not self._targets.active()
        if settings.paused or idle or blocked is not None:
            self._watch_from = now
            self._was_off = self._was_off or settings.paused or idle
        else:
            self._warn_if_no_poll(now)
        self._note_stops()
        self._purge_if_due(now)
        if (text := self._days.morning()) and not (settings.paused or idle):
            self._sender.notice(NoticeKind.DAILY, text)
        await self._sender.deliver(alerts=not settings.paused)
        if not self._traffic.is_open or not self._targets.active():
            return False
        try:
            return await self._work()
        except (Halted, Changed):
            return True  # look again at once: a block has to be told, an edit followed

    async def _work(self) -> bool:
        now, listings = self._clock.now(), self._listings
        due = self._schedule.due(now, self._saved.attempts, self._saved.retries)
        if due:
            # After a stop all searches are due at once, and their pages take many minutes. A deal
            # that one of them shows does not wait for the rest: one listing between two searches.
            # Only then: on a busy day it would slow the searches down for everybody.
            last = self._saved.searches.get(due[0].key)
            gap = last is not None and self._is_gap(due[0].watch_id, last, now)
            if not gap or not await self._open_between(now):
                await self._search(due[0])
                self._searched = True
        elif self._traffic.outage or not self._budget.has_room():
            return False
        # Listings wait for the first usual price: without one they could not alert.
        elif job := self._prices.next(now, unknown=True):
            await self._prices.read(job)
        # Both alert if the page confirms what is known: they do not wait for their hour.
        elif fallen := listings.next_fallen(now):
            await listings.read_fallen(fallen)
        elif item := listings.next_recheck(now):
            await listings.recheck(item)
        elif followed := listings.next_followed(now):
            await listings.follow(followed)
        elif self._budget.hour_has_room(urgent=True) and (fresh := listings.next(now, urgent=True)):
            await listings.open(fresh)
        elif not self._budget.hour_has_room():
            return False
        elif candidate := listings.next(now):
            await listings.open(candidate)
        elif job := self._prices.next(now):
            await self._prices.read(job)
        elif entry := listings.next_reread(now):
            await listings.reread(entry)
        # Nothing waits. The rest of the hour's requests goes to a more thorough look, unless a
        # search is about to be due: it must not find the one lane taken.
        elif self._is_night(now) or not self._budget.idle_has_room() or self._nap() < TICK_SECONDS:
            return False
        elif further := self._next_further(now):
            self._days.idled()
            await self._search_further(*further)
        elif entry := listings.next_close(now):
            self._days.idled()
            await listings.reread(entry)
        else:
            return False
        return True

    async def _open_between(self, now: datetime) -> bool:
        """False if nothing urgent waits, or the last thing done was such an opening."""
        budget = self._budget
        if not self._searched or self._traffic.outage or not budget.has_room():
            return False
        fresh = self._listings.next(now, urgent=True) if budget.hour_has_room(urgent=True) else None
        if fresh is None:
            return False
        self._searched = False
        await self._listings.open(fresh)
        return True

    def _is_night(self, now: datetime) -> bool:
        hour, pace = now.astimezone(JST).hour, self._pace
        return pace.night_start_hour_jst <= hour < pace.night_end_hour_jst

    def _next_further(self, now: datetime) -> tuple[str, int] | None:
        """The search whose further pages were not read for longest, and the page to read."""
        if self._further is None:
            read = self._saved.further
            due = [
                key
                for key in self._schedule.searches()
                if self._more.get(key) and not (key in read and now - read[key] < FURTHER_EVERY)
            ]
            if not due:
                return None
            key = min(due, key=lambda k: (k in read, read.get(k, now)))
            read[key] = now  # saved first, so that restarts do not read them more often
            self._memory.save()
            self._further = (key, 2)
        return self._further

    async def _search_further(self, key: str, number: int) -> None:
        self._further = None
        found = self._schedule.searches().get(key)
        if found is None:
            return
        watch_id, search = found
        stamp = self._schedule.stamp(watch_id)
        query = SearchQuery(
            keywords=search.keywords,
            price_min_jpy=search.price_min_jpy,
            price_max_jpy=search.price_max_jpy,
            page=number,
        )
        try:
            page = await self._traffic.ask(self._traffic.source.search, query)
        except (SourceError, ValueError) as e:
            _log.info("page %d of search %s failed: %s", number, key, reason(e))
            return
        self._schedule.check(watch_id, stamp)
        self._listings.take_further(page.listings, watch_id, key)
        if page.has_more and number < self._pace.catch_up_max_pages:
            self._further = (key, number + 1)

    def _nap(self) -> float:
        now = self._clock.now()
        if not self._traffic.is_open:
            return TICK_SECONDS
        starts = [
            self._schedule.next_at(
                watch_id, now, self._saved.attempts.get(key), self._saved.retries.get(key)
            )
            for key, (watch_id, _) in self._schedule.searches().items()
        ]
        left = (min(starts, default=now) - now).total_seconds()
        return min(TICK_SECONDS, left) if left > 0 else TICK_SECONDS

    # --- the owner's edits ------------------------------------------------------------------

    def _follow_edits(self) -> None:
        plan = self._schedule.plan()
        if plan != self._seen_plan:
            self._seen_plan = plan
            self._watch_from = self._clock.now()  # the time without a poll counts anew
        revision = self._store.watches_revision()
        if revision == self._seen_revision:
            return
        saved = self._saved
        for watch in self._store.watches():
            watch_id = watch.watch_id
            if watch.state is not WatchState.ACTIVE:
                self._listings.put_down(c for c in saved.queue.values() if c.watch_id == watch_id)
                continue
            spec = watch.spec.model_dump(mode="json", exclude={"name", "priority"})
            known = saved.specs.get(watch_id)
            if known is not None and known != spec:
                change = _compare(known, spec)
                self._listings.start_review(watch_id, change)
                if change is Review.WORDS:
                    self._prices.forget(watch_id)  # without a pack, the watch is its own model
            saved.specs[watch_id] = spec
        kept = {f"{i}:{s.keywords}" for i, t in self._targets.items() for s in t.searches}
        for by_search in (
            saved.searches, saved.attempts, saved.retries, saved.shown, saved.left, saved.further
        ):  # fmt: skip
            for key in by_search.keys() - kept:
                del by_search[key]
        saved.crowded = [k for k in saved.crowded if k in kept]
        saved.usual = {k: v for k, v in saved.usual.items() if k.split(":")[0] in self._targets}
        self._listings.put_down(
            c for c in saved.queue.values() if c.search not in kept and c.watch_id in self._targets
        )
        saved.relook = [k for k in saved.relook if k in kept]
        saved.searches_told = [k for k in saved.searches_told if k in kept]
        saved.recheck = [x for x in saved.recheck if x[1] in self._targets]
        saved.fallen = [x for x in saved.fallen if x[1] in self._targets]
        saved.followed = {k: f for k, f in saved.followed.items() if f.watch_id in self._targets}
        self._memory.save()
        for alert in self._sender.stopped():
            self._listings.hand_over(alert)  # first, so that a crash in between loses nothing
            self._sender.cancel(alert)
        self._seen_revision = revision

    # --- searches ---------------------------------------------------------------------------

    async def _search(self, due: DueSearch) -> None:
        key, watch_id, search = due.key, due.watch_id, due.search
        stamp = self._schedule.stamp(watch_id)
        now = self._clock.now()
        last = self._saved.searches.get(key)
        # A gap stays open until all its pages were read, so a failure on page 3 loses nothing.
        # Without a gap too: if page 1 shows nothing known, more was listed than it holds.
        pages = self._pace.catch_up_max_pages if last else 1
        attempts, retries = self._saved.attempts, self._saved.retries
        before, retry = attempts.get(key), retries.pop(key, None)
        # After a long sleep the retry falls together with the next poll, which may have its own.
        regular = before is None or now - before >= self._schedule.interval(watch_id, now)
        attempts[key] = now
        self._memory.save()
        shown: list[str] = []
        try:
            for number in range(1, pages + 1):
                if number > 1 and self._budget.spare() <= 0:
                    break  # the searches still to come today need the rest
                query = SearchQuery(
                    keywords=search.keywords,
                    price_min_jpy=search.price_min_jpy,
                    price_max_jpy=search.price_max_jpy,
                    page=number,
                )
                try:
                    page = await self._traffic.ask(
                        self._traffic.source.search, query, due_search=True
                    )
                except SourceChanged:
                    if number == 1:
                        raise
                    break  # trying again would not help
                self._poll_worked()
                self._schedule.check(watch_id, stamp)
                shown = shown or [x.listing_id for x in page.listings]
                if number == 1:
                    self._more[key] = page.has_more
                if self._listings.take(page.listings, watch_id, key, last) or not page.has_more:
                    break
        except (Halted, Changed):
            # Not made, or to be made again under the new rules: it is due as before.
            del attempts[key]
            if before:
                attempts[key] = before
            if retry:
                retries[key] = retry
            self._memory.save()
            raise
        except Exception as e:
            _log.warning("search %s failed: %s", key, reason(e))
            if isinstance(e, SourceUnavailable) and regular:
                retries[key] = self._clock.now() + RETRY_SEARCH  # once; then the next poll
                self._memory.save()
            if not isinstance(e, SourceError):
                _log.exception("unexpected")
                self._sender.error(e)
            self._warn_if_search_fails(due, last)
            return
        self._saved.searches[key] = now
        self._saved.shown[key] = shown
        left = self._saved.left.get(key, {})
        self._saved.left[key] = {i: price for i, price in left.items() if i in shown}
        self._saved.relook = [k for k in self._saved.relook if k != key]
        if key in self._saved.searches_told:
            self._saved.searches_told.remove(key)
        self._memory.save()

    def _is_gap(self, watch_id: str, last: datetime, now: datetime) -> bool:
        interval = max(self._schedule.interval(watch_id, at) for at in (last, now))
        return now - last > catch_up_after(interval)

    def _poll_worked(self) -> None:
        now, last = self._clock.now(), self._last_poll
        self._last_poll = now
        self._store.set_state(LAST_POLL_KEY, now.isoformat())
        if last and not self._was_off and now - last > self._schedule.silence_limit(last, now):
            self._saved.gap_from, self._saved.gap_to = last, now
        self._was_off = False
        if self._saved.outage_told:
            self._saved.outage_told = False
            self._sender.notice(NoticeKind.RECOVERED, "Searches work again. Catching up.")

    # --- once per JST day -------------------------------------------------------------------

    def _purge_if_due(self, now: datetime) -> None:
        """After the day's prices, or a day later at most, whatever else is stuck or paused."""
        saved, today = self._saved, jst_day(now)
        if saved.purge_day == today:
            return
        overdue = saved.purge_day is None or (today - saved.purge_day).days > 1
        if overdue or self._prices.finished(now):
            report = self._store.purge(now)
            saved.purge_day = today
            self._memory.save()
            _log.info("purged %d old listings", report.listings_stripped)

    # --- what the owner is told -------------------------------------------------------------

    def _say_started(self) -> None:
        now, saved, settings = self._clock.now(), self._saved, self._store.global_settings()
        last, expected = self._last_poll, saved.stop is None and self._targets.active()
        if last and expected and settings.blocked_reason is not None:
            self._note_stops(last)  # blocked before the start
        elif last and expected and now - last > self._schedule.silence_limit(last, now):
            self._days.stopped(last, now, "the app was not running")
        lost = len(self._store.unknown_delivery_alerts())
        blocked, more = settings.blocked_reason, max(0, lost - saved.lost_told)
        saved.lost_told = lost
        text = "Started."
        if blocked is not None:
            text = f"Started, but still stopped: Mercari refused ({blocked}). {_HOW_TO_RESUME}"
        elif settings.paused:
            text += " The app is still paused. /resume starts it."
        elif not self._targets.active():
            text += " No watch is active, so nothing is searched for."
        if more:
            text += f" {more} earlier alert(s) may not have arrived; they are not sent again."
        # A crash loop must not fill the chat, and a short absence is not worth a word.
        told = saved.started_told_at
        if told and timedelta(0) <= now - told < STARTED_EVERY and text == saved.started_text:
            return
        seen = max((t for t in (told, self._last_poll) if t), default=None)
        bad = blocked is not None or more
        if not bad and seen and timedelta(0) <= now - seen < STARTED_EVERY:
            return
        saved.started_told_at, saved.started_text = now, text
        self._sender.notice(NoticeKind.STARTED, text)

    def _note_stops(self, since: datetime | None = None) -> None:
        """For the report: what keeps the searches from running now, or since then."""
        settings, cause = self._store.global_settings(), None
        if settings.blocked_reason is not None:
            cause = f"Mercari refused a request: {settings.blocked_reason}"
        elif settings.paused:
            cause = "paused by you"
        elif not self._targets.active():
            pass
        elif self._traffic.exhausted:
            cause = "the day's requests were used up"
        elif self._traffic.outage:
            cause, since = self._traffic.problem, self._traffic.failing_since
        elif self._saved.outage_told:
            cause, since = self._traffic.problem, self._last_poll
        self._days.follow(cause, since)

    def _notice_sleep(self) -> None:
        now, mono = self._clock.now(), self._clock.monotonic()
        before, away = self._seen_wall, now - self._seen_wall
        unseen = away - timedelta(seconds=mono - self._seen_mono)
        self._seen_wall, self._seen_mono = now, mono
        long = away > self._schedule.silence_limit(before, now)
        # The monotonic clock may also run on during sleep: then a long nap gives it away.
        if unseen <= SLEPT and not long:
            return
        self._watch_from = now
        if self._saved.stop is None and self._targets.active():
            self._days.stopped(before, now, "the Mac slept")
        told = self._saved.woke_told_at
        works = self._traffic.is_open and self._targets.active()
        if long and works and not (told and now - told < WOKE_EVERY):
            self._saved.woke_told_at = now
            text = (
                f"The Mac slept from {_hour(before)} to {_hour(now)} JST. Catching up; "
                "older finds are marked late."
            )
            self._sender.notice(NoticeKind.WOKE_UP, text)

    def _warn_if_no_poll(self, now: datetime) -> None:
        since = max(self._watch_from, self._last_poll or self._watch_from)
        if self._saved.outage_told or now - since <= self._schedule.silence_limit(since, now):
            return
        self._saved.outage_told = True
        last = f"{_hour(self._last_poll)} JST" if self._last_poll else "the start"
        text = f"No search has worked since {last}: {self._traffic.problem}."
        self._sender.notice(NoticeKind.NO_POLL, text)

    def _warn_if_search_fails(self, due: DueSearch, last: datetime | None) -> None:
        """One search that fails for long while the others work would otherwise go unseen."""
        now = self._clock.now()
        since = max(last or self._watch_from, self._watch_from)
        others_work = self._last_poll is not None and self._last_poll > since
        long = max(SEARCH_FAILING, 3 * self._schedule.interval(due.watch_id, now))
        if due.key in self._saved.searches_told or not others_work or now - since < long:
            return
        self._saved.searches_told.append(due.key)
        name = self._targets[due.watch_id].name if due.watch_id in self._targets else due.watch_id
        text = f'The search "{due.search.keywords}" of the watch "{name}" keeps failing.'
        self._sender.notice(NoticeKind.ERROR, text)

    def status(self) -> HealthStatus:
        now, settings = self._clock.now(), self._store.global_settings()
        active = len(self._targets.active())
        state = RunState.RUNNING if active else RunState.IDLE
        if settings.paused:
            state = RunState.PAUSED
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
            reread_count=self._store.reread_count(),
            late_alerts_24h=self._store.late_alerts_since(now - timedelta(days=1)),
            undelivered_alerts=len(self._store.pending_alerts()),
            unknown_delivery_alerts=len(self._store.unknown_delivery_alerts()),
            active_watches=active,
            poll_plan=self._schedule.plan(),
            today=self._days.report(),
            blocked_reason=settings.blocked_reason,
        )


def _compare(old: dict[str, object], new: dict[str, object]) -> Review:
    changed = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
    if changed & {"phrases", "pack_id"}:
        return Review.WORDS
    return Review.MUTES if changed == {"muted_models"} else Review.RULES


def _hour(at: datetime) -> str:
    return at.astimezone(JST).strftime("%H:%M")


def _blocked_text(reason: str) -> str:
    return f"Mercari blocked the app: {reason}. {_HOW_TO_RESUME}"


_HOW_TO_RESUME = (
    "Nothing more is asked of Mercari until you allow it. Open Mercari in your own browser first; "
    "if it works there, send /resume."
)
