"""Everything joined up: the quickest way to a test."""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from contracts.config import Config
from contracts.models import PriceKind, SpendScope
from contracts.packs import Pack
from contracts.watches import Targets
from fakes.ai import FakeJudge, FakeLedger, FakePaidAI, FakeWatchParser
from fakes.clock import FakeClock
from fakes.data import fake_config, fake_packs, fake_watches, invented_fixtures, usual_prices
from fakes.logic import FakeDeduper, FakeFilter, FakePricing
from fakes.source import FakeRateLimiter, FakeSource
from fakes.store import FakeStore
from fakes.telegram import FakePipeline, FakeTelegram


@dataclass
class World:
    clock: FakeClock
    config: Config
    packs: dict[str, Pack]
    targets: Targets
    watch_ids: dict[str, str]  # a fixture's group -> its watch, e.g. "lens" -> "w11"
    limiter: FakeRateLimiter
    source: FakeSource
    store: FakeStore
    listing_filter: FakeFilter
    deduper: FakeDeduper
    pricing: FakePricing
    ledger: FakeLedger
    paid_ai: FakePaidAI
    judge: FakeJudge
    watch_parser: FakeWatchParser
    telegram: FakeTelegram
    pipeline: FakePipeline


def make_world(base_dir: Path, *, auto_clock: bool = True, watches: bool = True) -> World:
    """Fresh fakes around the invented fixtures, with a watch for each of their groups (none with
    watches=False) and usual prices. Pass pytest's tmp_path; nothing is written unless your own
    code does so."""
    clock = FakeClock(auto=auto_clock)
    config = fake_config(base_dir)
    fixtures = invented_fixtures().values()
    limiter = FakeRateLimiter(clock, config.pace.max_requests_per_day)
    store = FakeStore(clock, config.storage.retention_days)
    packs = fake_packs()
    targets = Targets(packs, store)
    wanted = fake_watches() if watches else {}
    watch_ids = {group: store.add_watch(spec).watch_id for group, spec in wanted.items()}
    pricing = FakePricing(store, targets, config, clock)
    for model_id, (normal, junk) in usual_prices().items():
        pricing.set_usual(model_id, normal)
        pricing.set_usual(model_id, junk, PriceKind.JUNK)
    ledger = FakeLedger(config.ai, clock)
    return World(
        clock=clock,
        config=config,
        packs=packs,
        targets=targets,
        watch_ids=watch_ids,
        limiter=limiter,
        source=FakeSource(fixtures, limiter, clock),
        store=store,
        listing_filter=FakeFilter(targets),
        deduper=FakeDeduper(store, config),
        pricing=pricing,
        ledger=ledger,
        paid_ai=FakePaidAI(ledger, config.ai, SpendScope.RUNNING),
        judge=FakeJudge(fixtures, clock),
        watch_parser=FakeWatchParser(),
        telegram=FakeTelegram(),
        pipeline=FakePipeline(clock),
    )


if TYPE_CHECKING:
    # mypy proves here that every fake, and the two real parts, fit their interface.
    from contracts import interfaces as i
    from contracts.clock import SystemClock
    from contracts.ratelimit import MercariRateLimiter

    def _conforms(w: World, real_clock: SystemClock, real_limiter: MercariRateLimiter) -> None:
        _clocks: list[i.Clock] = [w.clock, real_clock]
        _limiters: list[i.RateLimiter] = [w.limiter, real_limiter]
        _source: i.ListingSource = w.source
        _store: i.Store = w.store
        _filter: i.ListingFilter = w.listing_filter
        _deduper: i.Deduper = w.deduper
        _pricing: i.PricingEngine = w.pricing
        _ledger: i.SpendLedger = w.ledger
        _ai: i.PaidAI = w.paid_ai
        _judge: i.Judge = w.judge
        _parser: i.WatchParser = w.watch_parser
        _bot: i.TelegramBot = w.telegram
        _pipeline: i.Pipeline = w.pipeline
