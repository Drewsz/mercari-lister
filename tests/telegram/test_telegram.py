import asyncio
import io
import json
import logging
import traceback
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from pydantic import SecretStr

from contracts.errors import DeliveryUnknown, NotDelivered, NotifyError
from contracts.models import (
    Alert,
    AlertDraft,
    AlertTrigger,
    Classification,
    DayReport,
    DealDecision,
    DealReason,
    FilterResult,
    ItemCondition,
    NearMiss,
    Notice,
    NoticeKind,
    Outcome,
    Photo,
    PriceKind,
    RunState,
    Shipping,
    Stop,
    UsualPrice,
    WatchDay,
    WatchSpec,
    WatchState,
    Works,
)
from contracts.rules import JST
from contracts.watches import spec_from_words
from dealfinder.telegram.bot import Bot
from dealfinder.telegram.dialog import GO_ON, Dialog, Reply
from dealfinder.telegram.text import CAPTION_LIMIT, alert_text, length, status_text
from dealfinder.telegram.transport import Api, RefusedHost
from fakes import make_world
from fakes.ai import FakeWatchParser
from fakes.data import invented_fixtures
from fakes.world import World

TOKEN = "12345:invented-Token_value"
OWNER = 1001  # fake_config's
Handler = Callable[[httpx.Request], httpx.Response]
PHOTO = Photo(url="https://example.invalid/1.jpg", media_type="image/jpeg", content=b"jpeg")


def ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


def make_bot(w: World, handler: Handler) -> Bot:
    api = Api(SecretStr(TOKEN), httpx.MockTransport(handler))
    return bot_with(w, api)


def bot_with(w: World, api: Api) -> Bot:
    return Bot(
        api,
        w.config.telegram,
        w.store,
        w.targets,
        w.watch_parser,
        w.config.pace,
        w.config.deal,
        w.clock,
    )


def make_alert(w: World, title: str = "WH-1000XM4", risks: tuple[str, ...] = ()) -> Alert:
    now = w.clock.now()
    watch_id = w.watch_ids["headphones"]
    fixture = invented_fixtures()["good-headphones"]
    detail = fixture.listing
    w.store.save_listing(detail, FilterResult(watch_id=watch_id), None, 4500)
    usual = UsualPrice(
        model_id="wh-1000xm4",
        kind=PriceKind.JUNK,
        median_jpy=9000,
        sample_count=14,
        computed_at=now,
    )
    unit = Classification(rejected=False, junk=True, mods=("battery",), unclear=True, bundle=True)
    decision = DealDecision(
        outcome=Outcome.ALERT,
        classification=unit,
        total_jpy=4500,
        usual=usual,
        owner_max_jpy=None,
        reasons=(DealReason.BELOW_USUAL,),
        percent_below=50,
        risks=risks,
    )
    draft = AlertDraft(
        listing_id=detail.listing_id,
        watch_id=watch_id,
        watch_name=w.store.watches()[-2].spec.name,
        trigger=AlertTrigger.NEW_LISTING,
        title=title,
        url="https://example.invalid/item/m1",
        photo_url=None,
        model_id="wh-1000xm4",
        model_name="Test headphones",
        decision=decision,
        price_jpy=3500,
        shipping=Shipping.BUYER_PAYS,
        judged=True,
        event_at=now - timedelta(hours=3),
        created_at=now,
    )
    return w.store.create_alert(draft).model_copy(update={"late": True})


async def run_updates(
    w: World, updates: list[dict[str, object]]
) -> list[tuple[str, dict[str, object]]]:
    """Runs the bot over one batch of updates; returns every other call it made."""
    calls: list[tuple[str, dict[str, object]]] = []
    done = asyncio.Event()
    polls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        method = request.url.path.rsplit("/", 1)[1]
        body = json.loads(request.content)
        if method != "getUpdates":
            calls.append((method, body))
            return ok({"message_id": 1})
        polls += 1
        if polls == 1:
            return ok(updates)
        assert body["offset"] == updates[-1]["update_id"] + 1  # type: ignore[operator]
        done.set()
        await asyncio.Event().wait()
        raise AssertionError

    api = Api(SecretStr(TOKEN), httpx.MockTransport(handler))
    bot = bot_with(w, api)
    task = asyncio.create_task(bot.run(w.pipeline))
    waiter = asyncio.create_task(done.wait())
    await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=5)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    assert done.is_set()
    return calls


