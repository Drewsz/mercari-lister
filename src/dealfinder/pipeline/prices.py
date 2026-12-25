"""Usual prices: one sold page a day for each model that an active watch can alert on."""

import logging
from datetime import datetime, timedelta

from contracts.config import DealConfig
from contracts.errors import SourceError
from contracts.interfaces import Clock, ListingFilter, PricingEngine, Store
from contracts.models import ListingStatus, PriceKind, SearchQuery, SoldSample
from contracts.rules import jst_day, sold_total_jpy
from contracts.watches import PriceJob, Targets
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.state import Memory
from dealfinder.pipeline.traffic import Halted, Traffic, reason

RETRY = timedelta(minutes=10)
MAX_TRIES = 3
MAX_TITLE = 200  # characters of a sold title that are kept
STALE = timedelta(hours=36)  # so that a busy day cannot put the daily pages off for ever
_log = logging.getLogger(__name__)


class Prices:
    def __init__(
        self,
        *,
        traffic: Traffic,
        listing_filter: ListingFilter,
        pricing: PricingEngine,
        store: Store,
        targets: Targets,
        deal: DealConfig,
        clock: Clock,
        memory: Memory,
        sender: Sender,
    ) -> None:
        self._traffic = traffic
        self._filter = listing_filter
        self._pricing = pricing
        self._store = store
        self._targets = targets
        self._deal = deal
        self._clock = clock
        self._memory = memory
        self._sender = sender
        self._saved = memory.saved

    def next(self, now: datetime, *, unknown: bool = False) -> PriceJob | None:
        """`unknown`: only models without a usual price, because listings may wait for it, or with
        an old one."""
        self._new_day(now)
        retry_at = self._saved.prices_retry_at or now
        jobs = [j for j in self._open_jobs() if self._tries(j) == 0 or now >= retry_at]
        if unknown:
            jobs = [j for j in jobs if not self.known(j.model_id) or self._stale(j.model_id, now)]
        return min(jobs, key=self._tries, default=None)

    def known(self, price_model: str) -> bool:
        return self.usual(price_model, PriceKind.NORMAL) is not None

    def _stale(self, price_model: str, now: datetime) -> bool:
        found = self._store.get_usual(price_model, PriceKind.NORMAL)
        return found is not None and now - found.computed_at > STALE

    def usual(self, price_model: str, kind: PriceKind) -> int | None:
        found = self._store.get_usual(price_model, kind)
        return found.median_jpy if found else None

    def expected(self, price_model: str, now: datetime) -> bool:
        """Its sold page is still to be read today."""
        self._new_day(now)
        return any(price_model in (j.model_id, *j.refresh) for j in self._open_jobs())

    def finished(self, now: datetime) -> bool:
        """Nothing more to do today."""
        self._new_day(now)
        return not self._open_jobs()

    def forget(self, model_id: str) -> None:
        """Its price was deleted with an edit: read it again today."""
        if self._store.get_usual(model_id, PriceKind.NORMAL) is None:
            self._saved.prices_tries.pop(model_id, None)
            self._saved.prices_done = [m for m in self._saved.prices_done if m != model_id]

    async def read(self, job: PriceJob) -> None:
        tries = self._saved.prices_tries
        query = SearchQuery(keywords=job.sold_keywords, status=ListingStatus.SOLD)
        before = self._tries(job)
        # Saved first, whatever happens: restarts must not add tries or hurry them.
        tries[job.model_id] = before + 1
        self._saved.prices_retry_at = self._clock.now() + RETRY
        self._memory.save()
        try:
            page = await self._traffic.ask(self._traffic.source.search, query)
        except Halted:
            tries[job.model_id] = before
            self._memory.save()
            raise
        except Exception as e:
            _log.warning("sold page of %s failed: %s", job.model_id, reason(e))
            if self._traffic.outage:  # that says nothing about this page
                tries[job.model_id] = before
                self._memory.save()
            if not isinstance(e, SourceError):
                # Not a failed step: a restart would not help, and it would search again.
                _log.exception("unexpected")
                self._sender.error(e)
            return
        if job not in self._targets.price_jobs():
            return  # the watch was changed meanwhile: these may be another product's prices
        samples = [
            SoldSample(
                listing_id=listing.listing_id,
                model_id=sold.model_id,
                kind=sold.kind,
                total_jpy=sold_total_jpy(listing, self._deal),
                seen_sold_at=listing.observed_at,
                title=listing.title[:MAX_TITLE],
            )
            for listing in page.listings
            if (sold := self._filter.classify_sold(listing, job.watch_id))
        ]
        self._pricing.record_sold(samples)
        # What an earlier day took for a sample and the rules of today leave out. The page changes
        # little from day to day, so this is how old mistakes go.
        target = self._targets[job.watch_id]
        kept = {(s.listing_id, s.model_id) for s in samples}
        dropped = set()
        for model_id in (*(m.id for m in target.models), *(e.id for e in target.extras)):
            gone = [x.listing_id for x in page.listings if (x.listing_id, model_id) not in kept]
            if self._store.drop_sold(gone, [model_id]):
                dropped.add(model_id)
        if dropped:
            _log.info("sold page of %s: earlier samples of %s left out", job.model_id, dropped)
        for model_id in sorted({*job.refresh, *(s.model_id for s in samples), *dropped}):
            self._pricing.refresh(model_id)
        self._saved.prices_done.append(job.model_id)
        self._memory.save()

    def _open_jobs(self) -> list[PriceJob]:
        return [
            j
            for j in self._targets.price_jobs()
            if j.model_id not in self._saved.prices_done and self._tries(j) < MAX_TRIES
        ]

    def _tries(self, job: PriceJob) -> int:
        return self._saved.prices_tries.get(job.model_id, 0)

    def _new_day(self, now: datetime) -> None:
        saved = self._saved
        if saved.prices_day != jst_day(now):
            saved.prices_day, saved.prices_done, saved.prices_tries = jst_day(now), [], {}
            self._memory.save()
