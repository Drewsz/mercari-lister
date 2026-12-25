"""The few that matter most: a block stops everything, and no alert goes out twice."""

import json
from collections import Counter
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from contracts.errors import (
    AIUnavailable,
    DeliveryUnknown,
    ListingRefused,
    NotDelivered,
    SourceBlocked,
    SourceChanged,
    SourceUnavailable,
    SourceUnreadable,
)
from contracts.interfaces import Notifier
from contracts.models import (
    Alert,
    AlertState,
    AsideReason,
    Comment,
    Damage,
    Heading,
    ItemKind,
    JudgeResult,
    ListingDetail,
    ListingStatus,
    NoticeKind,
    Photo,
    PriceKind,
    ReadStage,
    RunState,
    SearchPage,
    SearchQuery,
    Shipping,
    UsualPrice,
    WatchSpec,
    WatchState,
    Works,
)
from dealfinder.pipeline import create_pipeline
from dealfinder.pipeline.pipeline import DealPipeline
from dealfinder.pipeline.state import Memory
from fakes import FakeTelegram, World, make_world
from fakes.ai import GOOD_VERDICT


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
        targets=w.targets,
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
    kinds = (NoticeKind.BLOCKED, NoticeKind.STARTED)
    told = [n.text for n in w.telegram.notices if n.kind in kinds and "CAPTCHA" in n.text]
    assert len(told) == 2  # the block, and the restart that is still blocked
    assert all("/resume" in text and "/pause" not in text for text in told)

    settings = w.store.global_settings()
    w.store.save_global_settings(settings.model_copy(update={"blocked_reason": None}))
    await run_for(w, again, 60)
    assert sent_ids(w)


async def test_unusable_photos_of_one_listing_are_not_tried_to_the_end(w: World) -> None:
    """Each costs a request, and nothing says that the next one will do."""
    real, in_a_row = w.source._request, [0]

    async def odd(kind: str, argument: str) -> None:
        await real(kind, argument)
        in_a_row.append(in_a_row[-1] + 1 if kind == "photo" else 0)
        if kind == "photo":
            raise SourceChanged("photo: not an image we can use")

    w.source._request = odd  # type: ignore[method-assign]
    await run_for(w, start(w), 120)
    assert max(in_a_row) == 2
    assert w.telegram.alerts  # read without photos


async def test_unreadable_pages_cost_no_listing_and_need_no_owner(w: World) -> None:
    real, until = w.source._request, w.clock.now() + timedelta(minutes=50)

    async def unreadable(kind: str, argument: str) -> None:
        if w.clock.now() < until and (kind != "search" or w.source.calls):
            raise SourceUnreadable("3 unknown pages in a row")
        await real(kind, argument)

    w.source._request = unreadable  # type: ignore[method-assign]
    await run_for(w, start(w), 180)
    assert sent_ids(w)
    assert w.store.global_settings().blocked_reason is None
    told = [n.text for n in w.telegram.notices if n.kind is NoticeKind.NO_POLL]
    assert len(told) == 1
    assert "could not be read" in told[0]
    assert NoticeKind.RECOVERED in [n.kind for n in w.telegram.notices]


@pytest.mark.parametrize("where", ["detail", "photo"])
async def test_block_in_the_middle_of_a_listing(w: World, tmp_path: Path, where: str) -> None:
    """The very next request is not made. Afterwards the listing is taken up again, unless its own
    page was refused: that page would only bring the next block."""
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
    refused = next(i for k, i in w.source.calls if k == where) if where == "detail" else None
    assert [i for k, i in w.source.calls if k == "detail"].count(refused or "") == bool(refused)
    assert sorted(sent_ids(w)) == sorted(i for i in sent_ids(calm) if i != refused)


