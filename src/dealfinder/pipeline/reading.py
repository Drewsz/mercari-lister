"""Photos, the two reads by Claude, and the decision."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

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
)
from contracts.rules import jst_day
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.traffic import Traffic

JUDGE_SECONDS = 240.0  # real time, the wrapper's own back-off included
Photos = dict[str, Photo | None]  # by URL; None = could not be had
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reading:
    decision: DealDecision
    judged: bool


class Reader:
    def __init__(
        self,
        judge: Judge | None,
        pricing: PricingEngine,
        store: Store,
        traffic: Traffic,
        sender: Sender,
        ai: AIConfig,
        clock: Clock,
    ) -> None:
        self._judge = judge
        self._pricing = pricing
        self._store = store
        self._traffic = traffic
        self._sender = sender
        self._limits = {
            ReadStage.FIRST: ai.first_read.max_photos,
            ReadStage.SECOND: ai.second_read.max_photos,
        }
        self._clock = clock
        self._capped: dict[ReadStage, date] = {}
        self._unavailable = False

    @property
    def text_only_reason(self) -> str | None:
        if self._judge is None:
            return "no Claude key"
        if jst_day(self._clock.now()) in self._capped.values():
            return "the daily AI cap is reached"
        return "Claude is unavailable" if self._unavailable else None

    async def read(
        self,
        listing: ListingDetail,
        found: FilterResult,
        results: Sequence[JudgeResult],
        photos: Photos,
    ) -> Reading:
        """Reads that are already in `results` are not paid for again."""
        done = {r.stage: r.verdict for r in results}
        verdict = done.get(ReadStage.SECOND) or done.get(ReadStage.FIRST)
        if verdict is None:
            verdict = await self._ask(listing, found, photos, ReadStage.FIRST)
        decision = self._decide(listing, found, verdict)
        if (
            decision.outcome is Outcome.ALERT
            and verdict is not None
            and ReadStage.SECOND not in done
        ):
            second = await self._ask(listing, found, photos, ReadStage.SECOND)
            decision = self._decide(listing, found, second or verdict, unconfirmed=second is None)
        return Reading(decision, judged=verdict is not None)

    async def fetch(self, urls: Sequence[str], photos: Photos) -> None:
        """Add the missing ones to `photos`. A photo that fails is left out."""
        for url in urls:
            if url in photos:
                continue
            photos[url] = None
            try:
                photos[url] = await self._traffic.ask(self._traffic.source.fetch_photo, url)
            except (SourceError, ValueError) as e:
                _log.info("a photo was left out: %s", type(e).__name__)
                if self._traffic.outage:
                    return

    def _decide(
        self,
        listing: ListingDetail,
        found: FilterResult,
        verdict: JudgeVerdict | None,
        *,
        unconfirmed: bool = False,
    ) -> DealDecision:
        return self._pricing.decide(
            DealInput(
                listing=listing, filter_result=found, verdict=verdict, unconfirmed=unconfirmed
            )
        )

    async def _ask(
        self, listing: ListingDetail, found: FilterResult, photos: Photos, stage: ReadStage
    ) -> JudgeVerdict | None:
        """None = no answer. Once the day's cap stops a stage, its photos are not fetched either."""
        if self._judge is None or self._capped.get(stage) == jst_day(self._clock.now()):
            return None
        urls = listing.photo_urls[: self._limits[stage]]
        await self.fetch(urls, photos)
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
            return None
        except (AIUnavailable, TimeoutError):
            self._unavailable = True
            self._sender.text_only("Claude is unavailable")
            return None
        except (AIError, ValueError) as e:
            _log.warning("%s read of %s failed: %s", stage, listing.listing_id, type(e).__name__)
            return None
        self._unavailable = False
        self._store.save_result(result)
        return result.verdict
