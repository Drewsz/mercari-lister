"""Everything joined up: the quickest way to a test."""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from contracts.config import Config
from contracts.models import PriceKind, SpendScope
from contracts.packs import Pack
from fakes.ai import FakeJudge, FakeLedger, FakePaidAI
from fakes.clock import FakeClock
from fakes.data import fake_config, fake_packs, invented_fixtures
from fakes.logic import FakeDeduper, FakeFilter, FakePricing
from fakes.source import FakeRateLimiter, FakeSource
from fakes.store import FakeStore
from fakes.telegram import FakePipeline, FakeTelegram

# (normal, junk) usual prices in yen. Invented, chosen so that the fixtures' notes hold.
USUAL = {
    "dmg-01": (8000, 2500),
    "cgb-001": (7000, 2500),
    "agb-001": (14000, 2000),
    "ags-001": (9000, 3000),
    "oxy-001": (15000, 9000),
    "dol-001": (8500, 2500),
    "utl-001": (6000, 2000),
    "pch-1000": (12000, 4000),
    "pch-2000": (17000, 6000),
    "psp-1000": (6500, 2500),
    "psp-3000": (9500, 3500),
    "psp-n1000": (18000, 7000),
}


@dataclass
class World:
    clock: FakeClock
    config: Config
    packs: dict[str, Pack]
    limiter: FakeRateLimiter
    source: FakeSource
    store: FakeStore
    listing_filter: FakeFilter
    deduper: FakeDeduper
    pricing: FakePricing
    ledger: FakeLedger
    paid_ai: FakePaidAI
    judge: FakeJudge
    telegram: FakeTelegram
    pipeline: FakePipeline


def make_world(base_dir: Path, *, auto_clock: bool = True) -> World:
    """Fresh fakes around the invented fixtures, usual prices from USUAL. Pass pytest's tmp_path;
    nothing is written unless your own code does so."""
    clock = FakeClock(auto=auto_clock)
    config = fake_config(base_dir)
    packs = fake_packs()
    fixtures = invented_fixtures().values()
    limiter = FakeRateLimiter(clock, config.pace.max_requests_per_day)
    store = FakeStore(clock, config.storage.retention_days)
    pricing = FakePricing(store, packs, config, clock)
    for model_id, (normal, junk) in USUAL.items():
        pricing.set_usual(model_id, normal)
        pricing.set_usual(model_id, junk, PriceKind.JUNK)
    ledger = FakeLedger(config.ai, clock)
    return World(
        clock=clock,
        config=config,
        packs=packs,
        limiter=limiter,
        source=FakeSource(fixtures, limiter, clock),
        store=store,
        listing_filter=FakeFilter(packs),
        deduper=FakeDeduper(store, config),
        pricing=pricing,
        ledger=ledger,
        paid_ai=FakePaidAI(ledger, config.ai, SpendScope.RUNNING),
        judge=FakeJudge(fixtures, clock),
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
        _bot: i.TelegramBot = w.telegram
        _pipeline: i.Pipeline = w.pipeline
