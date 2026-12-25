"""The mistakes that would cost money: a wrong line, or an alert for a fake."""

from pathlib import Path
from typing import Any

import pytest

from contracts.models import (
    Authenticity,
    DealDecision,
    DealInput,
    FilterResult,
    JudgeVerdict,
    Outcome,
    PriceKind,
    Shipping,
    SoldSample,
)
from contracts.packs import Extra
from dealfinder.pricing import create_pricing
from fakes import World, invented_fixtures, make_world

GROUP = "headphones"
MODEL = "wh-1000xm4"
FIXTURE = invented_fixtures()["good-headphones"]


@pytest.fixture
def w(tmp_path: Path) -> World:
    return make_world(tmp_path)


def edit(w: World, **changes: object) -> None:
    watch = w.targets.watch(w.watch_ids[GROUP])
    assert watch is not None
    w.store.update_watch(
        watch.watch_id, watch.spec.model_copy(update=changes), expected_revision=watch.revision
    )


def decide(
    w: World,
    price: int,
    *,
    unconfirmed: bool = False,
    group: str = GROUP,
    text_model: str | None = MODEL,
    second_read: bool = False,
    found: dict[str, bool] | None = None,
    **changes: Any,
) -> DealDecision:
    assert FIXTURE.expect is not None
    assert FIXTURE.expect.verdict is not None
    verdict = JudgeVerdict.model_validate(
        FIXTURE.expect.verdict.model_dump() | {"model_id": MODEL} | changes
    )
    listing = FIXTURE.listing.model_copy(
        update={"price_jpy": price, "shipping": Shipping.SELLER_PAYS}
    )
    return create_pricing(w.store, w.targets, w.config, w.clock).decide(
        DealInput(
            listing=listing,
            filter_result=FilterResult(
                watch_id=w.watch_ids[group], model_id=text_model, **(found or {})
            ),
            verdict=verdict,
            unconfirmed=unconfirmed,
            second_read=second_read,
        )
    )


@pytest.mark.parametrize(
    ("total", "usual", "percent", "outcome"),
    [
        (7_000, 10_000, None, Outcome.ALERT),
        (7_001, 10_000, None, Outcome.TOO_EXPENSIVE),
        (6_999, 9_999, None, Outcome.ALERT),  # the line is 6,999.3
        (7_000, 9_999, None, Outcome.TOO_EXPENSIVE),
        (5_500, 10_000, 55, Outcome.ALERT),  # the owner's own percentage
        (5_501, 10_000, 55, Outcome.TOO_EXPENSIVE),
    ],
)
def test_price_line(
    w: World, total: int, usual: int, percent: int | None, outcome: Outcome
) -> None:
    w.pricing.set_usual(MODEL, usual)
    edit(w, percent_of_usual=percent)
    assert decide(w, total).outcome is outcome


@pytest.mark.parametrize("unconfirmed", [True, False])
@pytest.mark.parametrize("works", ["yes", "no"])
def test_a_fake_never_alerts(w: World, works: str, unconfirmed: bool) -> None:
    for kind in PriceKind:
        w.pricing.set_usual(MODEL, 10**9, kind)
    edit(w, max_total_jpy=10**9, max_junk_total_jpy=10**9)
    assert decide(w, 1, unconfirmed=unconfirmed, works=works).outcome is Outcome.ALERT
    fake = decide(w, 1, unconfirmed=unconfirmed, works=works, authenticity=Authenticity.FAKE)
    assert fake.outcome is Outcome.REJECTED


@pytest.mark.parametrize(
    ("changes", "risk"),
    [
        ({"model_id": "wh-1000xm5"}, "text says"),
        ({"fake_signs": ("misspelt logo",)}, "judged genuine, yet"),
        ({"alterations": ("new pads",)}, "judged unaltered, yet"),
        ({"damage_level": "none", "damage": ("snapped hinge",)}, "judged undamaged, yet"),
    ],
)
def test_a_contradictory_verdict_is_never_good(
    w: World, changes: dict[str, Any], risk: str
) -> None:
    assert not decide(w, 1).classification.unclear
    d = decide(w, 1, **changes)
    assert d.classification.unclear
    assert any(line.startswith(risk) for line in d.risks)


