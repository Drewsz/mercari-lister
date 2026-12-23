import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from contracts.errors import RequestBudgetExhausted, SourceBlocked
from contracts.models import AIUsage, Priority, Shipping
from contracts.privacy import hash_seller_id
from contracts.ratelimit import MercariRateLimiter
from contracts.rules import (
    Demand,
    cost_micro_usd,
    fell_enough,
    is_below_usual,
    is_late,
    late_after,
    no_poll_limit,
    percent_below,
    poll_interval,
    poll_plan,
    total_price_jpy,
)
from fakes import FakeClock, fake_config, invented_fixtures


def test_money(tmp_path: Path) -> None:
    config = fake_config(tmp_path)
    listing = invented_fixtures()["good-gba-sp"].listing
    for shipping, extra in [
        (Shipping.SELLER_PAYS, 0),
        (Shipping.BUYER_PAYS, 1000),
        (Shipping.UNKNOWN, 1000),
    ]:
        changed = listing.model_copy(update={"shipping": shipping})
        assert total_price_jpy(changed, config.deal) == listing.price_jpy + extra
    assert is_below_usual(7000, 10000, config.deal)
    assert not is_below_usual(7001, 10000, config.deal)
    assert fell_enough(9000, 10000, config.deal)
    assert not fell_enough(9001, 10000, config.deal)
    assert (percent_below(7000, 10000), percent_below(7001, 10000)) == (30, 29)


def test_costs_match_the_plan(tmp_path: Path) -> None:
    prices = fake_config(tmp_path).ai.prices
    first = AIUsage(input_tokens=7500, output_tokens=300)
    second = AIUsage(input_tokens=17000, output_tokens=500)
    assert cost_micro_usd(first, prices["claude-haiku-5-5"]) == 900
    assert cost_micro_usd(second, prices["claude-sonnet-5-6"]) == 39_000


def test_pace(tmp_path: Path) -> None:
    pace = fake_config(tmp_path).pace

    def at(hour_utc: int, minute: int = 0) -> datetime:
        return datetime(2026, 12, 20, hour_utc, minute, tzinfo=UTC)

    watch = poll_plan([Demand("w1", Priority.NORMAL, 1)], pace).paces[0]
    for time, minutes in [
        (at(16, 59), 15),  # 01:59 JST
        (at(17), 30),  # 02:00 JST
        (at(20, 59), 30),  # 05:59 JST
        (at(21), 15),  # 06:00 JST
    ]:
        assert poll_interval(time, pace, watch) == timedelta(minutes=minutes)
    quarter = timedelta(minutes=15)
    assert late_after(quarter, pace) == timedelta(minutes=30)
    assert no_poll_limit(quarter) == timedelta(minutes=35)
    assert not is_late(at(1), at(1, 30), late_after(quarter, pace))
    assert is_late(at(1), at(1, 31), late_after(quarter, pace))


def test_seller_hash() -> None:
    salt = b"0123456789abcdef"
    assert hash_seller_id("1", salt) == hash_seller_id("1", salt) != hash_seller_id("2", salt)
    assert hash_seller_id("1", salt) != hash_seller_id("1", salt[::-1])
    with pytest.raises(ValueError, match="16 bytes"):
        hash_seller_id("1", b"short")


async def test_limiter_spaces_requests_across_objects(tmp_path: Path) -> None:
    clock = FakeClock()
    state = tmp_path / "s" / "rate.json"
    # Two limiters on one file stand for two processes.
    a, b = (
        MercariRateLimiter(state, clock, seconds_per_request=5, max_per_day=4) for _ in range(2)
    )
    times = []
    for limiter in (a, b, a, b):
        await limiter.acquire()
        times.append(clock.monotonic())
    assert times == [0, 5, 10, 15]
    assert a.requests_today().count == 4
    with pytest.raises(RequestBudgetExhausted):
        await a.acquire()
    clock.jump(timedelta(days=1))
    assert a.requests_today().count == 0
    await a.acquire()


async def test_limiter_survives_bad_state(tmp_path: Path) -> None:
    clock = FakeClock()
    state = tmp_path / "rate.json"
    limiter = MercariRateLimiter(state, clock, seconds_per_request=5, max_per_day=9)
    state.write_text("not json")  # the count is lost: nothing more today, normal tomorrow
    with pytest.raises(RequestBudgetExhausted):
        await limiter.acquire()
    clock.jump(timedelta(days=1))
    await limiter.acquire()
    before = clock.monotonic()
    future = (clock.now() + timedelta(days=3)).isoformat()  # the clock was wrong before
    state.write_text(json.dumps({"last_slot": future, "day": "x", "count": 1}))
    await limiter.acquire()
    assert clock.monotonic() == before + 5
    with pytest.raises(ValueError, match="5 s"):
        MercariRateLimiter(state, clock, seconds_per_request=4.9, max_per_day=9)


async def test_a_block_stops_every_process_until_cleared(tmp_path: Path) -> None:
    app, recorder = (
        MercariRateLimiter(
            tmp_path / "rate.json", FakeClock(), seconds_per_request=5, max_per_day=9
        )
        for _ in range(2)
    )
    await app.acquire()
    recorder.block("429")
    with pytest.raises(SourceBlocked, match="429"):
        await app.acquire()
    assert app.requests_today().count == 1
    app.clear_block()
    await recorder.acquire()
