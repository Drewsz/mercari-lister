"""The factory each package exports from its `__init__.py`, and how ops joins them.

Name, parameter names and types are fixed; tests/contracts/test_conformance.py checks every
package that exists. Factories do no network I/O. create_store and create_ledger open (and if new,
create) their SQLite file.
"""

from collections.abc import Mapping
from typing import Protocol

from pydantic import SecretBytes, SecretStr

from contracts.config import AIConfig, Config, PaceConfig, StorageConfig, TelegramConfig
from contracts.interfaces import (
    Clock,
    Deduper,
    Judge,
    ListingFilter,
    ListingSource,
    Notifier,
    PaidAI,
    Pipeline,
    PricingEngine,
    RateLimiter,
    SpendLedger,
    Store,
    TelegramBot,
)
from contracts.models import SpendScope
from contracts.packs import Pack

Packs = Mapping[str, Pack]


class CreateStore(Protocol):
    def __call__(self, storage: StorageConfig, clock: Clock) -> Store: ...


class CreateSource(Protocol):
    def __call__(
        self, limiter: RateLimiter, clock: Clock, seller_salt: SecretBytes
    ) -> ListingSource: ...


class CreateFilter(Protocol):
    def __call__(self, packs: Packs) -> ListingFilter: ...


class CreateDeduper(Protocol):
    def __call__(self, store: Store, config: Config) -> Deduper: ...


class CreatePricing(Protocol):
    def __call__(
        self, store: Store, packs: Packs, config: Config, clock: Clock
    ) -> PricingEngine: ...


class CreateLedger(Protocol):
    def __call__(self, storage: StorageConfig, ai: AIConfig, clock: Clock) -> SpendLedger: ...


class CreatePaidAI(Protocol):
    def __call__(
        self,
        api_key: SecretStr,
        ledger: SpendLedger,
        scope: SpendScope,
        ai: AIConfig,
        clock: Clock,
    ) -> PaidAI: ...


class CreateJudge(Protocol):
    def __call__(self, paid_ai: PaidAI, packs: Packs, ai: AIConfig, clock: Clock) -> Judge: ...


class CreateTelegram(Protocol):
    def __call__(
        self,
        token: SecretStr,
        telegram: TelegramConfig,
        store: Store,
        packs: Packs,
        pace: PaceConfig,
        clock: Clock,
    ) -> TelegramBot: ...


class CreatePipeline(Protocol):
    """`judge` is None when there is no Claude key: text filters only."""

    def __call__(
        self,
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
    ) -> Pipeline: ...


# package -> {factory name -> its type}
FACTORIES: dict[str, dict[str, type]] = {
    "store": {"create_store": CreateStore},
    "source_mercari": {"create_source": CreateSource},
    "filters": {"create_filter": CreateFilter},
    "dedup": {"create_deduper": CreateDeduper},
    "pricing": {"create_pricing": CreatePricing},
    "judge": {
        "create_ledger": CreateLedger,
        "create_paid_ai": CreatePaidAI,
        "create_judge": CreateJudge,
    },
    "telegram": {"create_telegram": CreateTelegram},
    "pipeline": {"create_pipeline": CreatePipeline},
}
