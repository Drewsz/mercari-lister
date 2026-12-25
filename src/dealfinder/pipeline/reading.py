"""Photos, the two reads by Claude, and the decision."""

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from contracts.config import AIConfig
from contracts.errors import AIError, AIUnavailable, BudgetExceeded, SourceError
from contracts.interfaces import Clock, Judge, PricingEngine, Store
from contracts.models import (
    DealDecision,
    DealInput,
    FilterResult,
    JudgeResult,
    JudgeVerdict,
    ListingDetail,
    Outcome,
    Photo,
    ReadStage,
    WatchSpec,
    Works,
)
from contracts.rules import jst_day
from dealfinder.pipeline.budget import Budget
from dealfinder.pipeline.schedule import Schedule
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.state import Glances
from dealfinder.pipeline.traffic import Traffic, reason

TELL_FAILING = timedelta(minutes=10)  # shorter gaps are the network, and it comes back
TELL_FAILURES = 3
JUDGE_SECONDS = 90.0  # real time, the wrapper's own back-off included
Photos = dict[str, Photo | None]  # by URL; None = could not be had
_GIVE_UP_AFTER = 2  # photos in a row; the source takes a third unusable answer for a block
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reading:
    decision: DealDecision
    judged: bool
    works: Works | None  # as the last read says


class NoAnswer(Exception):
    """Claude could not be reached for the first read: try again later."""


