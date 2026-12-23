"""The mistakes that would cost money: a wrong line, or an alert for a fake."""

from pathlib import Path

import pytest

from contracts.models import (
    Authenticity,
    DealDecision,
    DealInput,
    FilterResult,
    JudgeVerdict,
    ModelSettings,
    Outcome,
    PriceKind,
    Shipping,
    UsualPrice,
)
from dealfinder.pricing import create_pricing
from fakes import FakeClock, FakeStore, fake_config, fake_packs, invented_fixtures

MODEL = "ags-001"
FIXTURE = invented_fixtures()["good-gba-sp"]
CLOCK = FakeClock()


def store_with(usual: int, owner_max: int | None = None) -> FakeStore:
    store = FakeStore(CLOCK)
    for kind in PriceKind:
        price = UsualPrice(
            model_id=MODEL, kind=kind, median_jpy=usual, sample_count=8, computed_at=CLOCK.now()
        )
        store.save_usual(price)
    limits = ModelSettings(model_id=MODEL, max_normal_jpy=owner_max, max_junk_jpy=owner_max)
    store.save_model_settings(limits)
    return store


def decide(
    store: FakeStore, price: int, *, unconfirmed: bool = False, **changes: object
) -> DealDecision:
    assert FIXTURE.expect is not None
    assert FIXTURE.expect.verdict is not None
    verdict = JudgeVerdict.model_validate(FIXTURE.expect.verdict.model_dump() | changes)
    listing = FIXTURE.listing.model_copy(
        update={"price_jpy": price, "shipping": Shipping.SELLER_PAYS}
    )
    return create_pricing(store, fake_packs(), fake_config(Path("unused")), CLOCK).decide(
        DealInput(
            listing=listing,
            filter_result=FilterResult(pack_id="gba-sp", model_id=MODEL),
            verdict=verdict,
            unconfirmed=unconfirmed,
        )
    )


@pytest.mark.parametrize(
    ("total", "usual", "outcome"),
    [
        (7_000, 10_000, Outcome.ALERT),
        (7_001, 10_000, Outcome.TOO_EXPENSIVE),
        (6_999, 9_999, Outcome.ALERT),  # the line is 6,999.3
        (7_000, 9_999, Outcome.TOO_EXPENSIVE),
    ],
)
def test_seventy_percent_line(total: int, usual: int, outcome: Outcome) -> None:
    assert decide(store_with(usual), total).outcome is outcome


@pytest.mark.parametrize("unconfirmed", [True, False])
@pytest.mark.parametrize("works", ["yes", "no"])
def test_a_fake_never_alerts(works: str, unconfirmed: bool) -> None:
    store = store_with(10**9, owner_max=10**9)
    assert decide(store, 1, unconfirmed=unconfirmed, works=works).outcome is Outcome.ALERT
    fake = decide(store, 1, unconfirmed=unconfirmed, works=works, authenticity=Authenticity.FAKE)
    assert fake.outcome is Outcome.REJECTED
