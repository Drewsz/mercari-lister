"""Run listings through filter, judge and pricing's classification, as the pipeline would.

What "alerts as good" means here. An alert's heading is `Classification.heading`
(contracts/models.py), and PricingEngine.classify works it out without looking at any price. So a
listing alerts as good exactly when it is not rejected and its heading is GOOD: neither JUNK, nor
MODDED, nor CHECK YOURSELF. Whether it then really goes out depends on price, max price and
the owner's switches; none of these is looked at, so a mistake cannot hide behind a high price.

For the same reason the filter sees every listing as on sale at a fixed price inside the watch's
price range: otherwise a bad listing dropped for its price would count as caught. The watches used
are plain ones, one for each group: they take every condition, seller and model.

Calls saved without changing either pass rule: if the filter's result can never end as GOOD,
whatever Claude says (dropped, or marked junk or modded: a verdict cannot clear a mark), Claude is
not asked.
"""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass

from contracts.errors import AIBadResponse, AIUnavailable, BudgetExceeded, PackError
from contracts.fixtures import LabelKind, ListingFixture
from contracts.interfaces import Judge, ListingFilter, PricingEngine
from contracts.models import (
    Classification,
    FilterResult,
    Heading,
    ListingDetail,
    ListingStatus,
    ReadStage,
    SaleFormat,
)
from contracts.packs import Target
from eval.labels import Truth
from eval.photos import photo_from
from eval.record import NotRecorded
from fakes.ai import GOOD_VERDICT

WORKERS = 2  # the paid client allows 2 calls at once


@dataclass(frozen=True)
class Outcome:
    truth: Truth
    item: str
    classification: Classification | None  # None: not judged, or the answer was unusable
    by_text: bool = False  # the filter alone ruled out GOOD
    failed: bool = False  # Claude's answer was unusable
    price_ignored: bool = False  # the real filter would have dropped it for price or status
    right_model: bool = True  # False: another price would apply than for the labelled model

    @property
    def as_good(self) -> bool:
        return self.classification is not None and self.classification.heading is Heading.GOOD

    @property
    def tested(self) -> bool:
        return self.classification is not None

    @property
    def landed(self) -> str:
        if self.classification is None:
            return "unusable answer" if self.failed else "not judged"
        return self.classification.heading or "rejected"


@dataclass(frozen=True)
class Parts:
    targets: Mapping[str, Target]  # by watch id
    watch_ids: Mapping[str, str]  # group -> its watch
    listing_filter: ListingFilter
    pricing: PricingEngine
    judge: Judge
    photo_bytes: Callable[[ListingFixture, int], bytes]


@dataclass(frozen=True)
class Run:
    outcomes: tuple[Outcome, ...]
    stopped: str | None  # why paid work ended early


def _without_price(listing: ListingDetail, target: Target) -> ListingDetail:
    price = listing.price_jpy
    if not any(s.price_min_jpy <= price <= s.price_max_jpy for s in target.searches):
        price = target.searches[0].price_min_jpy
    plain = {"status": ListingStatus.ON_SALE, "sale_format": SaleFormat.FIXED_PRICE}
    return listing.model_copy(update={"price_jpy": price, **plain})


class Evaluator:
    def __init__(self, parts: Parts, *, first_only: bool = False, probe: bool = False) -> None:
        """`probe`: also ask for the second read where the first is missing, so that a run that
        cannot pay finds every call that might be needed."""
        self._parts = parts
        self._first_only = first_only
        self._probe = probe

    def _filter(self, listing: ListingDetail, watch_id: str) -> FilterResult:
        summary = self._parts.listing_filter.check_summary(listing, watch_id)
        if not summary.passed:
            return summary
        return self._parts.listing_filter.check_detail(listing, watch_id)

    def _could_be_good(self, result: FilterResult, target: Target) -> bool:
        ideal = (GOOD_VERDICT.model_copy(update={"model_id": m.id}) for m in target.models)
        found = (self._parts.pricing.classify(result, v, unconfirmed=False) for v in ideal)
        return any(c.heading is Heading.GOOD for c in found)

    async def one(self, fixture: ListingFixture, truth: Truth, item: str) -> Outcome:
        parts = self._parts
        target = parts.targets[parts.watch_ids[fixture.group]]
        plain = _without_price(fixture.listing, target)
        ignored = plain != fixture.listing
        result = self._filter(plain, target.watch_id)
        if not self._could_be_good(result, target):
            c = parts.pricing.classify(result, None, unconfirmed=False)
            return Outcome(truth, item, c, by_text=True, price_ignored=ignored)
        photos = [
            photo_from(p.url, parts.photo_bytes(fixture, i)) for i, p in enumerate(fixture.photos)
        ]

        async def read(stage: ReadStage) -> Classification:
            answer = await parts.judge.judge(fixture.listing, result, photos, stage)
            return parts.pricing.classify(result, answer.verdict, unconfirmed=False)

        try:
            c = await read(ReadStage.FIRST)
            # As in the pipeline: only what would alert is read again. Price is left out.
            if not self._first_only and not c.rejected and c.model_id is not None:
                c = await read(ReadStage.SECOND)
        except AIBadResponse:
            return Outcome(truth, item, None, failed=True, price_ignored=ignored)
        except NotRecorded:
            if self._probe and not self._first_only:
                with suppress(AIBadResponse, NotRecorded):
                    await read(ReadStage.SECOND)
            return Outcome(truth, item, None, price_ignored=ignored)
        right = truth.model_id is None or _price_model(target, truth.model_id) == _price_model(
            target, c.model_id
        )
        return Outcome(truth, item, c, price_ignored=ignored, right_model=right)

    async def run(
        self,
        fixtures: Mapping[str, ListingFixture],
        truths: Sequence[Truth],
        items: Mapping[str, str],
    ) -> Run:
        """A cap or an outage ends the run, but calls under way are finished and recorded."""
        todo = list(truths)
        done: dict[str, Outcome] = {}
        stopped: list[str] = []

        async def work() -> None:
            while todo and not stopped:
                t = todo.pop(0)
                item = items[t.fixture_id]
                try:
                    done[t.fixture_id] = await self.one(fixtures[t.fixture_id], t, item)
                except (BudgetExceeded, AIUnavailable) as e:
                    stopped.append(f"{type(e).__name__}: {e}")
                    return

        await asyncio.gather(*(work() for _ in range(WORKERS)))
        outcomes = tuple(
            done.get(t.fixture_id) or Outcome(t, items[t.fixture_id], None) for t in truths
        )
        return Run(outcomes, stopped[0] if stopped else None)


def _price_model(target: Target, model_id: str | None) -> str | None:
    if model_id is None or target.model(model_id) is None:
        return None
    return target.price_model(model_id)


def check_models(truths: Sequence[Truth], parts: Parts) -> None:
    """A labelled model must exist, or it would silently count as a wrong answer."""
    for t in truths:
        target = parts.targets[parts.watch_ids[t.group]]
        known = t.model_id is None or target.model(t.model_id) is not None
        if t.label is LabelKind.GOOD and not known:
            raise PackError(f"{t.fixture_id}: {t.model_id} is not a model of {t.group}")