@pytest.mark.parametrize(
    ("group", "text_model", "judged", "differ"),
    [
        ("gb-micro", "oxy-001", "oxy-001-famicom", True),  # an edition with a price of its own
        ("gba-sp", "ags-001", "ags-101", False),  # an import, priced like its base
    ],
)
def test_models_differ_when_their_prices_do(
    w: World, group: str, text_model: str, judged: str, differ: bool
) -> None:
    w.pricing.set_usual(judged, 10_000)
    d = decide(w, 1, group=group, text_model=text_model, model_id=judged)
    assert d.outcome is Outcome.ALERT
    assert any(line.startswith("text says") for line in d.risks) is differ
    assert d.classification.unclear  # the import too, as its pack says check_yourself


def test_a_product_of_unknown_model_is_priced_as_the_cheapest(w: World) -> None:
    w.pricing.set_usual("dol-001", 10_000)
    w.pricing.set_usual("dol-101", 8_000)
    unnamed: dict[str, Any] = {"group": "gamecube", "text_model": None, "model_id": None}
    d = decide(w, 5_600, **unnamed)
    assert d.outcome is Outcome.ALERT
    assert d.classification.model_id == "dol-101"
    assert d.classification.unclear
    assert d.risks[0].startswith("model not stated")
    assert decide(w, 5_601, **unnamed).outcome is Outcome.TOO_EXPENSIVE
    assert decide(w, 1, **unnamed, item_kind="accessory").outcome is Outcome.REJECTED


def test_a_part_missing_and_no_word_on_working_is_not_priced_as_working(w: World) -> None:
    w.pricing.set_usual(MODEL, 10_000)
    w.pricing.set_usual(MODEL, 5_000, PriceKind.JUNK)
    assert decide(w, 3_000, works="unclear").worth_jpy == 10_000
    assert decide(w, 3_000, works="unclear", missing_parts=("battery",)).worth_jpy == 5_000
    assert decide(w, 3_000, works="yes", missing_parts=("battery",)).worth_jpy == 10_000


def test_junk_without_junk_sales_is_compared_with_working_ones(w: World) -> None:
    w.pricing.set_usual(MODEL, 10_000)
    w.pricing.set_usual(MODEL, None, PriceKind.JUNK)
    d = decide(w, 4_900, works="no")  # 70% of 70%
    assert d.outcome is Outcome.ALERT
    assert d.percent_below == 30
    assert d.worth_jpy == 7_000
    assert d.risks[0].startswith("too few junk sales")
    assert decide(w, 4_901, works="no").outcome is Outcome.TOO_EXPENSIVE


def test_sold_as_junk_is_priced_as_working_only_after_a_second_read_without_doubt(w: World) -> None:
    w.pricing.set_usual(MODEL, 10_000)
    w.pricing.set_usual(MODEL, 5_000, PriceKind.JUNK)
    as_is = {"junk": True, "as_is": True}  # "junk" in words that may only mean no returns
    assert decide(w, 6_000, found=as_is).outcome is Outcome.TOO_EXPENSIVE  # the first read
    assert decide(w, 6_000, found=as_is, second_read=True, unconfirmed=True).classification.junk
    cleared = decide(w, 6_000, found=as_is, second_read=True)
    assert cleared.outcome is Outcome.ALERT
    assert (cleared.classification.junk, cleared.worth_jpy) == (False, 10_000)
    assert any(line.startswith("seller sells it as junk") for line in cleared.risks)
    doubts: tuple[dict[str, Any], ...] = (
        {"damage_level": "major"},
        {"damage_level": "unclear"},
        {"works": "untested"},
        {"works": "unclear"},
        {"missing_parts": ("cable",)},
        {"confidence": "low"},
        {"instructions_in_listing": True},
    )
    for doubt in doubts:
        assert decide(w, 6_000, found=as_is, second_read=True, **doubt).classification.junk, doubt
    # A named fault, 部品取り or 動作未確認: nothing clears that.
    assert decide(w, 6_000, found={"junk": True}, second_read=True).classification.junk


