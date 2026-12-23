"""The fakes behave as the contracts say, so that packages built on them fit together."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from contracts.errors import AIUnavailable, BudgetExceeded, SourceBlocked
from contracts.models import (
    AIRequest,
    AIUsage,
    Alert,
    AlertDraft,
    AlertState,
    AlertTrigger,
    DealDecision,
    DealInput,
    DedupStatus,
    FeedbackKind,
    GlobalSettings,
    Heading,
    ListingStatus,
    ModelLimit,
    Outcome,
    PriceKind,
    ReadStage,
    RereadEntry,
    SearchQuery,
    SoldSample,
    SpendScope,
)
from contracts.rules import total_price_jpy
from fakes import FakeClock, World, invented_fixtures, make_world


@pytest.fixture
def w(tmp_path: Path) -> World:
    return make_world(tmp_path)


def decide(w: World, name: str) -> DealDecision:
    f = invented_fixtures()[name]
    assert f.expect is not None
    result = w.listing_filter.check_detail(f.listing, w.watch_ids[f.group])
    verdict = f.expect.verdict
    if verdict is not None and verdict.model_id == f.group:
        verdict = verdict.model_copy(update={"model_id": result.watch_id})
    return w.pricing.decide(DealInput(listing=f.listing, filter_result=result, verdict=verdict))


def edit(w: World, group: str, **change: object) -> None:
    watch = w.targets.watch(w.watch_ids[group])
    assert watch is not None
    w.store.update_watch(watch.watch_id, watch.spec.model_copy(update=change), watch.revision)


async def alert(w: World, name: str) -> Alert:
    f = invented_fixtures()[name]
    photo = await w.source.fetch_photo(f.listing.photo_urls[0])
    assert photo is not None
    decision = decide(w, name)
    model_id = decision.classification.model_id
    assert model_id is not None
    w.store.save_listing(
        f.listing,
        w.listing_filter.check_detail(f.listing, w.watch_ids[f.group]),
        w.deduper.photo_hash(photo),
        decision.total_jpy,
    )
    draft = AlertDraft(
        listing_id=f.listing.listing_id,
        watch_id=w.watch_ids[f.group],
        watch_name=w.targets[w.watch_ids[f.group]].name,
        trigger=AlertTrigger.NEW_LISTING,
        title=f.listing.title,
        url=f.listing.url,
        photo_url=photo.url,
        model_id=model_id,
        model_name=model_id,
        decision=decision,
        price_jpy=f.listing.price_jpy,
        shipping=f.listing.shipping,
        judged=True,
        event_at=w.clock.now(),
        created_at=w.clock.now(),
    )
    created = w.store.create_alert(draft)
    assert w.store.create_alert(draft).alert_id == created.alert_id
    return created


def test_filter_agrees_with_every_fixture(w: World) -> None:
    for f in invented_fixtures().values():
        assert f.expect is not None
        got = w.listing_filter.check_detail(f.listing, w.watch_ids[f.group])
        want = f.expect.filter
        assert got.drop_reason == want.drop_reason, f.fixture_id
        if got.passed:
            model = got.watch_id if want.model_id == f.group else want.model_id
            assert (got.model_id, got.junk, got.mods, got.bundle) == (
                model,
                want.junk,
                want.mods,
                want.bundle,
            ), f.fixture_id


@pytest.mark.parametrize(
    ("name", "outcome", "heading"),
    [
        ("good-gba-sp", Outcome.ALERT, Heading.GOOD),
        ("good-dmg-chakubarai", Outcome.ALERT, Heading.GOOD),
        ("good-vita-2000", Outcome.ALERT, Heading.GOOD),
        ("good-psp-3000", Outcome.ALERT, Heading.GOOD),
        ("good-gamecube", Outcome.ALERT, Heading.GOOD),
        ("bundle-gba-sp", Outcome.ALERT, Heading.GOOD),
        ("junk-gbc", Outcome.ALERT, Heading.JUNK),
        ("junk-untested-micro", Outcome.ALERT, Heading.JUNK),
        ("reshell-gba-ips", Outcome.ALERT, Heading.MODDED),
        ("unclear-vita-1000", Outcome.ALERT, Heading.CHECK_YOURSELF),
        ("reshell-hidden-ags-101", Outcome.TOO_EXPENSIVE, Heading.CHECK_YOURSELF),
        ("chakubarai-over-line-dsi-ll", Outcome.TOO_EXPENSIVE, Heading.GOOD),
        ("expensive-psp-go", Outcome.TOO_EXPENSIVE, Heading.GOOD),
        ("box-only-gba", Outcome.REJECTED, None),
        ("box-only-hidden-psp", Outcome.REJECTED, None),
        ("parts-gba-sp", Outcome.REJECTED, None),
        ("accessory-dmg", Outcome.REJECTED, None),
        ("fake-gb-micro", Outcome.REJECTED, None),
        ("injection-gbc", Outcome.REJECTED, None),
        ("good-headphones", Outcome.ALERT, Heading.GOOD),
        ("fake-headphones", Outcome.REJECTED, None),
        ("accessory-headphones", Outcome.REJECTED, None),
        ("good-lens", Outcome.ALERT, Heading.GOOD),
        ("unmet-lens", Outcome.SWITCHED_OFF, Heading.CHECK_YOURSELF),
    ],
)
def test_decisions(w: World, name: str, outcome: Outcome, heading: Heading | None) -> None:
    d = decide(w, name)
    assert (d.outcome, d.classification.heading) == (outcome, heading)


def test_fakes_never_alert_even_under_the_max(w: World) -> None:
    edit(w, "gb-micro", max_total_jpy=99999)
    assert decide(w, "fake-gb-micro").outcome is Outcome.REJECTED


def test_switches_mute_and_max(w: World) -> None:
    w.store.save_global_settings(GlobalSettings(junk_on=False, modded_on=False))
    assert decide(w, "junk-gbc").outcome is Outcome.SWITCHED_OFF
    assert decide(w, "reshell-gba-ips").outcome is Outcome.SWITCHED_OFF
    edit(w, "gba-sp", muted_models=("ags-001",))
    assert decide(w, "good-gba-sp").outcome is Outcome.MUTED
    w.pricing.set_usual("psp-n1000", None)
    assert decide(w, "expensive-psp-go").outcome is Outcome.NOT_ENOUGH_DATA
    edit(w, "psp", model_limits=(ModelLimit(model_id="psp-n1000", max_total_jpy=16000),))
    assert decide(w, "expensive-psp-go").outcome is Outcome.ALERT


def test_import_is_flagged_but_not_modded(w: World) -> None:
    f = invented_fixtures()["good-gba-sp"]
    listing = f.listing.model_copy(update={"title": "GBA SP AGS-101 本体"})
    result = w.listing_filter.check_detail(listing, w.watch_ids["gba-sp"])
    assert f.expect is not None
    assert f.expect.verdict is not None
    verdict = f.expect.verdict.model_copy(update={"model_id": "ags-101"})
    d = w.pricing.decide(DealInput(listing=listing, filter_result=result, verdict=verdict))
    assert d.outcome is Outcome.ALERT
    assert not d.classification.modded
    assert d.classification.heading is Heading.CHECK_YOURSELF
    assert "Backlit model: import or reshell" in d.risks


def test_editions_have_their_own_price(w: World) -> None:
    f = invented_fixtures()["junk-untested-micro"].listing
    title = "ゲームボーイミクロ ファミコンカラー 本体"
    listing = f.model_copy(update={"title": title, "description": "", "price_jpy": 9000})
    result = w.listing_filter.check_detail(listing, w.watch_ids["gb-micro"])
    d = w.pricing.decide(DealInput(listing=listing, filter_result=result, verdict=None))
    assert d.outcome is Outcome.NOT_ENOUGH_DATA  # 9,000 would be a deal for a plain unit
    sold = listing.model_copy(update={"status": ListingStatus.SOLD})
    found = w.listing_filter.classify_sold(sold, w.watch_ids["gb-micro"])
    assert found is not None
    assert found.model_id == "oxy-001-famicom"


def test_usual_price_needs_eight_sales(w: World) -> None:
    def samples(count: int) -> list[SoldSample]:
        return [
            SoldSample(
                listing_id=f"s{i}",
                model_id="cgb-001",
                kind=PriceKind.JUNK,
                total_jpy=1000 + i,
                seen_sold_at=w.clock.now(),
            )
            for i in range(count)
        ]

    w.pricing.record_sold(samples(7))
    assert w.pricing.refresh("cgb-001")[1].median_jpy is None
    w.pricing.record_sold(samples(8))
    normal, junk = w.pricing.refresh("cgb-001")
    assert (normal.median_jpy, junk.median_jpy, junk.sample_count) == (None, 1003, 8)


async def test_relist_is_suppressed_until_ten_percent_cheaper(w: World) -> None:
    other = invented_fixtures()["relist-gba-sp"].listing
    relist = other.model_copy(update={"title": invented_fixtures()["good-gba-sp"].listing.title})
    photo = await w.source.fetch_photo(relist.photo_urls[0])
    assert photo is not None
    photo_hash = w.deduper.photo_hash(photo)

    def status(total: int) -> DedupStatus:
        return w.deduper.check(relist, w.watch_ids["gba-sp"], photo_hash, total).status

    created = await alert(w, "good-gba-sp")
    assert status(5000) is DedupStatus.NEW  # not sent yet
    w.store.mark_sending(created.alert_id, late=False)
    w.store.mark_sent(created.alert_id, 1, w.clock.now())
    assert status(total_price_jpy(relist, w.config.deal)) is DedupStatus.RELIST
    assert status(4680) is DedupStatus.RELIST_CHEAPER
    by_photo = w.deduper.check(other, w.watch_ids["gba-sp"], photo_hash, 5000)
    assert by_photo.status is DedupStatus.POSSIBLE_RELIST
    assert by_photo.proceed
    assert w.deduper.is_seen(created.listing_id, w.watch_ids["gba-sp"])


async def test_alert_states_and_feedback(w: World) -> None:
    created = await alert(w, "good-gba-sp")
    w.store.mark_sending(created.alert_id, late=True)
    assert w.store.pending_alerts() == []
    with pytest.raises(ValueError, match="sending"):
        w.store.mark_sending(created.alert_id, late=True)
    assert [a.state for a in w.store.unknown_delivery_alerts()] == [AlertState.SENDING]
    for kind in (FeedbackKind.GOOD, FeedbackKind.BAD, FeedbackKind.MUTE, FeedbackKind.MUTE):
        w.store.add_feedback(created.alert_id, kind, w.clock.now())
    kinds = {f.kind for f in w.store.feedback_for(created.alert_id)}
    assert kinds == {FeedbackKind.BAD, FeedbackKind.MUTE}
    assert w.targets[created.watch_id].rules.muted_models == ("ags-001",)


async def test_purge_and_watch_limit(w: World) -> None:
    created = await alert(w, "good-gba-sp")
    await alert(w, "good-gamecube")
    for i, a in enumerate(w.store.pending_alerts()):
        now = w.clock.now() + timedelta(seconds=i)
        entry = RereadEntry(
            listing_id=a.listing_id,
            watch_id=a.watch_id,
            model_id=a.model_id,
            last_total_jpy=1,
            added_at=now,
            next_read_at=now,
        )
        w.store.put_reread(entry, limit=1)
    assert w.store.reread_count() == 1
    w.clock.jump(timedelta(days=31))
    assert w.store.purge(w.clock.now()).listings_stripped == 2
    assert w.store.purge(w.clock.now()).listings_stripped == 0
    assert w.store.reread_count() == 0
    assert w.store.get_stored(created.listing_id, w.watch_ids["gba-sp"]) is None
    assert w.store.get_record(created.listing_id, w.watch_ids["gba-sp"]) is not None
    kept = w.store.get_alert(created.alert_id)
    assert kept is not None
    assert (kept.photo_url, kept.decision.risks) == (None, ())


async def test_source(w: World) -> None:
    page = await w.source.search(SearchQuery(keywords="GBA SP", price_max_jpy=6000))
    assert [x.price_jpy for x in page.listings] == [900, 5500]  # newest first
    listing_id = page.listings[1].listing_id
    w.source.change(listing_id, status=ListingStatus.SOLD)
    sold = await w.source.search(SearchQuery(keywords="*", status=ListingStatus.SOLD))
    assert [x.listing_id for x in sold.listings] == [listing_id]
    w.source.remove(listing_id)
    assert await w.source.fetch_detail(listing_id) is None
    with pytest.raises(ValueError, match="photo url"):
        await w.source.fetch_photo("https://elsewhere.invalid/x.jpg")
    w.source.fail_with = SourceBlocked("CAPTCHA")
    with pytest.raises(SourceBlocked):
        await w.source.search(SearchQuery(keywords="*"))
    w.source.fail_with = None
    with pytest.raises(SourceBlocked):
        await w.source.search(SearchQuery(keywords="*"))
    w.source.clear_block()
    assert w.limiter.requests_today().count == 4


async def test_paid_ai_and_ledger(w: World) -> None:
    request = AIRequest(
        purpose="first_read",
        ai_model="claude-haiku-5-5",
        system="s",
        untrusted_text="t",
        json_schema={},
        max_output_tokens=4000,
    )
    w.paid_ai.answers.append({"ok": True})
    assert (await w.paid_ai.complete(request)).cost_micro_usd == 900
    assert w.ledger.totals().running_today_micro_usd == 900
    reserve = 2_000_000 - 900
    entry = w.ledger.reserve(SpendScope.RUNNING, "x", "claude-haiku-5-5", reserve)
    with pytest.raises(BudgetExceeded):
        await w.paid_ai.complete(request)
    w.ledger.reserve(SpendScope.BUILD, "x", "claude-haiku-5-5", 1)  # a cap of its own
    w.ledger.settle(entry, AIUsage(input_tokens=0, output_tokens=0), 0)
    with pytest.raises(ValueError, match="settled"):
        w.ledger.settle(entry, AIUsage(input_tokens=0, output_tokens=0), 0)
    w.clock.jump(timedelta(days=1))
    assert w.ledger.totals().running_today_micro_usd == 0


async def test_judge(w: World) -> None:
    f = invented_fixtures()["injection-gbc"]
    assert f.expect is not None
    found = w.listing_filter.check_detail(f.listing, w.watch_ids[f.group])
    result = await w.judge.judge(f.listing, found, [], ReadStage.FIRST)
    assert result.verdict.instructions_in_listing
    w.judge.fail_with[ReadStage.SECOND] = AIUnavailable("no key")
    with pytest.raises(AIUnavailable):
        await w.judge.judge(f.listing, found, [], ReadStage.SECOND)


async def test_manual_clock() -> None:
    clock = FakeClock(auto=False)
    woke: list[float] = []

    async def sleeper(seconds: float) -> None:
        await clock.sleep(seconds)
        woke.append(clock.monotonic())

    async with asyncio.TaskGroup() as group:
        group.create_task(sleeper(10))
        group.create_task(sleeper(5))
        await clock.advance(7)
        assert woke == [5]
        await clock.advance(3)
    assert woke == [5, 10]
