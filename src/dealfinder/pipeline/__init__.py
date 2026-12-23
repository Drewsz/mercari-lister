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
from contracts.wiring import Packs
from dealfinder.pipeline.pipeline import DealPipeline
from dealfinder.pipeline.reading import Reader
from dealfinder.pipeline.sending import Sender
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
    packs: Packs,
    config: Config,
    clock: Clock,
) -> DealPipeline:
    memory = Memory(store)
    traffic = Traffic(source, store, clock)
    sender = Sender(notifier, store, traffic, memory, config.pace, clock)
    reader = Reader(judge, pricing, store, traffic, sender, config.ai, clock)
    return DealPipeline(
        traffic=traffic,
        limiter=limiter,
        listing_filter=listing_filter,
        deduper=deduper,
        pricing=pricing,
        ledger=ledger,
        store=store,
        packs=packs,
        config=config,
        clock=clock,
        memory=memory,
        sender=sender,
        reader=reader,
    )