@pytest.mark.parametrize("twice", [False, True])
async def test_one_refused_listing_costs_minutes_and_a_second_stops(w: World, twice: bool) -> None:
    """After the first: nothing for 15 minutes, then a search, and only then other pages."""
    real, refused = w.source._request, list[tuple[int, datetime, str]]()

    async def refuses(kind: str, argument: str) -> None:
        await real(kind, argument)
        if kind == "detail" and len(refused) < 1 + twice:
            refused.append((len(w.source.calls), w.clock.now(), argument))
            raise ListingRefused("HTTP 403 from the item data")
        if refused and len(w.source.calls) == refused[0][0] + 1:
            assert kind == "search"
            assert w.clock.now() - refused[0][1] >= timedelta(minutes=15)

    w.source._request = refuses  # type: ignore[method-assign]
    await run_for(w, start(w), 5)
    await run_for(w, start(w), 120)  # a restart does not cut the wait short
    ids = [i for k, i in w.source.calls if k == "detail"]
    assert all(ids.count(i) == 1 for _, _, i in refused)
    reason = w.store.global_settings().blocked_reason
    if not twice:
        assert reason is None
        assert sent_ids(w)
        assert {n.kind for n in w.telegram.notices} == {NoticeKind.STARTED}
        return
    assert "second within an hour" in str(reason)
    assert w.limiter.blocked_reason()
    assert len(w.source.calls) == refused[1][0]

    settings = w.store.global_settings()
    w.store.save_global_settings(settings.model_copy(update={"blocked_reason": None}))
    await run_for(w, start(w), 10)  # the owner's word counts at once
    assert len(w.source.calls) > refused[1][0]


def follow_ups(w: World) -> list[str]:
    return [n.text for n in w.telegram.notices if n.kind is NoticeKind.FOLLOW_UP]


async def alerted(w: World, pipeline: DealPipeline) -> Alert:
    """The first alert that Claude read as working."""
    await run_for(w, pipeline, 30)
    return next(a for a, _ in w.telegram.alerts if a.works is Works.YES)


def answer(w: World, alert: Alert, works: Works) -> None:
    """The seller writes a comment, and Claude reads the listing so from now on."""
    w.source.change(alert.listing_id, comments=(Comment(by_seller=True, text="電源は入りません"),))
    for stage in ReadStage:
        w.judge.verdicts[alert.listing_id, stage] = GOOD_VERDICT.model_copy(
            update={"model_id": alert.model_id, "works": works}
        )


async def test_a_comment_after_the_alert_is_told_once(w: World) -> None:
    pipeline = start(w)
    alert = await alerted(w, pipeline)
    answer(w, alert, Works.NO)
    await run_for(w, pipeline, 90)
    (text,) = follow_ups(w)
    assert "does not work" in text
    assert "The alert said: works." in text
    assert alert.url in text
    assert "電源" not in text
    await run_for(w, start(w), 30 * 60)
    assert len(follow_ups(w)) == 1
    assert len(sent_ids(w)) == len(set(sent_ids(w)))


async def test_without_news_a_follow_up_costs_four_pages_and_no_read(w: World) -> None:
    pipeline = start(w)
    alert = await alerted(w, pipeline)
    calls, reads = len(w.source.calls), len(w.judge.calls)
    await run_for(w, pipeline, 40 * 60)
    assert w.source.calls[calls:].count(("detail", alert.listing_id)) == 4
    assert alert.listing_id not in [i for i, *_ in w.judge.calls[reads:]]
    assert follow_ups(w) == []


async def test_a_sold_listing_is_not_followed(w: World) -> None:
    pipeline = start(w)
    alert = await alerted(w, pipeline)
    answer(w, alert, Works.NO)
    w.source.change(alert.listing_id, status=ListingStatus.SOLD)
    calls = len(w.source.calls)
    await run_for(w, pipeline, 30 * 60)
    assert w.source.calls[calls:].count(("detail", alert.listing_id)) == 1
    assert follow_ups(w) == []


async def test_without_an_active_watch_nothing_is_requested(w: World) -> None:
    for watch in w.store.watches():
        w.store.set_watch_state(watch.watch_id, WatchState.PAUSED)
    pipeline = start(w)
    await run_for(w, pipeline, 24 * 60)
    assert w.source.calls == []
    assert pipeline.status().state is RunState.IDLE
    assert [n.kind for n in w.telegram.notices] == [NoticeKind.STARTED]


