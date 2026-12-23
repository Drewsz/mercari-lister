"""The few that matter most: a block stops everything, and no alert goes out twice."""

from datetime import timedelta
from pathlib import Path

import pytest

from contracts.errors import DeliveryUnknown, NotDelivered, SourceBlocked
from contracts.interfaces import Notifier
from contracts.models import Alert, AlertState, NoticeKind, Photo, PriceKind, RunState, UsualPrice
from dealfinder.pipeline import create_pipeline
from dealfinder.pipeline.pipeline import DealPipeline
from fakes import FakeTelegram, World, make_world


class Stop(BaseException):
    """Ends run() like a kill: nothing in the pipeline may catch it."""


def world(tmp_path: Path) -> World:
    """With usual prices that stay: the fake market has no sold listings to work them out from."""
    w = make_world(tmp_path)

    def keep(model_id: str) -> tuple[UsualPrice, UsualPrice]:
        found = [w.store.get_usual(model_id, kind) for kind in PriceKind]
        if not all(found):
            w.pricing.set_usual(model_id, None)
            w.pricing.set_usual(model_id, None, PriceKind.JUNK)
            return keep(model_id)
        normal, junk = found
        assert normal
        assert junk
        return normal, junk

    w.pricing.refresh = keep  # type: ignore[method-assign]
    return w


@pytest.fixture
def w(tmp_path: Path) -> World:
    return world(tmp_path)


def start(w: World, notifier: Notifier | None = None) -> DealPipeline:
    """A new pipeline on the same store: the first start, or a restart."""
    return create_pipeline(
        source=w.source,
        limiter=w.limiter,
        listing_filter=w.listing_filter,
        deduper=w.deduper,
        pricing=w.pricing,
        judge=w.judge,
        ledger=w.ledger,
        notifier=notifier or w.telegram,
        store=w.store,
        packs=w.packs,
        config=w.config,
        clock=w.clock,
    )


async def run_for(w: World, pipeline: DealPipeline, minutes: float) -> None:
    end = w.clock.now() + timedelta(minutes=minutes)
    sleep = w.clock.sleep

    async def limited(seconds: float) -> None:
        if w.clock.now() >= end:
            raise Stop
        await sleep(seconds)

    w.clock.sleep = limited  # type: ignore[method-assign]
    try:
        with pytest.raises(Stop):
            await pipeline.run()
    finally:
        w.clock.sleep = sleep  # type: ignore[method-assign]


def sent_ids(w: World) -> list[str]:
    return [a.listing_id for a, _ in w.telegram.alerts]


async def test_block_stops_all_traffic_also_after_a_restart(w: World) -> None:
    w.source.fail_with = SourceBlocked("CAPTCHA")
    await run_for(w, start(w), 30)
    assert len(w.source.calls) == 1
    w.source.fail_with = None
    again = start(w)
    await run_for(w, again, 24 * 60)
    assert len(w.source.calls) == 1
    assert again.status().state is RunState.BLOCKED
    assert [n.kind for n in w.telegram.notices].count(NoticeKind.BLOCKED) == 1

    settings = w.store.global_settings()
    w.store.save_global_settings(settings.model_copy(update={"blocked_reason": None}))
    await run_for(w, again, 60)
    assert sent_ids(w)


@pytest.mark.parametrize("where", ["detail", "photo"])
async def test_block_in_the_middle_of_a_listing(w: World, tmp_path: Path, where: str) -> None:
    """The very next request is not made, and the listing is taken up again after the block."""
    real = w.source._request

    async def blocked(kind: str, argument: str) -> None:
        await real(kind, argument)
        if kind == where:
            raise SourceBlocked("403")

    w.source._request = blocked  # type: ignore[method-assign]
    await run_for(w, start(w), 60)
    assert [k for k, _ in w.source.calls].count(where) == 1
    assert w.source.calls[-1][0] == where

    w.source._request = real  # type: ignore[method-assign]
    settings = w.store.global_settings()
    w.store.save_global_settings(settings.model_copy(update={"blocked_reason": None}))
    await run_for(w, start(w), 60)
    calm = world(tmp_path)
    await run_for(calm, start(calm), 60)
    assert sorted(sent_ids(w)) == sorted(sent_ids(calm))


async def test_restarts_never_repeat_an_alert(w: World) -> None:
    await run_for(w, start(w), 60)
    first = sent_ids(w)
    assert first
    assert len(first) == len(set(first))
    for _ in range(3):
        w.clock.jump(timedelta(hours=8))
        await run_for(w, start(w), 60)
    assert sent_ids(w) == first


class Dying(FakeTelegram):
    """The process is killed before or after Telegram took the alert."""

    def __init__(self, *, delivers: bool) -> None:
        super().__init__()
        self._delivers = delivers

    async def send_alert(self, alert: Alert, photo: Photo | None) -> int:
        if self._delivers:
            await super().send_alert(alert, photo)
        raise Stop


@pytest.mark.parametrize("delivers", [True, False])
async def test_killed_while_sending(w: World, delivers: bool) -> None:
    """Not sent again, but not silently lost either: it shows in /status."""
    dying = Dying(delivers=delivers)
    await run_for(w, start(w, dying), 60)
    (stuck,) = w.store.unknown_delivery_alerts()
    restarted = start(w)
    await run_for(w, restarted, 60)
    assert stuck.listing_id not in sent_ids(w)
    assert restarted.status().unknown_delivery_alerts == 1
    assert w.telegram.alerts  # the others still go out


@pytest.mark.parametrize("method", ["create_alert", "save_result", "save_listing", "set_state"])
@pytest.mark.parametrize("call", [1, 2, 3, 20])
async def test_killed_before_or_after_any_save(
    w: World, tmp_path: Path, method: str, call: int
) -> None:
    """Whatever the step, after a restart every alert goes out exactly once."""
    calm = world(tmp_path)
    await run_for(calm, start(calm), 120)
    real, calls = getattr(w.store, method), 0

    def dies(*args: object) -> object:
        nonlocal calls
        calls += 1
        if calls == call:
            raise Stop
        result = real(*args)
        if calls == call + 1:
            raise Stop
        return result

    setattr(w.store, method, dies)
    for _ in range(2):
        try:
            await run_for(w, start(w), 60)
        except Stop:  # killed outside the loop, in create_pipeline
            continue
    setattr(w.store, method, real)
    await run_for(w, start(w), 120)
    assert sorted(sent_ids(w)) == sorted(sent_ids(calm))


async def test_unsure_is_not_sent_again_but_undelivered_is(w: World) -> None:
    w.telegram.fail_with = NotDelivered("offline")
    await run_for(w, start(w), 60)
    waiting = len(w.store.pending_alerts())
    assert waiting
    w.telegram.fail_with = DeliveryUnknown("cut off")
    await run_for(w, start(w), 1)
    unsure = [a.listing_id for a in w.store.unknown_delivery_alerts()]
    assert unsure
    w.telegram.fail_with = None
    await run_for(w, start(w), 60)
    assert len(sent_ids(w)) == waiting - len(unsure)
    assert not set(unsure) & set(sent_ids(w))
    assert all(a.late and a.state is AlertState.SENDING for a, _ in w.telegram.alerts)
