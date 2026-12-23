"""What the owner sees when something goes wrong, and when prices or the Mac move."""

from datetime import timedelta

from contracts.errors import SourceBlocked
from contracts.models import ListingStatus
from tests.e2e.world import SP, Day

# --- 3. Restarts ------------------------------------------------------------------------------


async def test_killed_after_telegram_took_the_alert(day: Day) -> None:
    """Nobody can know whether it arrived. It is not sent again, and the owner can see it."""
    day.usual_prices()
    await day.start()
    deal = day.offer(f"{SP} 本体", 5_000)
    day.chat.loses_answer = True
    await day.wait(minutes=20)
    assert len(day.chat.alerts_for(deal)) == 1

    day.kill()
    await day.start()
    await day.wait(hours=1)
    assert len(day.chat.alerts_for(deal)) == 1
    status = await day.says("/status")
    assert "May not have arrived: 1" in status.text
    assert deal in status.text


async def test_killed_before_telegram_took_the_alert(day: Day) -> None:
    day.usual_prices()
    await day.start()
    await day.wait(minutes=5)
    day.chat.offline = True
    deal = day.offer(f"{SP} 本体", 5_000)
    await day.wait(minutes=20)
    assert day.claude.reads(deal) == 2, "decided, but not sent"

    day.kill()
    day.chat.offline = False
    await day.start()
    await day.wait(hours=1)
    assert len(day.chat.alerts_for(deal)) == 1
    assert day.claude.reads(deal) == 2, "not paid for again"


async def test_killed_while_claude_reads(day: Day) -> None:
    day.usual_prices()
    await day.start()
    deal = day.offer(f"{SP} 本体", 5_000)
    day.claude.hangs = True
    await day.wait(minutes=20)
    assert day.claude.reads(deal) == 1

    day.kill()
    day.claude.hangs = False
    await day.start()
    await day.wait(hours=1)
    await day.stop()
    await day.start()
    await day.wait(hours=1)
    assert len(day.chat.alerts_for(deal)) == 1


async def test_claude_and_telegram_busy_for_a_moment(day: Day) -> None:
    day.usual_prices()
    await day.start()
    await day.wait(minutes=4)
    deal = day.offer(f"{SP} 本体", 5_000)
    day.claude.overloaded = day.chat.flood = 1
    await day.wait(minutes=20)
    assert day.claude.overloaded == day.chat.flood == 0
    assert day.chat.alerts_for(deal)[0].text.startswith("<b>GOOD</b>")
    assert len(day.chat.alerts) == 1


# --- 4. Mercari blocks ------------------------------------------------------------------------


async def test_block_stops_everything_until_the_owner_clears_it(day: Day) -> None:
    day.usual_prices()
    await day.start()
    await day.wait(minutes=20)
    day.market.trouble = SourceBlocked("HTTP 403")
    await day.wait(minutes=20)
    requests = len(day.market.calls)
    assert len(day.chat.saying("Mercari blocked the app: HTTP 403")) == 1

    day.market.trouble = None
    deal = day.offer(f"{SP} 本体", 5_000)
    await day.wait(hours=1, minutes=30)
    await day.stop()
    await day.start()
    await day.wait(hours=1, minutes=30)
    assert "BLOCKED" in (await day.says("/status")).text
    assert len(day.market.calls) == requests, "not one more request, also not after a restart"
    assert len(day.chat.saying("Mercari blocked the app: HTTP 403")) == 1

    assert "Block cleared" in (await day.says("/pause off")).text
    await day.wait(minutes=30)
    assert len(day.chat.alerts_for(deal)) == 1


# --- 5. The AI money is used up ---------------------------------------------------------------


async def test_ai_cap_leaves_text_filters_until_the_next_day(day: Day) -> None:
    day.usual_prices()
    day.clock.jump(timedelta(hours=1, minutes=50))
    await day.start()  # 22:50 JST
    await day.wait(minutes=20)
    day.spend_all_but(1_000)
    capped = [day.offer(f"{SP} 本体 {colour}", 5_000) for colour in ("シルバー", "オニキス")]
    await day.wait(minutes=40)
    for listing_id in capped:
        (alert,) = day.chat.alerts_for(listing_id)
        assert alert.text.startswith("<b>CHECK YOURSELF</b>")
        assert "Photos not checked: text filters only" in alert.text
        assert day.claude.reads(listing_id) == 0
    assert "off, text filters only" in (await day.says("/status")).text

    await day.wait(minutes=20)  # past 00:00 JST
    tomorrow = day.offer(f"{SP} 本体 パールブルー", 5_000)
    await day.wait(minutes=40)
    assert day.chat.alerts_for(tomorrow)[0].text.startswith("<b>GOOD</b>")
    assert len(day.chat.saying("The daily AI cap is reached")) == 1


# --- 6. Cheaper than before -------------------------------------------------------------------


async def test_price_drop_and_relist(day: Day) -> None:
    day.usual_prices()
    await day.start()
    title = f"{SP} 本体 シルバー"
    listing = day.offer(title, 9_500, seller="patient")
    await day.wait(minutes=30)
    assert day.market.asked("item", listing) == 1
    assert not day.chat.alerts

    day.change(listing, price_jpy=6_000)
    await day.wait(hours=6)  # it is read again every 6 h
    (alert,) = day.chat.alerts
    assert "The price was lowered" in alert.text

    day.change(listing, status=ListingStatus.SOLD)
    little = day.offer(title, 5_500, seller="patient")
    await day.wait(hours=1)
    assert day.market.asked("item", little) == 1
    assert len(day.chat.alerts) == 1, "8% less is not news"
    enough = day.offer(title, 5_400, seller="patient")
    await day.wait(hours=1)
    assert "Listed again, cheaper than before" in day.chat.alerts_for(enough)[0].text
    assert len(day.chat.alerts) == 2


# --- 7. The Mac sleeps ------------------------------------------------------------------------


async def test_mac_sleep(day: Day) -> None:
    day.usual_prices()
    await day.start()
    await day.wait(minutes=20)
    asleep_from = day.now
    day.clock.jump(timedelta(hours=6))
    # Page 5 ends with the 150th. Boxes are dropped free of charge and only fill the pages.
    too_far = day.offer(f"{SP} 本体 青", 5_000, ago=timedelta(hours=5, minutes=30))
    old = day.offer(f"{SP} 本体 赤", 5_000, ago=timedelta(hours=5))
    for i in range(155):
        day.offer(f"{SP} 箱のみ {i}", 500, ago=timedelta(hours=5, minutes=10 if i < 20 else -i))
    fresh = day.offer(f"{SP} 本体 黒", 5_000)
    woke = day.now
    await day.wait(minutes=20)

    assert len(day.chat.saying("The Mac slept from 21:2")) == 1
    assert not [c for c in day.market.calls if asleep_from < c.at < woke]
    assert day.market.asked("search", SP, since=woke) == 5
    assert day.chat.alerts_for(old)[0].text.startswith("<b>GOOD | LATE</b>\nLate: 5 h old")
    assert day.chat.alerts_for(fresh)[0].text.startswith("<b>GOOD</b>")
    assert day.market.asked("item", too_far) == 0

    caught_up = day.now
    await day.wait(minutes=31)  # the night pace
    assert day.market.asked("search", SP, since=caught_up) == 1