def message(w: World, number: int, text: str, user: int, chat: int) -> dict[str, object]:
    date = int(w.clock.now().timestamp())
    return {
        "update_id": number,
        "message": {
            "message_id": number,
            "chat": {"id": chat},
            "from": {"id": user},
            "date": date,
            "text": text,
        },
    }


def press(number: int, data: str, user: int, chat: int, date: int = 0) -> dict[str, object]:
    return {
        "update_id": number,
        "callback_query": {
            "id": str(number),
            "from": {"id": user},
            "message": {"message_id": 7, "chat": {"id": chat}, "date": date},
            "data": data,
        },
    }


# --- host -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/sendMessage",
        "https://api.telegram.org.example.com/x",
        "https://api.telegram.org@example.com/x",
        "http://api.telegram.org/x",
        "https://api.telegram.org:8443/x",
    ],
)
async def test_only_telegram_can_be_reached(url: str) -> None:
    reached: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reached.append(request.url.host)
        return httpx.Response(307, headers={"location": url})

    api = Api(SecretStr(TOKEN), httpx.MockTransport(handler))
    with pytest.raises(RefusedHost):
        await api._client.post(url)
    assert reached == []

    with pytest.raises(DeliveryUnknown):  # a redirect is not followed
        await api.call("sendMessage", {})
    with pytest.raises(RefusedHost):  # and if it were, it would be refused
        await api._client.post("https://api.telegram.org/sendMessage", follow_redirects=True)
    assert reached == ["api.telegram.org"] * 2


# --- other people -----------------------------------------------------------------------------


