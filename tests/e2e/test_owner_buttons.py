"""The owner's other buttons, a start without Claude, and the limits of day and month."""

from datetime import timedelta

from tests.e2e.world import SP, Day


async def test_quiet_mute_undo_and_delete(day: Day) -> None:
    day.usual_prices()
    await day.start()  # 21:00 JST
    quiet = await day.says("/settings quiet 21-7")
    day.offer(f"{SP} 本体 赤", 5_000)
    await day.wait(minutes=10)
    assert [a.silent for a in day.chat.alerts] == [True]
    await day.press(quiet, "Undo")

    await day.press(day.chat.alerts[0], "Mute model")
    muted = day.chat.messages[-1]
    assert "Muted: Game Boy Advance SP." in muted.text
    watch_id = muted.buttons["Open watch"].split(":")[-1]
    second = day.offer(f"{SP} 本体 青", 5_000)
    await day.wait(minutes=20)
    assert day.market.asked("item", second) == 1
    assert len(day.chat.alerts) == 1

    await day.press(muted, "Undo")
    await day.wait(minutes=20)
    assert [a.silent for a in day.chat.alerts] == [True, False], "found again, with a sound"
    assert day.chat.alerts_for(second) == day.chat.alerts[-1:]

    question = await day.says(f"/delete {watch_id}")
    assert "Deleted." in (await day.press(question, "Delete")).text
    deleted_at = day.now
    third = day.offer(f"{SP} 本体 黒", 5_000)
    await day.wait(minutes=20)
    assert day.market.asked("search", SP, since=deleted_at) == 0
    await day.press(question, "Bring back")
    await day.press(question, "Confirm")
    await day.wait(minutes=20)
    assert len(day.chat.alerts_for(third)) == 1
    assert len(day.chat.alerts) == 3


async def test_start_without_a_claude_key(day: Day) -> None:
    await day.start(no_key="login")
    assert "aws login" in day.chat.saying("Claude is off")[0].text
    proposal = await day.says("WH-1000XM4 under 15000")
    assert "The AI cannot read this now" in proposal.text
    await day.press(proposal, "Confirm")
    first = day.offer("SONY WH-1000XM4", 14_000)
    await day.wait(minutes=20)
    alert = day.chat.alerts_for(first)[0]
    assert alert.marks == "<b>CHECK YOURSELF</b>"
    assert "Photos not checked" in alert.text
    assert alert.photo

    await day.stop()
    await day.start()
    second = day.offer("SONY WH-1000XM4 箱付き", 14_000)
    await day.wait(minutes=20)
    assert day.chat.alerts_for(second)[0].marks == "<b>GOOD</b>"
    assert len(day.chat.alerts) == 2


async def test_daily_request_cap(day: Day) -> None:
    day.usual_prices()
    day.clock.jump(timedelta(hours=2))
    await day.start()  # 23:00 JST
    await day.wait(minutes=10)
    day.ask_all_but(3)
    before = len(day.market.calls)
    deal = day.offer(f"{SP} 本体", 5_000)
    await day.wait(minutes=48)
    assert len(day.market.calls) == before + 3
    assert "7,000 of 7,000" in (await day.says("/status")).text
    assert len(day.chat.saying("the daily request cap is used up")) == 1

    await day.wait(minutes=20)  # past 00:00 JST
    assert len(day.chat.alerts_for(deal)) == 1
    assert len(day.chat.saying("Searches work again")) == 1


async def test_purge_after_30_days(day: Day) -> None:
    private = "山田様専用の受け渡しメモ"
    day.usual_prices()
    deal = day.offer(f"{SP} 本体 限定ブルー", 5_000, description=f"動作確認済み。{private}")
    dear = day.offer(f"{SP} 本体 限定レッド", 9_500, description=private)
    photo = day.market.listings[deal].photo_urls[0]
    await day.start()
    await day.wait(minutes=20)
    (alert,) = day.chat.alerts
    for text in (private, "限定ブルー", "限定レッド", photo):
        assert day.on_disk(text)

    day.clock.jump(timedelta(days=31))
    await day.wait(minutes=20)
    for text in (private, "限定ブルー", "限定レッド", photo):
        assert not day.on_disk(text)
    assert day.market.asked("item", deal) == day.market.asked("item", dear) == 1
    await day.press(alert, "Good")
    assert day.chat.toasts[-1] == "Marked as good."
    assert len(day.chat.alerts) == 1, "it is still on sale, and still known"
