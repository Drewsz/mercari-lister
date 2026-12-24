"""The owner's story, told through what he sees in the chat and what Mercari is asked for. What goes
wrong on the way is in test_owner_trouble.py, his other buttons in test_owner_buttons.py."""

from datetime import timedelta
from pathlib import Path

import pytest

from contracts.fixtures import load_fixtures, load_search_pages
from contracts.matching import filter_listing, plain_target
from contracts.models import ItemCondition, ListingStatus, WatchSpec
from fakes.source import draw
from tests.e2e.world import SP, Day, as_jpeg, real_packs

SP_WATCH = "Watch: Game Boy Advance SP"
RECORDED = Path(__file__).parents[2] / "fixtures" / "real"
RECORDED_EACH = 6  # listings of each pack: all of them would take hours of market time


# --- 1. First start ---------------------------------------------------------------------------


async def test_first_start_with_packs(day: Day) -> None:
    day.usual_prices()
    good = day.offer(f"{SP} 本体 AGS-001 動作品", 5_000, seller="tidy")
    junk = day.offer(f"{SP} 本体 ジャンク", 2_000, sees={"works": "untested"})
    modded = day.offer(
        f"{SP} 本体 IPS液晶 外装交換", 5_000, sees={"altered": "yes", "alterations": ["new screen"]}
    )
    bundle = day.offer(f"{SP} 本体 ソフト付き", 5_000, sees={"bundle": True})
    unsure = day.offer(f"<b>{SP}</b> 本体 @someone", 5_000, sees={"works": "unclear"})
    never_opened = [day.offer(f"{SP} 箱のみ", 500), day.offer(f"GBASP風 {SP} 本体", 3_000)]
    never_told = [
        day.offer(f"{SP} 元箱あり", 1_500, sees={"item_kind": "packaging"}),
        day.offer(f"{SP} 本体 美品", 4_000, sees={"authenticity": "fake"}),
    ]

    await day.start()
    assert day.chat.saying("Started.")
    listed = await day.says("/list")
    assert f"{len(real_packs())} active" in listed.text
    await day.wait(minutes=20)

    (alert,) = day.chat.alerts_for(good)
    url = day.market.listings[good].photo_urls[0]
    assert alert.photo == draw(url)
    assert "Game Boy Advance SP" in (first := alert.text.split("\n")[0])
    assert "¥5,000" in first
    assert "under usual" in first
    assert alert.marks == "<b>GOOD</b>"
    for part in ("Works", "Shipping included", "Usual price: ¥"):
        assert part in alert.text
    assert SP_WATCH in alert.text
    assert alert.links == {"Open listing": day.market.listings[good].url}
    assert list(alert.buttons) == ["Good", "Bad", "Mute model", "Open watch"]
    await day.press(alert, "Good")
    assert day.chat.toasts[-1] == "Marked as good."

    headings = {
        junk: "<b>JUNK</b>",
        modded: "<b>MODDED</b>",
        bundle: "<b>GOOD | BUNDLE</b>",
        unsure: "<b>CHECK YOURSELF</b>",
    }
    for listing_id, heading in headings.items():
        (alert,) = day.chat.alerts_for(listing_id)
        assert alert.marks == heading
    assert "Usual junk price" in day.chat.alerts_for(junk)[0].text

    # The same seller again: another title, the same picture.
    again = day.offer(f"{SP} 本体 値下げ中", 5_000, seller="tidy", picture=as_jpeg(draw(url)))
    await day.wait(minutes=20)
    assert "Possible relist" in day.chat.alerts_for(again)[0].text

    assert len(day.chat.alerts) == 6
    assert all(day.market.asked("item", x) == 0 for x in never_opened)
    assert all(day.market.asked("item", x) == 1 for x in never_told)


# --- 2. The owner's own watch -----------------------------------------------------------------


