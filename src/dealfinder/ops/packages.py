"""The one place that imports the other packages."""

from dataclasses import dataclass

from contracts.wiring import (
    CreateDeduper,
    CreateFilter,
    CreateJudge,
    CreateLedger,
    CreatePaidAI,
    CreatePipeline,
    CreatePricing,
    CreateSource,
    CreateStore,
    CreateTelegram,
    CreateWatchParser,
)


@dataclass(frozen=True)
class Factories:
    store: CreateStore
    source: CreateSource
    listing_filter: CreateFilter
    deduper: CreateDeduper
    pricing: CreatePricing
    ledger: CreateLedger
    paid_ai: CreatePaidAI
    judge: CreateJudge
    watch_parser: CreateWatchParser
    telegram: CreateTelegram
    pipeline: CreatePipeline


def real_factories() -> Factories:
    """Imported here, not at the top, so that the start script's quick check stays quick."""
    from dealfinder.dedup import create_deduper
    from dealfinder.filters import create_filter
    from dealfinder.judge import (
        create_judge,
        create_ledger,
        create_paid_ai,
        create_watch_parser,
    )
    from dealfinder.pipeline import create_pipeline
    from dealfinder.pricing import create_pricing
    from dealfinder.source_mercari import create_source
    from dealfinder.store import create_store
    from dealfinder.telegram import create_telegram

    return Factories(
        store=create_store,
        source=create_source,
        listing_filter=create_filter,
        deduper=create_deduper,
        pricing=create_pricing,
        ledger=create_ledger,
        paid_ai=create_paid_ai,
        judge=create_judge,
        watch_parser=create_watch_parser,
        telegram=create_telegram,
        pipeline=create_pipeline,
    )