class Reader:
    def __init__(
        self,
        judge: Judge | None,
        pricing: PricingEngine,
        store: Store,
        traffic: Traffic,
        sender: Sender,
        schedule: Schedule,
        budget: Budget,
        glances: Glances,
        ai: AIConfig,
        clock: Clock,
    ) -> None:
        self._judge = judge
        self._pricing = pricing
        self._store = store
        self._traffic = traffic
        self._sender = sender
        self._schedule = schedule
        self._budget = budget
        self._glances = glances
        self._limits = {
            ReadStage.FIRST: ai.first_read.max_photos,
            ReadStage.SECOND: ai.second_read.max_photos,
        }
        self._clock = clock
        self._capped: dict[ReadStage, date] = {}
        self._failing_since: datetime | None = None
        self._failures = 0

    @property
    def text_only_reason(self) -> str | None:
        if self._judge is None:
            return "no Claude key"
        if jst_day(self._clock.now()) in self._capped.values():
            return "the daily AI cap is reached"
        return "Claude is unavailable" if self._is_failing() else None

    def _is_failing(self) -> bool:
        since = self._failing_since
        long = since is not None and self._clock.now() - since >= TELL_FAILING
        return long and self._failures >= TELL_FAILURES

    async def read(
        self,
        listing: ListingDetail,
        found: FilterResult,
        results: Sequence[JudgeResult],
        photos: Photos,
        *,
        may_alert: bool,
        last_try: bool,
    ) -> Reading:
        """Reads that are already in `results` are not paid for again, unless the owner's
        must-haves have changed since. Raises Changed if he edits the watch meanwhile, and
        NoAnswer if the first read has to wait, unless this is the `last_try`: then the text has to
        do. `may_alert`: by its price. Else one photo is enough for the first read, and if that
        alerts all the same it is read again with all of them."""
        watch_id = found.watch_id
        stamp = self._schedule.stamp(watch_id)
        must_have = self._schedule.targets[watch_id].rules.must_have
        # An attempt to steer the reader stays known, even if a later read is taken in by it.
        steered = any(r.verdict.instructions_in_listing for r in results)
        results = [r for r in results if r.must_have == must_have]
        done = {r.stage: r.verdict for r in results}
        key = (listing.listing_id, watch_id)
        if may_alert and key in self._glances:
            done.pop(ReadStage.FIRST, None)
        verdict = done.get(ReadStage.SECOND) or done.get(ReadStage.FIRST)
        confirmed = ReadStage.SECOND in done
        if verdict is None:
            verdict = await self._first(
                listing, found, photos, stamp, steered, full=may_alert, last_try=last_try
            )
        elif steered:
            verdict = verdict.model_copy(update={"instructions_in_listing": True})
        decision = self._decide(listing, found, verdict, second_read=confirmed)
        if verdict is None or confirmed:
            return Reading(decision, verdict is not None, verdict.works if verdict else None)
        if key in self._glances and self._worth_more(listing, found, verdict, decision):
            steered = steered or verdict.instructions_in_listing
            verdict = await self._first(
                listing, found, photos, stamp, steered, full=True, last_try=last_try
            )
            decision = self._decide(listing, found, verdict)
        if verdict is not None and self._worth_more(listing, found, verdict, decision):
            second = None
            if self._budget.take_second_read(watch_id):
                steered = steered or verdict.instructions_in_listing
                with suppress(NoAnswer):
                    second = await self._ask(
                        listing, found, photos, ReadStage.SECOND, stamp, steered
                    )
            if second is not None:
                verdict = second
                decision = self._decide(listing, found, second, second_read=True)
            elif decision.outcome is Outcome.ALERT:
                decision = self._decide(listing, found, verdict, unconfirmed=True)
        return Reading(decision, verdict is not None, verdict.works if verdict else None)

    def _worth_more(
        self,
        listing: ListingDetail,
        found: FilterResult,
        verdict: JudgeVerdict,
        decision: DealDecision,
    ) -> bool:
        """Whether a further read could lead to an alert: it alerts as it is, or the seller calls
        it junk in words that may only mean "no returns" (FilterResult.as_is) and it would alert
        as a working unit. The second read then decides which it is; without it, it stays junk."""
        if decision.outcome is Outcome.ALERT:
            return True
        if not found.as_is:
            return False
        return self._decide(listing, found, verdict, second_read=True).outcome is Outcome.ALERT

    async def _first(
        self,
        listing: ListingDetail,
        found: FilterResult,
        photos: Photos,
        stamp: WatchSpec,
        steered: bool,
        *,
        full: bool,
        last_try: bool,
    ) -> JudgeVerdict | None:
        key, stage = (listing.listing_id, found.watch_id), ReadStage.FIRST
        glance = not full and len(listing.photo_urls) > 1
        if glance:
            self._glances.add(key)  # first, so that a crash cannot make it pass for a full read
        limit = 1 if glance else None
        try:
            verdict = await self._ask(listing, found, photos, stage, stamp, steered, limit)
        except NoAnswer:
            if not last_try:
                raise
            return None
        if verdict is not None and not glance:
            self._glances.discard(key)
        return verdict

    async def fetch(
        self, urls: Sequence[str], photos: Photos, watch_id: str, stamp: WatchSpec
    ) -> None:
        """Add the missing ones to `photos`. A photo that fails is left out, and after two in a row
        so are the others of the listing. Raises Changed before the next one once the watch is
        paused, deleted or edited."""
        for url in urls:
            if url in photos:
                continue
            last = list(photos.values())[-_GIVE_UP_AFTER:]
            if len(last) == _GIVE_UP_AFTER and not any(last):
                return
            self._schedule.check(watch_id, stamp)
            try:
                photos[url] = await self._traffic.ask(self._traffic.source.fetch_photo, url)
            except (SourceError, ValueError) as e:
                photos[url] = None
                _log.info("a photo was left out: %s", reason(e))
                if self._traffic.outage:
                    return

    def _decide(
        self,
        listing: ListingDetail,
        found: FilterResult,
        verdict: JudgeVerdict | None,
        *,
        unconfirmed: bool = False,
        second_read: bool = False,
    ) -> DealDecision:
        return self._pricing.decide(
            DealInput(
                listing=listing,
                filter_result=found,
                verdict=verdict,
                unconfirmed=unconfirmed,
                second_read=second_read,
            )
        )

    async def _ask(
        self,
        listing: ListingDetail,
        found: FilterResult,
        photos: Photos,
        stage: ReadStage,
        stamp: WatchSpec,
        steered: bool,
        limit: int | None = None,
    ) -> JudgeVerdict | None:
        """None = no usable answer, and there will be none. Once the day's cap stops a stage, its
        photos are not fetched either."""
        if self._judge is None or self._capped.get(stage) == jst_day(self._clock.now()):
            return None
        urls = listing.photo_urls[: limit or self._limits[stage]]
        await self.fetch(urls, photos, found.watch_id, stamp)
        self._schedule.check(found.watch_id, stamp)
        images = [p for url in urls if (p := photos.get(url))]
        try:
            async with asyncio.timeout(JUDGE_SECONDS):
                result = await self._judge.judge(listing, found, images, stage)
        except BudgetExceeded:
            self._capped[stage] = jst_day(self._clock.now())
            self._sender.text_only(
                "The daily AI cap is reached"
                if stage is ReadStage.FIRST
                else "The daily AI cap leaves no room for second reads"
            )
            self._schedule.check(found.watch_id, stamp)
            return None
        except (AIUnavailable, TimeoutError):
            self._failing_since = self._failing_since or self._clock.now()
            self._failures += 1
            if self._is_failing():
                self._sender.text_only("Claude is unavailable")
            self._schedule.check(found.watch_id, stamp)
            raise NoAnswer from None
        except KeyError:  # the watch was deleted
            self._schedule.check(found.watch_id, stamp)
            raise
        except (AIError, ValueError) as e:
            _log.warning("%s read of %s failed: %s", stage, listing.listing_id, type(e).__name__)
            self._schedule.check(found.watch_id, stamp)
            return None
        self._failing_since, self._failures = None, 0
        if steered:
            verdict = result.verdict.model_copy(update={"instructions_in_listing": True})
            result = result.model_copy(update={"verdict": verdict})
        self._store.save_result(result)  # paid for, so kept even if the watch has changed
        self._schedule.check(found.watch_id, stamp)
        return result.verdict