async def test_owner_adds_changes_and_pauses_a_watch(day: Day) -> None:
    day.clock.jump(timedelta(hours=1, minutes=30))  # 22:30 JST
    await day.start()
    sentence = "wireless headphones WH-1000XM4 under 15000, only black"
    day.claude.watches[sentence] = WatchSpec(
        name="Sony WH-1000XM4",
        phrases=("WH-1000XM4",),
        price_max_jpy=15_000,
        max_total_jpy=15_000,
        must_have=("black",),
    )
    black: dict[str, object] = {"must_haves": "met"}
    title = "SONY WH-1000XM4 ヘッドホン"
    first = day.offer(f"{title} 黒", 14_000, sees=black)
    white = day.offer(f"{title} 白", 9_000, sees={"must_haves": "not_met", "unmet": ["black"]})
    dear = day.offer(f"{title} 黒 未使用", 16_000, sees=black)

    proposal = await day.says(sentence)
    assert "Must have: <b>black</b>" in proposal.text
    await day.wait(minutes=20)
    assert day.market.asked("search", "WH-1000XM4") == 0, "nothing before Confirm"
    card = await day.press(proposal, "Confirm")
    assert "Saved. This is now in force" in card.text
    await day.wait(minutes=20)
    (alert,) = day.chat.alerts
    assert day.chat.alerts_for(first) == [alert]
    assert "Within your max of ¥15,000" in alert.text
    assert "not enough data" in alert.text
    assert "Pause watch" in alert.buttons
    assert day.market.asked("item", white) == 1
    assert day.market.asked("item", dear) == 0

    # Condition with buttons, price with a command; no restart.
    watch_id = card.buttons["Pause"].split(":")[-1]
    question = await day.press(card, "Condition")
    assert "good or better" in (await day.press(question, "Good or better")).text
    assert "up to ¥12,000" in (await day.says(f"/set {watch_id} price 12000")).text
    worn = day.offer(f"{title} 黒 使用感あり", 9_000, condition=ItemCondition.FAIR, sees=black)
    over = day.offer(f"{title} 黒 箱付き", 13_000, sees=black)
    fits = day.offer(f"{title} 黒 美品", 11_000, sees=black)
    await day.wait(minutes=20)
    assert day.chat.alerts_for(fits) == day.chat.alerts[1:]
    assert len(day.chat.alerts) == 2
    assert "Within your max of ¥12,000" in day.chat.alerts[-1].text
    assert day.claude.reads(worn) == 0
    assert day.market.asked("item", over) == 0

    assert "Paused." in (await day.says(f"/pause {watch_id}")).text
    paused_at = day.now
    late = day.offer(f"{title} 黒 極美品", 8_000, sees=black)
    await day.wait(hours=1)  # into the next JST day, with its sold pages
    assert day.market.asked("search", since=paused_at) > 0, "the other watches go on"
    for kind in ("search", "sold"):
        assert day.market.asked(kind, "WH-1000XM4", since=paused_at) == 0
    for listing_id in (first, white, worn, over, fits, late):
        assert day.market.asked("item", listing_id, since=paused_at) == 0
        assert day.market.asked("photo", listing_id, since=paused_at) == 0
    assert len(day.chat.alerts) == 2


# --- Usual prices, as the real source sees them -------------------------------------------------


async def test_usual_price_is_not_raised_by_unknown_shipping(day: Day) -> None:
    day.sold(f"{SP} 本体", [10_000] * 9)  # all with shipping included
    dear = day.offer(f"{SP} 本体", 7_500)
    await day.start()
    await day.wait(minutes=20)
    assert not day.chat.alerts_for(dear), "75% of the usual price is no deal"


# --- Recorded listings --------------------------------------------------------------------------


async def test_recorded_listings(day: Day) -> None:
    """With a Claude that likes everything and a max price above all, only the filters stand in
    the way: what they pass alerts once, what they drop never."""
    recorded = load_fixtures(RECORDED)
    # One of each seller, so that no relist rule comes in between.
    fixtures = list(
        {f.listing.seller_hash: f for f in recorded if f.group in real_packs()}.values()
    )
    if not fixtures:
        pytest.skip("no recorded listings here")
    chosen = [
        f
        for group in real_packs()
        for f in [f for f in fixtures if f.group == group and f.photos][:RECORDED_EACH]
    ]
    for f in chosen:
        day.market.listings[f.listing.listing_id] = f.listing
        folder = next(RECORDED.rglob(f"{f.fixture_id}.json")).parent
        for photo in f.photos:
            assert photo.file
            day.market.pictures[photo.url] = (folder / photo.file).read_bytes()
    for page in load_search_pages(RECORDED):
        if page.query.status is ListingStatus.SOLD:
            day.market.recorded_sold[page.query.keywords] = page.listings

    await day.start()
    for data in (await day.says("/list")).buttons.values():
        if data.startswith("w:v:"):
            for kind in ("", " junk"):
                await day.says(f"/max {data.split(':')[-1]} 9000000{kind}")
    await day.wait(hours=2)
    for f in chosen:
        x = f.listing
        found = {k: filter_listing(plain_target(p), x) for k, p in real_packs().items()}
        alerts = len(day.chat.alerts_for(x.listing_id))
        if not any(r.passed for r in found.values()):
            assert alerts == 0
        elif (
            found[f.group].passed
            and found[f.group].model_id
            and day.market.asked("item", x.listing_id)
        ):
            assert alerts == 1
        else:  # for another watch, or one whose words the search does not find
            assert alerts <= 1
    assert day.chat.alerts
