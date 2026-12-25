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
)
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
            filter_result=FilterResult(watch_id=w.watch_ids[group], model_id=text_model),
            verdict=verdict,
            unconfirmed=unconfirmed,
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
