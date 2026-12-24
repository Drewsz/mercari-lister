"""The factory each package exports from its `__init__.py`, and how ops joins them.

Name, parameter names and types are fixed; tests/contracts/test_conformance.py checks every
package that exists. Factories do no network I/O. create_store and create_ledger open (and if new,
create) their SQLite file.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from pydantic import SecretBytes, SecretStr

from contracts.config import (
    AIConfig,
    Config,
    DealConfig,
    PaceConfig,
    StorageConfig,
    TelegramConfig,
)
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
    WatchParser,
)
from contracts.models import SpendScope
from contracts.packs import Pack
from contracts.watches import Targets

# Both come from ops: Packs once at start-up, and Targets(packs, store), whose content follows the
# owner's edits. Look targets up on every call.
Packs = Mapping[str, Pack]


class CreateStore(Protocol):
    def __call__(self, storage: StorageConfig, clock: Clock) -> Store: ...


class CreateSource(Protocol):
    def __call__(
        self,
        limiter: RateLimiter,
        clock: Clock,
        seller_salt: SecretBytes,
        unread_dir: Path | None = None,  # where to describe what could not be read, 3 days
    ) -> ListingSource: ...


class CreateFilter(Protocol):
    def __call__(self, targets: Targets) -> ListingFilter: ...


class CreateDeduper(Protocol):
    def __call__(self, store: Store, config: Config) -> Deduper: ...


class CreatePricing(Protocol):
    def __call__(
        self, store: Store, targets: Targets, config: Config, clock: Clock
    ) -> PricingEngine: ...


class CreateLedger(Protocol):
    def __call__(self, storage: StorageConfig, ai: AIConfig, clock: Clock) -> SpendLedger: ...


class CreatePaidAI(Protocol):
    def __call__(
        self,
        api_key: SecretStr,
        storage: StorageConfig,
        ledger: SpendLedger,
        scope: SpendScope,
        ai: AIConfig,
        clock: Clock,
    ) -> PaidAI: ...


class CreateJudge(Protocol):
    def __call__(self, paid_ai: PaidAI, targets: Targets, ai: AIConfig, clock: Clock) -> Judge: ...


class CreateWatchParser(Protocol):
    def __call__(self, paid_ai: PaidAI, packs: Packs, ai: AIConfig) -> WatchParser: ...


class CreateTelegram(Protocol):
    """`watch_parser` is None when there is no Claude key: buttons and commands only."""

    def __call__(
        self,
        token: SecretStr,
        telegram: TelegramConfig,
        store: Store,
        targets: Targets,
        watch_parser: WatchParser | None,
        pace: PaceConfig,
        deal: DealConfig,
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
        targets: Targets,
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
        "create_watch_parser": CreateWatchParser,
    },
    "telegram": {"create_telegram": CreateTelegram},
    "pipeline": {"create_pipeline": CreatePipeline},
}
