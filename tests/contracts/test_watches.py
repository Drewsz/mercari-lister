"""The owner's watches: targets, decisions, shared limits."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from contracts.errors import StaleWatch
from contracts.matching import plain_target
from contracts.models import (
    DropReason,
    GlobalSettings,
    ItemCondition,
    ListingDetail,
    Priority,
    SellerRating,
    WatchSpec,
    WatchState,
)
from contracts.packs import load_packs
from contracts.rules import Demand, is_quiet, may_spend, poll_plan, share_of
from contracts.watches import (
    Targets,
    make_target,
    searches_of,
    seed_watches,
    spec_from_pack,
)
from fakes import FakeClock, FakeStore, World, invented_fixtures, make_world

SPEC = WatchSpec(
    name="Sony headphones",
    phrases=("Sony WH-1000XM4",),
    exclude=("イヤーパッド",),
    price_max_jpy=15000,
    max_total_jpy=15000,
)
REAL_PACKS = Path(__file__).resolve().parents[2] / "packs"


@pytest.fixture
def w(tmp_path: Path) -> World:
    return make_world(tmp_path, watches=False)


def listing(title: str = "SONY ヘッドホン WH1000XM4 ブラック", **change: Any) -> ListingDetail:
    base = invented_fixtures()["good-headphones"].listing
    return base.model_copy(update={"title": title, "price_jpy": 14000} | change)


def test_no_watches_and_no_packs_means_no_work(w: World) -> None:
    for targets in (w.targets, Targets({}, w.store)):
        assert (len(targets), targets.active(), targets.price_jobs()) == (0, [], [])
        assert poll_plan(targets.demands(), w.config.pace).pages_per_day == 0


def test_a_watch_without_a_pack(w: World) -> None:
    changes: dict[str, dict[str, Any]] = {
        "conditions": {"conditions": (ItemCondition.GOOD,)},
        "stars": {"min_seller_stars": 4.5},
        "plain": {},
    }
    for group, change in changes.items():
        w.watch_ids[group] = w.store.add_watch(SPEC.model_copy(update=change)).watch_id

    def drop(group: str, **change: Any) -> DropReason | None:
        found = w.listing_filter.check_detail(listing(**change), w.watch_ids[group])
        assert found.model_id == found.watch_id or "title" in change
        return found.drop_reason

    assert drop("plain") is None
    assert drop("plain", price_jpy=15001) is DropReason.PRICE_RANGE
    assert drop("plain", title="WH-1000XM4 SONY イヤーパッド") is DropReason.SKIP_WORD
    assert drop("plain", title="ヘッドホン") is None  # no model: the judge decides
    assert drop("conditions", condition=ItemCondition.UNKNOWN) is None
    assert drop("conditions", condition=ItemCondition.BAD) is DropReason.CONDITION
    assert drop("stars", seller_rating=None) is None
    for stars, reviews in ((4.4, 100), (0, 0)):
        rating = SellerRating(stars=stars, reviews=reviews)
        assert drop("stars", seller_rating=rating) is DropReason.SELLER_RATING


def test_edits_apply_at_the_next_lookup(w: World) -> None:
    watch = w.store.add_watch(SPEC)
    assert w.targets[watch.watch_id].searches[0].price_max_jpy == 15000
    new = SPEC.model_copy(update={"price_max_jpy": 9000})
    w.store.update_watch(watch.watch_id, new, watch.revision)
    assert w.targets[watch.watch_id].searches[0].price_max_jpy == 9000
    with pytest.raises(StaleWatch):
        w.store.update_watch(watch.watch_id, SPEC, watch.revision)


def test_states(w: World) -> None:
    first = w.store.add_watch(SPEC).watch_id
    w.store.set_watch_state(first, WatchState.PAUSED)
    assert first in w.targets
    assert w.targets.active() == []
    w.store.set_watch_state(first, WatchState.DELETED)
    assert first not in w.targets
    assert w.targets.watch(first) is not None
    assert w.store.add_watch(SPEC).watch_id == "w2"
    two = SPEC.model_copy(update={"phrases": ("a", "b")})
    assert searches_of(w.targets.demands_with(None, two)) == 3
    assert searches_of(w.targets.demands_with("w2", two)) == 2


def test_a_watch_whose_pack_is_gone_is_reported(w: World) -> None:
    lost = w.store.add_watch(WatchSpec(name="x", pack_id="headphones"))
    targets = Targets({}, w.store)
    assert lost.watch_id not in targets
    assert "headphones" in targets.problems()[lost.watch_id]
    with pytest.raises(ValueError, match="no model"):
        w.targets.preview("w9", WatchSpec(name="x", pack_id="headphones", models=("nope",)))


def test_watches_on_one_pack_share_the_price_page(w: World) -> None:
    spec = WatchSpec(name="x", pack_id="headphones")
    w.store.add_watch(spec.model_copy(update={"models": ("wh-1000xm4",)}))
    assert [j.model_id for j in w.targets.price_jobs()] == ["wh-1000xm4"]
    w.store.add_watch(spec)
    assert [j.model_id for j in w.targets.price_jobs()] == ["wh-1000xm4", "wh-1000xm5"]


def test_real_packs_become_watches_once() -> None:
    packs, store = load_packs(REAL_PACKS), FakeStore(FakeClock())
    assert seed_watches(store, packs) == len(packs)
    targets = Targets(packs, store)
    assert (len(targets), targets.problems()) == (len(packs), {})
    for target in targets.values():
        assert target.pack_id is not None
        assert target.words == plain_target(packs[target.pack_id]).words
        store.set_watch_state(target.watch_id, WatchState.DELETED)
    assert seed_watches(store, packs) == 0


def test_bad_specs() -> None:
    for change in (
        {"phrases": ("--",)},
        {"phrases": ()},
        {"price_min_jpy": 20000},
        {"percent_of_usual": 101},
        {"models": ("a",)},
    ):
        with pytest.raises(ValidationError):
            WatchSpec.model_validate(SPEC.model_dump() | change)


def test_low_priority_slows_down_first(w: World) -> None:
    pace = w.config.pace
    high = Demand("w1", Priority.HIGH, 10)
    normal, low = Demand("w2", Priority.NORMAL, 15), Demand("w3", Priority.LOW, 12)
    assert poll_plan([high, normal], pace).slowed == ()
    plan = poll_plan([high, normal, low], pace)
    assert plan.slowed == ("w3",)
    assert [p.day_minutes for p in plan.paces] == [15, 15, 30]
    assert plan.pages_per_day <= pace.search_pages_per_day
    # The owner may slow the poll down, never speed it up.
    assert [poll_plan([high], pace, m).paces[0].day_minutes for m in (1, 60)] == [15, 60]


def test_openings_are_shared() -> None:
    demands = [Demand("w1", Priority.HIGH, 1), Demand("w2", Priority.LOW, 1)]
    assert [share_of(d.watch_id, demands, 400) for d in demands] == [300, 100]
    noon = datetime(2026, 12, 20, 3, tzinfo=UTC)  # 12:00 JST
    assert may_spend(noon, used=99, used_by_all=390, share=100, per_day=400)
    assert may_spend(noon, used=100, used_by_all=199, share=100, per_day=400)
    assert not may_spend(noon, used=100, used_by_all=200, share=100, per_day=400)


def test_quiet_hours() -> None:
    noon = datetime(2026, 12, 20, 3, tzinfo=UTC)
    night = GlobalSettings(quiet_start_hour_jst=23, quiet_end_hour_jst=12)
    assert not is_quiet(noon, night)
    assert is_quiet(noon.replace(hour=2), night)


def test_muting_a_model_of_an_earlier_pack_does_not_stop_the_watch(tmp_path: Path) -> None:
    pack = next(iter(make_world(tmp_path).targets.packs.values()))
    spec = spec_from_pack(pack).model_copy(update={"muted_models": ("from-another-pack",)})
    assert make_target("w1", spec, pack).pack_id == pack.id
