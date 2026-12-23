"""Joins the harness to the real packages, or to the fakes for `demo`."""

from collections.abc import Mapping
from pathlib import Path

from pydantic import SecretStr

from contracts.config import Config
from contracts.errors import PackError
from contracts.fixtures import ListingFixture
from contracts.interfaces import Clock, Deduper, PaidAI, SpendLedger, Store
from contracts.models import SpendScope
from contracts.packs import Pack, load_packs
from eval.evaluate import Parts
from eval.photos import recorded_photo
from eval.record import RecordedAI
from eval.split import EvalError
from fakes import FakeStore


def packs_for(config: Config, fixtures: Mapping[str, ListingFixture]) -> dict[str, Pack]:
    packs = load_packs(config.storage.packs_dir)
    if missing := {f.pack_id for f in fixtures.values()} - packs.keys():
        raise PackError(f"no pack for {', '.join(sorted(missing))}")
    return packs


def fixture_folders(root: Path) -> dict[str, Path]:
    return {p.stem: p.parent for p in root.rglob("*.json") if not p.name.endswith(".page.json")}


def deduper(store: Store, config: Config) -> Deduper:
    from dealfinder.dedup import create_deduper

    return create_deduper(store, config)


def real_parts(
    config: Config, packs: Mapping[str, Pack], clock: Clock, ai: RecordedAI, root: Path
) -> Parts:
    """The store is an empty stand-in: classification reads no price and no setting."""
    from dealfinder.filters import create_filter
    from dealfinder.pricing import create_pricing

    try:
        from dealfinder.judge import create_judge
    except ImportError as e:
        raise EvalError(f"the judge package is not ready: {e}") from None

    return Parts(
        packs=packs,
        listing_filter=create_filter(packs),
        pricing=create_pricing(FakeStore(clock), packs, config, clock),
        judge=create_judge(ai, packs, config.ai, clock),
        photo_bytes=recorded_photo(fixture_folders(root)),
    )


def open_ledger(config: Config, clock: Clock) -> SpendLedger:
    from dealfinder.judge import create_ledger

    return create_ledger(config.storage, config.ai, clock)


def paid_ai(key: SecretStr, ledger: SpendLedger, config: Config, clock: Clock) -> PaidAI:
    """Scope BUILD is fixed here, so every call counts against the build budget."""
    from dealfinder.judge import create_paid_ai

    return create_paid_ai(key, ledger, SpendScope.BUILD, config.ai, clock)