def test_a_lot_is_priced_per_unit_and_as_junk_unless_every_unit_works(w: World) -> None:
    w.pricing.set_usual(MODEL, 10_000)
    w.pricing.set_usual(MODEL, 4_000, PriceKind.JUNK)
    lot = decide(w, 21_000, units=3)  # 7,000 each
    assert (lot.outcome, lot.units, lot.worth_jpy, lot.unit_worth_jpy) == (
        Outcome.ALERT,
        3,
        30_000,
        10_000,
    )
    assert lot.classification.bundle
    assert "lot of 3: ¥7,000 each, compared as working units" in lot.risks
    assert decide(w, 21_003, units=3).outcome is Outcome.TOO_EXPENSIVE
    assert decide(w, 21_000).outcome is Outcome.TOO_EXPENSIVE  # as one unit, as it was before
    mixed = decide(w, 9_000, units=3, works="untested")  # the verdict is about the worst unit
    assert (mixed.outcome, mixed.worth_jpy) == (Outcome.TOO_EXPENSIVE, 12_000)
    w.pricing.set_usual(MODEL, 1_000)
    edit(w, max_total_jpy=5_000)  # the owner's max is for one unit
    assert decide(w, 15_000, units=3).outcome is Outcome.ALERT
    assert decide(w, 15_003, units=3).outcome is Outcome.TOO_EXPENSIVE


def test_an_extra_adds_half_its_usual_price_and_never_alerts_alone(w: World) -> None:
    pack = w.targets.packs[GROUP]
    stand = Extra(
        id="stand",
        name="charging stand",
        names=("充電スタンド",),
        sold_keywords="充電スタンド",
        cites=pack.models[0].cites,
    )
    w.targets.packs[GROUP] = pack.model_copy(update={"extras": (stand,)})
    edit(w, percent_of_usual=70)  # any edit: the targets are made anew
    w.pricing.set_usual(MODEL, 10_000)
    with_it = decide(w, 8_400, extras=("stand",))
    assert with_it.outcome is Outcome.TOO_EXPENSIVE  # no usual price for it yet: not counted
    w.pricing.set_usual("stand", 4_000)
    with_it = decide(w, 8_400, extras=("stand", "stand", "unknown"))
    assert (with_it.outcome, with_it.worth_jpy, with_it.extras_jpy) == (
        Outcome.ALERT,
        12_000,
        2_000,
    )
    assert decide(w, 8_400).outcome is Outcome.TOO_EXPENSIVE
    alone = decide(w, 1, extras=("stand",), item_kind="accessory")
    assert alone.outcome is Outcome.REJECTED
    w.pricing.set_usual(MODEL, None)  # extras alone are no usual price
    assert decide(w, 1, extras=("stand",)).outcome is Outcome.NOT_ENOUGH_DATA


def test_samples_that_cannot_be_checked_give_way_once_enough_can(w: World) -> None:
    pricing = create_pricing(w.store, w.targets, w.config, w.clock)

    def sold(number: int, total: int, title: str | None) -> SoldSample:
        return SoldSample(
            listing_id=f"m{number}",
            model_id=MODEL,
            kind=PriceKind.NORMAL,
            total_jpy=total,
            seen_sold_at=w.clock.now(),
            title=title,
        )

    pricing.record_sold([sold(i, 1_000, None) for i in range(20)])  # from before titles were kept
    pricing.record_sold([sold(100 + i, 9_000, "X 本体") for i in range(7)])
    usual = pricing.refresh(MODEL)[0]
    assert (usual.median_jpy, usual.sample_count) == (1_000, 27)
    pricing.record_sold([sold(200, 9_000, "")])  # its title was emptied after 30 days: it counts
    usual = pricing.refresh(MODEL)[0]
    assert (usual.median_jpy, usual.sample_count) == (9_000, 8)
