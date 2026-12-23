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
from contracts.watches import Targets, spec_from_pack
from eval.evaluate import Parts
from eval.photos import recorded_photo
from eval.record import RecordedAI
from eval.split import EvalError
from fakes import FakeStore


def packs_for(config: Config, fixtures: Mapping[str, ListingFixture]) -> dict[str, Pack]:
    packs = load_packs(config.storage.packs_dir)
    if missing := {f.group for f in fixtures.values()} - packs.keys():
        raise PackError(f"no pack for {', '.join(sorted(missing))}")
    return packs


def fixture_folders(root: Path) -> dict[str, Path]:
    return {p.stem: p.parent for p in root.rglob("*.json") if not p.name.endswith(".page.json")}


def deduper(store: Store, config: Config) -> Deduper:
    from dealfinder.dedup import create_deduper

    return create_deduper(store, config)


def plain_watches(packs: Mapping[str, Pack], store: Store) -> tuple[Targets, dict[str, str]]:
    """One watch for each pack that asks for nothing else, and which group it serves."""
    ids = {i: store.add_watch(spec_from_pack(p)).watch_id for i, p in sorted(packs.items())}
    return Targets(packs, store), ids


def real_parts(
    config: Config, packs: Mapping[str, Pack], clock: Clock, ai: RecordedAI, root: Path
) -> Parts:
    """The store is a stand-in that holds the watches: classification reads nothing else."""
    from dealfinder.filters import create_filter
    from dealfinder.pricing import create_pricing

    try:
        from dealfinder.judge import create_judge
    except ImportError as e:
        raise EvalError(f"the judge package is not ready: {e}") from None

    store = FakeStore(clock)
    targets, watch_ids = plain_watches(packs, store)
    return Parts(
        targets=targets,
        watch_ids=watch_ids,
        listing_filter=create_filter(targets),
        pricing=create_pricing(store, targets, config, clock),
        judge=create_judge(ai, targets, config.ai, clock),
        photo_bytes=recorded_photo(fixture_folders(root)),
    )


def open_ledger(config: Config, clock: Clock) -> SpendLedger:
    from dealfinder.judge import create_ledger

    return create_ledger(config.storage, config.ai, clock)


def paid_ai(key: SecretStr, ledger: SpendLedger, config: Config, clock: Clock) -> PaidAI:
    """Scope BUILD is fixed here, so every call counts against the build budget."""
    from dealfinder.judge import create_paid_ai

    return create_paid_ai(key, config.storage, ledger, SpendScope.BUILD, config.ai, clock)