async def test_edits_do_not_repeat_alerts(w: World) -> None:
    """After an edit all listings count as new, but not those that alerted."""
    pipeline = start(w)
    await run_for(w, pipeline, 120)
    first = sent_ids(w)
    for watch in w.store.watches():
        spec = watch.spec.model_copy(update={"percent_of_usual": 71})
        w.store.update_watch(watch.watch_id, spec, watch.revision)
    await run_for(w, pipeline, 240)
    assert len(sent_ids(w)) == len(set(sent_ids(w)))
    assert set(first) <= set(sent_ids(w))


async def test_pause_cancels_what_waits(w: World) -> None:
    w.telegram.fail_with = NotDelivered("offline")
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    assert w.store.pending_alerts()
    for watch in w.store.watches():
        w.store.set_watch_state(watch.watch_id, WatchState.PAUSED)
    w.telegram.fail_with = None
    await run_for(w, pipeline, 60)
    assert sent_ids(w) == []
    assert w.store.pending_alerts() == []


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

    async def send_alert(self, alert: Alert, photo: Photo | None, *, silent: bool = False) -> int:
        if self._delivers:
            await super().send_alert(alert, photo, silent=silent)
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


def change_and_drop(w: World) -> str:
    """The seller of a listing that was too expensive admits a fault and halves the price."""
    (entry, *_) = [e for i in w.watch_ids.values() for e in w.store.reread_entries(i)]
    stored = w.store.get_stored(entry.listing_id, entry.watch_id)
    assert stored
    assert stored.results
    broken = stored.results[0].verdict.model_copy(update={"works": Works.NO})
    for stage in ReadStage:
        w.judge.verdicts[(entry.listing_id, stage)] = broken
    price = max(500, stored.detail.price_jpy // 5)
    w.source.change(entry.listing_id, price_jpy=price, description="音が出ません")
    return entry.listing_id


@pytest.mark.parametrize("killed", [False, True])
async def test_a_changed_listing_is_read_again_before_an_alert(w: World, killed: bool) -> None:
    await run_for(w, start(w), 60)
    listing_id = change_and_drop(w)
    calls = len(w.judge.calls)
    if killed:  # with the new page saved and only the old verdicts beside it
        judge = w.judge.judge

        async def dies(*args: object) -> None:
            raise Stop

        w.judge.judge = dies  # type: ignore[assignment]
        await run_for(w, start(w), 7 * 60)
        w.judge.judge = judge  # type: ignore[method-assign]
    await run_for(w, start(w), 7 * 60)
    assert (listing_id, ReadStage.FIRST) in [c[:2] for c in w.judge.calls[calls:]]
    (alert,) = [a for a, _ in w.telegram.alerts if a.listing_id == listing_id]
    assert alert.decision.classification.heading is Heading.JUNK


async def test_steering_seen_by_the_first_read_survives_the_second(w: World) -> None:
    calm = "m90000000002"
    await run_for(w, start(w), 60)
    (before,) = [a for a, _ in w.telegram.alerts if a.listing_id == calm]
    assert not before.decision.classification.unclear

    again = world(w.config.storage.db_path.parent)
    first = GOOD_VERDICT.model_copy(
        update={"model_id": before.model_id, "instructions_in_listing": True}
    )
    clean = first.model_copy(update={"instructions_in_listing": False})
    again.judge.verdicts[(calm, ReadStage.FIRST)] = first
    again.judge.verdicts[(calm, ReadStage.SECOND)] = clean
    await run_for(again, start(again), 60)
    (after,) = [a for a, _ in again.telegram.alerts if a.listing_id == calm]
    assert after.decision.classification.unclear


def lens_world(tmp_path: Path, on_sale: int, price_jpy: int) -> tuple[World, str]:
    """One watch without a pack, 20 sales at 10,000 yen and so many old listings."""
    w = make_world(tmp_path, watches=False)
    watch_id = w.store.add_watch(WatchSpec(name="Lens", phrases=("XQ100",))).watch_id
    for i in range(20):
        offer(w, f"m1{i:04d}", 10_000, status=ListingStatus.SOLD)
    for i in range(on_sale):
        offer(w, f"m2{i:04d}", price_jpy)
    return w, watch_id


def offer(w: World, number: str, price_jpy: int, **more: object) -> None:
    like = w.source._listings["m90000000002"]
    update = {
        "listing_id": number,
        "title": f"XQ100 本体 {number}",
        "price_jpy": price_jpy,
        "description": "動作確認済みです",
        "seller_hash": f"{int(number[1:]):032x}",
        "listed_at": w.clock.now(),
        "photo_urls": (f"https://photos.example.invalid/{number}/1.png",),
    }
    w.source.put(like.model_copy(update=update | more))
    good = GOOD_VERDICT.model_copy(update={"model_id": "w1"})
    for stage in ReadStage:
        w.judge.verdicts[(number, stage)] = good


@pytest.mark.parametrize(("cap", "some_open"), [(20, False), (60, True)])
async def test_searches_run_to_midnight_whatever_waits(
    w: World, tmp_path: Path, cap: int, some_open: bool
) -> None:
    """21:00 JST: twelve polls to come. Openings, photos and prices get only what those leave."""
    w, watch_id = lens_world(tmp_path, on_sale=60, price_jpy=8_500)
    watch = w.targets.watch(watch_id)
    assert watch
    spec = watch.spec.model_copy(update={"max_total_jpy": 9_600})
    w.store.update_watch(watch_id, spec, watch.revision)
    pace = w.config.pace.model_copy(update={"max_requests_per_day": cap})
    w.config = w.config.model_copy(update={"pace": pace})
    polls: list[datetime] = []
    search = w.source.search

    async def noted(query: SearchQuery) -> SearchPage:
        if query.status is ListingStatus.ON_SALE:
            polls.append(w.clock.now())
        return await search(query)

    w.source.search = noted  # type: ignore[method-assign]
    await run_for(w, start(w), 179)
    assert len(polls) >= 12
    assert max(b - a for a, b in pairwise(polls)) < timedelta(minutes=17)
    assert bool(w.telegram.alerts) is some_open
    assert len(w.source.calls) <= cap


async def test_a_fall_seen_by_a_search_alerts_at_once(w: World, tmp_path: Path) -> None:
    """Also when it was too dear for the re-read list. The page is opened again only once."""
    w, watch_id = lens_world(tmp_path, on_sale=1, price_jpy=9_900)
    w.source.change("m20000", shipping=Shipping.SELLER_PAYS)
    pipeline = start(w)
    await run_for(w, pipeline, 30)
    assert [k for k, _ in w.source.calls].count("detail") == 1
    assert w.store.reread_entries(watch_id) == []
    w.source.change("m20000", price_jpy=5_000)
    await run_for(w, pipeline, 60)
    assert sent_ids(w) == ["m20000"]
    assert [k for k, _ in w.source.calls].count("detail") == 2


@pytest.mark.parametrize(("failures", "judged"), [(2, True), (99, False)])
async def test_a_listing_waits_for_claude(
    w: World, tmp_path: Path, failures: int, judged: bool
) -> None:
    w, _ = lens_world(tmp_path, on_sale=1, price_jpy=5_000)
    judge, asked = w.judge.judge, 0

    async def fails(*args: Any) -> JudgeResult:
        nonlocal asked
        asked += 1
        if asked <= failures:
            raise AIUnavailable("overloaded")
        return await judge(*args)

    w.judge.judge = fails  # type: ignore[assignment]
    await run_for(w, start(w), 60)
    ((alert, _),) = w.telegram.alerts
    assert alert.judged is judged
    if not judged:
        assert asked == 4


async def test_a_verdict_on_one_photo_decides_no_alert(w: World, tmp_path: Path) -> None:
    """Too dear to alert: one photo. Once it may alert, it is read again with four, then ten."""
    w, watch_id = lens_world(tmp_path, on_sale=0, price_jpy=0)
    urls = tuple(f"https://photos.example.invalid/m30000/{i}.png" for i in range(12))
    offer(w, "m30000", 8_500, photo_urls=urls)
    good = w.judge.verdicts["m30000", ReadStage.FIRST]
    w.judge.verdicts["m30000", ReadStage.FIRST] = good.model_copy(
        update={"item_kind": ItemKind.OTHER}
    )
    judge, shown = w.judge.judge, []

    async def noted(*args: Any) -> JudgeResult:
        shown.append(len(args[2]))
        return await judge(*args)

    w.judge.judge = noted  # type: ignore[assignment]
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    assert shown == [1]
    assert [k for k, _ in w.source.calls].count("photo") == 1
    assert w.store.reread_entries(watch_id) == []

    w.judge.verdicts["m30000", ReadStage.FIRST] = good
    w.source.change("m30000", price_jpy=5_000)
    await run_for(w, start(w), 60)
    assert shown == [1, 4, 10]
    assert sent_ids(w) == ["m30000"]


@pytest.mark.parametrize("sound", [True, False])
async def test_sold_as_junk_gets_a_second_read_and_alerts_only_if_that_finds_it_working(
    w: World, tmp_path: Path, sound: bool
) -> None:
    """Too dear for junk, a deal as a working unit, and "junk" only in words that may mean no
    returns: the second read decides, and the first alone never does."""
    w, watch_id = lens_world(tmp_path, on_sale=0, price_jpy=0)
    offer(
        w, "m30000", 5_500, description="動作確認済みです。古い物なのでジャンク扱いでお願いします"
    )
    if not sound:
        good = w.judge.verdicts["m30000", ReadStage.SECOND]
        w.judge.verdicts["m30000", ReadStage.SECOND] = good.model_copy(
            update={"damage_level": Damage.MAJOR, "damage": ("lines across the screen",)}
        )
    await run_for(w, start(w), 60)
    stored = w.store.get_stored("m30000", watch_id)
    assert stored is not None
    assert stored.filter_result.as_is
    assert [r.stage for r in stored.results] == [ReadStage.FIRST, ReadStage.SECOND]
    assert sent_ids(w) == (["m30000"] if sound else [])
    if sound:
        decision = w.telegram.alerts[0][0].decision
        assert not decision.classification.junk
        assert any(line.startswith("seller sells it as junk") for line in decision.risks)


async def test_one_report_each_morning(w: World) -> None:
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    w.clock.jump(timedelta(hours=5))
    await run_for(w, pipeline, 5 * 60 + 30)  # to 08:30 JST
    await run_for(w, start(w), 120)
    (report,) = [n.text for n in w.telegram.notices if n.kind is NoticeKind.DAILY]
    assert len(report) < 900
    assert report.startswith("Yesterday: ")
    assert "the Mac slept" in report


async def test_an_update_keeps_the_queue(w: World) -> None:
    """The state of the version before, with a notice of a kind that is gone."""
    at = w.clock.now().isoformat()
    waiting = {"listing_id": "m90000000002", "watch_id": w.targets.active()[0].watch_id}
    old = {
        "queue": {"a": waiting | {"at": at, "found_at": at, "closed": True, "backlog": True}},
        "notices": [{"kind": "too_broad", "text": "x"}, {"kind": "error", "text": "y"}],
        "opened": {"w1": 3},
    }
    w.store.set_state("pipeline", json.dumps(old))
    saved = Memory(w.store).saved
    assert list(saved.queue) == ["a"]
    assert [n.text for n in saved.notices] == ["y"]


async def test_too_dear_is_left_closed_until_it_gets_cheaper(w: World, tmp_path: Path) -> None:
    w, watch_id = lens_world(tmp_path, on_sale=3, price_jpy=12_000)
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    offer(w, "m30000", 10_001)
    await run_for(w, pipeline, 60)
    assert "detail" not in [kind for kind, _ in w.source.calls]
    assert w.store.unalerted(watch_id) == []

    for number in ("m20001", "m30000"):  # one of the first day's, below all the others, and a new
        w.source.change(number, price_jpy=5_000)
    await run_for(w, pipeline, 20)
    assert sorted(sent_ids(w)) == ["m20001", "m30000"]
    assert not any(a.late for a, _ in w.telegram.alerts)
    watch = w.targets.watch(watch_id)
    assert watch
    w.store.update_watch(
        watch_id, watch.spec.model_copy(update={"max_total_jpy": 13_000}), watch.revision
    )
    await run_for(w, pipeline, 60)
    assert sorted(sent_ids(w)) == ["m20000", "m20001", "m20002", "m30000"]


async def test_searches_keep_their_pace_under_load(w: World, tmp_path: Path) -> None:
    """More new listings than can be opened: the search still goes first."""
    w, _ = lens_world(tmp_path, on_sale=0, price_jpy=0)
    judge = w.judge.judge

    async def slow(*args: Any) -> JudgeResult:
        await w.clock.sleep(120)
        return await judge(*args)

    w.judge.judge = slow  # type: ignore[assignment]
    polls: list[datetime] = []
    search = w.source.search

    async def busy(query: SearchQuery) -> SearchPage:
        if query.status is ListingStatus.ON_SALE:
            for i in range(10):
                offer(w, f"m3{len(polls):02d}{i:02d}", 8_500)
            polls.append(w.clock.now())
        return await search(query)

    w.source.search = busy  # type: ignore[method-assign]
    await run_for(w, start(w), 150)
    assert len(polls) >= 8
    assert max(b - a for a, b in pairwise(polls)) < timedelta(minutes=18)


@pytest.mark.parametrize("restart", [False, True])
async def test_listings_wait_for_the_first_usual_price(
    w: World, tmp_path: Path, restart: bool
) -> None:
    """A sold page that fails, or a kill while it is read, must not cost the deals on sale."""
    w, _ = lens_world(tmp_path, on_sale=3, price_jpy=5_000)
    search, failed = w.source.search, 0

    async def fails_once(query: SearchQuery) -> SearchPage:
        nonlocal failed
        if query.status is ListingStatus.SOLD and not failed:
            failed += 1
            raise Stop if restart else SourceUnavailable("timeout")
        return await search(query)

    w.source.search = fails_once  # type: ignore[method-assign]
    if restart:
        await run_for(w, start(w), 5)
    await run_for(w, start(w), 60)
    assert sorted(sent_ids(w)) == ["m20000", "m20001", "m20002"]


async def test_a_block_met_by_another_process(w: World) -> None:
    """It becomes our own block, and only the owner lifts it."""
    w.limiter.block("429 elsewhere")
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    assert w.source.calls == []
    assert w.store.global_settings().blocked_reason == "429 elsewhere"
    assert [n.kind for n in w.telegram.notices].count(NoticeKind.BLOCKED) == 1
    await run_for(w, start(w), 60)
    assert w.limiter.blocked_reason() is not None

    settings = w.store.global_settings()
    w.store.save_global_settings(settings.model_copy(update={"blocked_reason": None}))
    await run_for(w, start(w), 60)  # cleared just before a restart
    assert w.limiter.blocked_reason() is None
    assert sent_ids(w)
    assert [n.kind for n in w.telegram.notices].count(NoticeKind.BLOCKED) == 1


async def test_a_risen_usual_price_alerts_at_the_next_reread(w: World, tmp_path: Path) -> None:
    """A near miss stays at its price while the usual price rises: the re-read must see the deal."""
    w, watch_id = lens_world(tmp_path, on_sale=1, price_jpy=8_500)
    pace = w.config.pace.model_copy(update={"reread_hours": 2})  # before the day's prices
    w.config = w.config.model_copy(update={"pace": pace})
    pipeline = start(w)
    await run_for(w, pipeline, 30)
    assert [e.listing_id for e in w.store.reread_entries(watch_id)] == ["m20000"]
    w.pricing.set_usual(watch_id, 15_000)  # by hand: nothing tells the pipeline
    await run_for(w, pipeline, 60)
    assert sent_ids(w) == []
    await run_for(w, pipeline, 60)
    assert sent_ids(w) == ["m20000"]


async def test_a_risen_usual_price_decides_what_is_stored_again(w: World, tmp_path: Path) -> None:
    """Soon after the day's prices, not at the next re-read, and also what is on no list. Each
    page is opened once more, also when the app was started again in between."""
    w, watch_id = lens_world(tmp_path, on_sale=3, price_jpy=9_900)
    w.source.change("m20000", shipping=Shipping.SELLER_PAYS)  # too dear for the re-read list
    w.source.change("m20001", price_jpy=8_500)  # a near miss
    w.source.change("m20002", price_jpy=10_200, shipping=Shipping.SELLER_PAYS)  # never opened
    await run_for(w, start(w), 30)
    assert [e.listing_id for e in w.store.reread_entries(watch_id)] == ["m20001"]
    assert sent_ids(w) == []
    for i in range(30):
        offer(w, f"m4{i:04d}", 15_000, status=ListingStatus.SOLD)
    w.clock.jump(timedelta(hours=12))  # to the next day in Japan: its sold page is read again
    await run_for(w, start(w), 30)
    assert sorted(sent_ids(w)) == ["m20000", "m20001", "m20002"]
    w.clock.jump(timedelta(hours=24))
    await run_for(w, start(w), 8 * 60)
    assert len(sent_ids(w)) == 3
    opened = Counter(what for kind, what in w.source.calls if kind == "detail")
    # The alert's own look back comes on top: 1, 4, 12 and 24 hours later.
    assert all(opened[i] <= 2 + 4 for i in ("m20000", "m20001"))


async def test_what_is_set_aside_is_recorded_with_its_reason(w: World, tmp_path: Path) -> None:
    w, watch_id = lens_world(tmp_path, on_sale=1, price_jpy=12_000)
    offer(w, "m30000", 3_000, title="XQ100 箱のみ")
    await run_for(w, start(w), 30)
    cheap, dear = w.store.asides(watch_id=watch_id)
    assert (cheap.listing_id, cheap.reason, cheap.price_jpy) == (
        "m30000",
        AsideReason.FILTER,
        3_000,
    )
    assert "skip_word" in cheap.detail
    assert (dear.listing_id, dear.reason, dear.limit_jpy) == (
        "m20000",
        AsideReason.TOO_DEAR,
        10_000,
    )
    assert "detail" not in [kind for kind, _ in w.source.calls]
    w.store.purge(w.clock.now() + timedelta(days=31))
    assert w.store.asides(watch_id=watch_id) == []


async def test_a_page_that_keeps_failing_is_tried_a_few_times_more(
    w: World, tmp_path: Path
) -> None:
    """Three times at once, then once a day twice: the fault may have been ours."""
    w, watch_id = lens_world(tmp_path, on_sale=1, price_jpy=5_000)
    fetch = w.source.fetch_detail

    async def fails(listing_id: str) -> ListingDetail | None:
        await fetch(listing_id)
        raise SourceChanged("item page: unknown layout")

    w.source.fetch_detail = fails  # type: ignore[method-assign]
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    assert [k for k, _ in w.source.calls].count("detail") == 3
    (aside,) = w.store.asides(watch_id=watch_id)
    assert aside.reason is AsideReason.GAVE_UP
    await run_for(w, pipeline, 4 * 24 * 60)
    assert [k for k, _ in w.source.calls].count("detail") == 5
    w.source.fetch_detail = fetch  # type: ignore[method-assign]
    await run_for(w, pipeline, 2 * 24 * 60)
    assert sent_ids(w) == []


async def test_a_fall_on_a_later_page_is_found(w: World, tmp_path: Path) -> None:
    """Forty too dear to open: thirty on the first page. One of the others gets cheaper."""
    w, _ = lens_world(tmp_path, on_sale=40, price_jpy=12_000)
    for i in range(40):
        w.source.change(f"m2{i:04d}", listed_at=w.clock.now() - timedelta(minutes=i))
    pipeline = start(w)
    await run_for(w, pipeline, 30)
    assert "detail" not in [kind for kind, _ in w.source.calls]
    w.source.change("m20035", price_jpy=5_000)
    await run_for(w, pipeline, 180)  # until just before the night
    assert sent_ids(w) == ["m20035"]
    assert [k for k, _ in w.source.calls].count("detail") <= 2  # with a look back at the alert


async def test_after_a_stop_a_deal_does_not_wait_for_all_searches(w: World) -> None:
    pipeline = start(w)
    await run_for(w, pipeline, 60)
    w.clock.jump(timedelta(hours=3))
    like, before = w.source._listings["m90000000002"], len(w.source.calls)
    photos = ("https://photos.example.invalid/m91000000002/1.png",)
    update = {"listing_id": "m91000000002", "seller_hash": "9" * 32, "photo_urls": photos}
    w.source.put(like.model_copy(update=update | {"listed_at": w.clock.now()}))
    await run_for(w, pipeline, 30)
    assert "m91000000002" in sent_ids(w)
    calls = w.source.calls[before:]
    searches = [kind for kind, _ in calls[: calls.index(("detail", "m91000000002"))]]
    assert searches.count("search") < 4  # of eleven that were due
