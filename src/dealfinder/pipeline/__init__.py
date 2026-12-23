"""The scheduler: polls, reads, decides, sends. See the "Flow" section of contracts/README.md."""

from contracts.config import Config
from contracts.interfaces import (
    Clock,
    Deduper,
    Judge,
    ListingFilter,
    ListingSource,
    Notifier,
    PricingEngine,
    RateLimiter,
    SpendLedger,
    Store,
)
from contracts.watches import Targets
from dealfinder.pipeline.listings import Listings
from dealfinder.pipeline.pipeline import DealPipeline
from dealfinder.pipeline.prices import Prices
from dealfinder.pipeline.reading import Reader
from dealfinder.pipeline.schedule import Schedule
from dealfinder.pipeline.sending import Sender
from dealfinder.pipeline.shares import Shares
from dealfinder.pipeline.state import Memory
from dealfinder.pipeline.traffic import Traffic

__all__ = ["create_pipeline"]


def create_pipeline(
    source: ListingSource,
    limiter: RateLimiter,
    listing_filter: ListingFilter,
    deduper: Deduper,
    pricing: PricingEngine,
    judge: Judge | None,
    ledger: SpendLedger,
    notifier: Notifier,
    store: Store,
    targets: Targets,
    config: Config,
    clock: Clock,
) -> DealPipeline:
    memory = Memory(store)
    schedule = Schedule(targets, store, config.pace)
    shares = Shares(schedule, memory, config.pace, clock)
    traffic = Traffic(source, limiter, store, memory, clock)
    sender = Sender(notifier, store, traffic, memory, schedule, clock)
    reader = Reader(judge, pricing, store, traffic, sender, schedule, shares, config.ai, clock)
    prices = Prices(
        traffic=traffic,
        listing_filter=listing_filter,
        pricing=pricing,
        store=store,
        targets=targets,
        deal=config.deal,
        clock=clock,
        memory=memory,
        sender=sender,
    )
    listings = Listings(
        traffic=traffic,
        listing_filter=listing_filter,
        deduper=deduper,
        pricing=pricing,
        store=store,
        config=config,
        clock=clock,
        memory=memory,
        sender=sender,
        reader=reader,
        schedule=schedule,
        prices=prices,
        shares=shares,
    )
    return DealPipeline(
        traffic=traffic,
        limiter=limiter,
        ledger=ledger,
        store=store,
        config=config,
        clock=clock,
        memory=memory,
        schedule=schedule,
        sender=sender,
        reader=reader,
        listings=listings,
        prices=prices,
    )