async def test_others_are_ignored_in_silence_and_the_owner_is_served(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    alert = make_alert(w)
    data = f"v1:m:{alert.alert_id}"
    others = [(2002, 2002), (2002, OWNER), (OWNER, -3003)]
    updates = [message(w, i, "/pause", u, c) for i, (u, c) in enumerate(others)]
    updates += [press(10 + i, data, u, c) for i, (u, c) in enumerate(others)]
    updates += [press(20 + i, f"w:p:{alert.watch_id}", u, c) for i, (u, c) in enumerate(others)]
    updates += [message(w, 30 + i, "cameras", u, c) for i, (u, c) in enumerate(others)]
    assert await run_updates(w, updates) == []
    assert not w.store.global_settings().paused
    assert w.targets.is_active(alert.watch_id)
    assert not w.targets[alert.watch_id].rules.muted_models
    assert w.watch_parser.texts == []  # a paid call

    calls = await run_updates(
        w, [message(w, 40, "/pause", OWNER, OWNER), press(41, data, OWNER, OWNER)]
    )
    assert [method for method, _ in calls] == ["sendMessage", "answerCallbackQuery", "sendMessage"]
    assert calls[0][1]["chat_id"] == OWNER
    assert w.store.global_settings().paused
    assert w.targets[alert.watch_id].rules.muted_models == ("wh-1000xm4",)


async def test_an_old_resume_or_button_does_not_clear_a_block(tmp_path: Path) -> None:
    w = make_world(tmp_path)

    def block() -> None:
        settings = w.store.global_settings()
        w.store.save_global_settings(settings.model_copy(update={"blocked_reason": "CAPTCHA"}))

    def blocked() -> bool:
        return w.store.global_settings().blocked_reason is not None

    def now() -> int:
        return int(w.clock.now().timestamp())

    def telegram(request: httpx.Request) -> httpx.Response:
        return ok({"message_id": 7, "date": now()})

    old_words = [message(w, i, t, OWNER, OWNER) for i, t in enumerate(("/pause off", "/resume"))]
    before = now()
    w.clock.jump(timedelta(hours=8))
    block()
    await run_updates(w, [*old_words, press(3, GO_ON, OWNER, OWNER, now())])  # not told of it yet
    assert blocked()
    await make_bot(w, telegram).send_notice(Notice(kind=NoticeKind.BLOCKED, text="Blocked"))
    told = now()
    await run_updates(w, [press(4, GO_ON, OWNER, OWNER, before), press(5, GO_ON, OWNER, OWNER)])
    assert blocked()
    w.clock.jump(timedelta(hours=8))
    await run_updates(w, [press(6, GO_ON, OWNER, OWNER, told)])
    assert not blocked()

    block()  # the next block: the button of the last one is worth nothing
    await run_updates(w, [press(7, GO_ON, OWNER, OWNER, told)])
    assert blocked()
    for words in ("/resume", "/pause off"):
        block()
        await run_updates(w, [message(w, 8, words, OWNER, OWNER)])
        assert not blocked()


async def test_only_urgent_notices_make_a_sound_and_none_offers_pause(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok({"message_id": 1})

    bot = make_bot(w, handler)
    text = "PSP: https://jp.mercari.com/item/m1 @someone https://evil.example /pause off, /resume"
    hour = w.clock.now().astimezone(JST).hour
    for quiet in (None, hour):
        settings = w.store.global_settings().model_copy(
            update={"quiet_start_hour_jst": quiet, "quiet_end_hour_jst": (hour + 1) % 24}
        )
        w.store.save_global_settings(settings)
        for kind in NoticeKind:
            await bot.send_notice(Notice(kind=kind, text=text))
    loud = [
        k for k, body in zip(NoticeKind, sent, strict=False) if not body["disable_notification"]
    ]
    act = {NoticeKind.BLOCKED, NoticeKind.NO_POLL, NoticeKind.ERROR, NoticeKind.FOLLOW_UP}
    assert set(loud) == act
    assert all(body["disable_notification"] for body in sent[len(NoticeKind) :])
    shown = str(sent[0]["text"])
    assert "https://jp.mercari.com/item/m1 " in shown
    assert shown.endswith(" /resume")
    for bad in ("@someone", "evil.example", "/pause"):
        assert bad not in shown


# --- watches ----------------------------------------------------------------------------------


def make_dialog(w: World) -> Dialog:
    return Dialog(w.store, w.targets, w.watch_parser, w.config.pace, w.config.deal, w.clock)


def button(reply: Reply, label: str) -> str:
    return next(data for row in reply.rows for name, data in row if name.startswith(label))


async def test_nothing_is_saved_before_confirm_and_too_many_searches_are_refused(
    tmp_path: Path,
) -> None:
    w = make_world(tmp_path, watches=False)
    dialog = make_dialog(w)

    async def add(name: str) -> Reply:
        [reply] = dialog.on_text(name, w.clock.now(), [], w.pipeline)
        assert reply.reading is not None
        answer = await dialog.read(reply.reading)
        dialog.reading_over()
        return answer

    first = await add("first camera")
    assert w.store.watches() == []
    after_restart = make_dialog(w).on_press(button(first, "Confirm"), w.pipeline)
    assert "expired" in after_restart[0].text
    assert w.store.watches() == []
    for _ in range(2):  # a double tap makes one watch
        dialog.on_press(button(first, "Confirm"), w.pipeline)
    assert len(w.store.watches()) == 1

    waiting = await add("one more")
    for i in range(1, w.config.pace.max_active_searches):
        w.store.add_watch(spec_from_words(f"thing {i}"))
    [refused] = dialog.on_press(button(waiting, "Confirm"), w.pipeline)
    assert "No room" in refused.text
    assert len(w.targets.active()) == w.config.pace.max_active_searches


async def test_a_sentence_about_a_watch_he_has_offers_to_change_that_first(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    watch = w.store.watches()[0]
    w.watch_parser.answers += [watch.spec, watch.spec.model_copy(update={"price_max_jpy": 7000})]
    dialog = make_dialog(w)

    async def read(reply: Reply) -> Reply:
        assert reply.reading is not None
        answer = await dialog.read(reply.reading)
        dialog.reading_over()
        return answer

    [reply] = dialog.on_text("that thing under 7000", w.clock.now(), [], w.pipeline)
    twin = await read(reply)
    label, data = twin.rows[0][0]
    assert label.startswith("Change ")
    assert button(twin, "Add a new watch")
    [reply] = dialog.on_press(data, w.pipeline)
    change = await read(reply)
    dialog.on_press(button(change, "Confirm"), w.pipeline)
    assert [x.watch_id for x in w.store.watches()] == list(w.watch_ids.values())
    assert w.store.watches()[0].spec.price_max_jpy == 7000


async def test_pause_works_while_a_sentence_is_being_read(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    ended: list[str] = []

    class Hangs:
        async def propose(self, text: str, current: WatchSpec | None) -> WatchSpec:
            try:
                await asyncio.Event().wait()
            finally:
                ended.append(text)
            raise AssertionError

    w.watch_parser = cast(FakeWatchParser, Hangs())
    updates = [
        message(w, 1, "a camera", OWNER, OWNER),
        message(w, 2, "/pause", OWNER, OWNER),
        message(w, 3, "a lens", OWNER, OWNER),
    ]
    calls = await run_updates(w, updates)  # ends by cancelling the bot, as a shutdown does
    texts = [str(body["text"]) for _, body in calls]
    assert w.store.global_settings().paused
    assert any("paused" in t for t in texts)
    assert any("still reading" in t for t in texts)
    assert ended == ["a camera"]


async def test_confirm_shows_a_change_at_the_end_of_a_long_list(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    long = tuple(f"{i} {'x' * 70}" for i in range(15))
    old = w.store.watches()[-1].spec.model_copy(update={"exclude": long})
    watch = w.store.add_watch(old)
    w.watch_parser.answers.append(old.model_copy(update={"exclude": (*long[1:], "本体")}))
    dialog = make_dialog(w)
    [reply] = dialog.on_text(f"{watch.watch_id} change it", w.clock.now(), [], w.pipeline)
    assert reply.reading is not None
    text = (await dialog.read(reply.reading)).text
    assert "Not in title: added <b>本体</b>" in text
    assert "Not in title: removed <b>0 xxx" in text


async def test_forwarded_messages_are_not_obeyed(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    updates = [message(w, i, text, OWNER, OWNER) for i, text in enumerate(("/pause", "a camera"))]
    for update in updates:
        cast(dict[str, object], update["message"])["forward_origin"] = {"type": "hidden_user"}
    calls = await run_updates(w, updates)
    assert all("ignore forwarded" in str(body["text"]) for _, body in calls)
    assert not w.store.global_settings().paused
    assert w.watch_parser.texts == []


async def test_mute_after_delete_does_not_bring_the_watch_back(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    alert = make_alert(w)
    w.store.set_watch_state(alert.watch_id, WatchState.DELETED)
    make_dialog(w).muted(alert.alert_id)
    assert not w.targets.is_active(alert.watch_id)
    watch = w.targets.watch(alert.watch_id)
    assert watch is not None
    assert watch.state is WatchState.DELETED


# --- token ------------------------------------------------------------------------------------


def _raise(error: Exception) -> httpx.Response:
    raise error


@pytest.mark.parametrize(
    ("handler", "error"),
    [
        (lambda r: _raise(httpx.ConnectError(str(r.url), request=r)), NotDelivered),
        (lambda r: httpx.Response(401, json={"ok": False, "description": "no"}), NotDelivered),
        (
            lambda r: httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 30}}),
            NotDelivered,
        ),
        (lambda r: _raise(httpx.ReadTimeout(str(r.url), request=r)), DeliveryUnknown),
        (lambda r: _raise(httpx.WriteError(str(r.url), request=r)), DeliveryUnknown),
        (lambda r: httpx.Response(502, text="bad gateway"), DeliveryUnknown),
        (lambda r: httpx.Response(200, text="cut off"), DeliveryUnknown),
        (lambda r: ok({"message_id": 7}), None),
    ],
)
async def test_errors_are_told_apart_and_the_token_never_leaks(
    tmp_path: Path, handler: Handler, error: type[NotifyError] | None
) -> None:
    w = make_world(tmp_path)
    seen: list[str] = []

    def spy(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return handler(request)

    stream = io.StringIO()
    log_handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    level = root.level
    root.addHandler(log_handler)
    root.setLevel(logging.DEBUG)
    try:
        bot = make_bot(w, spy)
        if error is None:
            assert await bot.send_alert(make_alert(w), PHOTO) == 7
        else:
            with pytest.raises(error) as caught:
                await bot.send_alert(make_alert(w), PHOTO)
            stream.write("".join(traceback.format_exception(caught.value)))
            context = caught.value.__context__
            if isinstance(context, httpx.RequestError):
                stream.write(str(context.request.url))
    finally:
        root.removeHandler(log_handler)
        root.setLevel(level)
    assert seen == [f"/bot{TOKEN}/sendPhoto"]
    output = stream.getvalue()
    assert "sendPhoto" in output
    assert "invented" not in output


# --- alert ------------------------------------------------------------------------------------


async def test_alert_text(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok({"message_id": 1})

    hostile = "<b>GOOD</b>\n@someone https://evil.example /pause\u202e"
    alert = make_alert(w, title=hostile * 5, risks=(hostile, *["x" * 200] * 30))
    await make_bot(w, handler).send_alert(alert, None)
    text = sent[0]["text"]
    assert text.splitlines()[:3] == [  # stored before works, condition and listed_at were kept
        "<b>Test headphones ¥4,500 · 50% under usual</b>",
        "at least 3 h old",
        "<b>JUNK | MODDED | CHECK YOURSELF | BUNDLE | LATE, may be gone</b>",
    ]
    assert "+28 more" in text
    assert "Usual junk price, product only: ¥9,000, from 14 sales" in text
    first = sent[0]["reply_markup"]["inline_keyboard"][0]
    assert first == [{"text": "Open listing", "url": "https://example.invalid/item/m1"}]
    assert length(text) <= CAPTION_LIMIT
    for bad in ("<b>GOOD", "@someone", "evil.example", "/pause", "\u202e"):
        assert bad not in text


async def test_alert_tells_what_decides_and_says_when_the_worth_is_an_estimate(
    tmp_path: Path,
) -> None:
    w = make_world(tmp_path)
    risks = ("text mentions: shell", "scratch", "dent", "possibly fake", "untested")
    old = make_alert(w, risks=risks)
    assert old.decision.usual is not None
    usual = old.decision.usual.model_copy(update={"kind": PriceKind.NORMAL, "median_jpy": 18000})
    decision = old.decision.model_copy(update={"usual": usual, "worth_jpy": 9000})
    alert = old.model_copy(
        update={
            "decision": decision,
            "works": Works.UNTESTED,
            "condition": ItemCondition.POOR,
            "listed_at": w.clock.now() - timedelta(minutes=12),
        }
    )
    lines = alert_text(alert, w.clock.now()).splitlines()
    assert lines[0] == "<b>Test headphones ¥4,500 · 50% under estimate</b>"
    assert lines[1] == "Untested · Mercari grade: poor · listed 12 min ago"
    assert lines[3:7] == ["- possibly fake", "- scratch", "- dent", "+1 more"]
    assert lines[7] == "Worth as junk: about ¥9,000, an estimate from working units"
    assert "¥18,000, from 14 sales" in lines[8]


async def test_alert_for_a_lot_gives_the_price_of_one_unit(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    old = make_alert(w, risks=("lot of 3: ¥1,500 each, compared as junk units", "scratch"))
    decision = old.decision.model_copy(
        update={"units": 3, "unit_worth_jpy": 9000, "worth_jpy": 29000, "extras_jpy": 2000}
    )
    lines = alert_text(old.model_copy(update={"decision": decision}), w.clock.now()).splitlines()
    assert lines[0] == "<b>Test headphones ¥4,500 · lot of 3, ¥1,500 each · 50% under usual</b>"
    assert lines[2] == "<b>JUNK | MODDED | CHECK YOURSELF | LOT OF 3 | LATE, may be gone</b>"
    assert lines[3].startswith("- lot of 3")  # first of the risks
    assert "Usual junk price, one unit: ¥9,000, from 14 sales" in lines
    assert "Extras add ¥2,000: worth ¥29,000 in all" in lines


# --- status -----------------------------------------------------------------------------------


async def test_status_says_first_whether_it_works_and_then_what_came_of_the_day(
    tmp_path: Path,
) -> None:
    w = make_world(tmp_path)
    now = w.clock.now()
    miss = NearMiss(
        watch_id="w1",
        model_name="Thing",
        total_jpy=4444,
        alert_at_jpy=4396,
        url="https://x.invalid/1",
    )
    busy = WatchDay(watch_id="w1", name="@Things", opened=9, not_wanted=5, too_dear=3, alerts=1)
    idle = WatchDay(watch_id="w2", name="Quiet one")
    stop = Stop(start=now - timedelta(hours=2), end=now - timedelta(hours=1), reason="HTTP 403")
    day = DayReport(day=now.date(), watches=(idle, busy), nearest=(miss,), stops=(stop,))
    health = w.pipeline.status().model_copy(
        update={
            "state": RunState.RUNNING,
            "last_successful_poll_at": now - timedelta(minutes=3),
            "active_watches": 2,
            "today": day,
        }
    )
    settings = w.store.global_settings()
    text = status_text(health, settings, [], w.targets)
    assert text.startswith("<b>Working.</b> Last check 3 min ago, 2 active watches.\n")
    assert "9 opened, 5 not the product, 3 too dear, 1 alert\n" in text
    assert "Quiet one" not in text
    assert "@Things" not in text
    assert '<a href="https://x.invalid/1">Thing ¥4,444</a>, alerts at ¥4,396' in text
    assert "(1 h): HTTP" in text

    dead = health.model_copy(update={"last_successful_poll_at": now - timedelta(hours=5)})
    assert status_text(dead, settings, [], w.targets).startswith("<b>Not working now.</b>")
    for state in (RunState.BLOCKED, RunState.PAUSED):
        text = status_text(health.model_copy(update={"state": state}), settings, [], w.targets)
        assert not text.startswith("<b>Working")
        assert "/resume" in text
        assert "/pause" not in text
