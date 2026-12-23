import asyncio
import io
import json
import logging
import traceback
from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from contracts.errors import DeliveryUnknown, NotDelivered, NotifyError
from contracts.models import (
    Alert,
    AlertDraft,
    AlertTrigger,
    Classification,
    DealDecision,
    DealReason,
    FilterResult,
    ModKind,
    Outcome,
    Photo,
    PriceKind,
    Shipping,
    UsualPrice,
)
from dealfinder.telegram.bot import Bot
from dealfinder.telegram.text import CAPTION_LIMIT, length
from dealfinder.telegram.transport import Api, RefusedHost
from fakes import make_world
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
    return Bot(api, w.config.telegram, w.store, w.packs, w.config.pace, w.clock)


def make_alert(w: World, title: str = "GBA SP", risks: tuple[str, ...] = ()) -> Alert:
    now = w.clock.now()
    fixture = invented_fixtures()["good-gba-sp"]
    detail = fixture.listing
    w.store.save_listing(detail, FilterResult(pack_id="gba-sp"), None, 4500)
    usual = UsualPrice(
        model_id="ags-001", kind=PriceKind.JUNK, median_jpy=9000, sample_count=14, computed_at=now
    )
    unit = Classification(
        rejected=False, junk=True, mod_kinds=(ModKind.FIRMWARE,), unclear=True, bundle=True
    )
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
        trigger=AlertTrigger.NEW_LISTING,
        title=title,
        url="https://example.invalid/item/m1",
        photo_url=None,
        model_id="ags-001",
        model_name="Game Boy Advance SP",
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
    bot = Bot(api, w.config.telegram, w.store, w.packs, w.config.pace, w.clock)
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
        "message": {"chat": {"id": chat}, "from": {"id": user}, "date": date, "text": text},
    }


def press(number: int, data: str, user: int, chat: int) -> dict[str, object]:
    return {
        "update_id": number,
        "callback_query": {
            "id": str(number),
            "from": {"id": user},
            "message": {"chat": {"id": chat}, "date": 0},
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
    assert await run_updates(w, updates) == []
    assert not w.store.global_settings().paused
    assert not w.store.model_settings("ags-001").muted

    calls = await run_updates(
        w, [message(w, 20, "/pause", OWNER, OWNER), press(21, data, OWNER, OWNER)]
    )
    assert [method for method, _ in calls] == ["sendMessage", "answerCallbackQuery"]
    assert calls[0][1]["chat_id"] == OWNER
    assert w.store.global_settings().paused
    assert w.store.model_settings("ags-001").muted


async def test_an_old_pause_off_does_not_clear_a_block(tmp_path: Path) -> None:
    w = make_world(tmp_path)
    settings = w.store.global_settings()
    w.store.save_global_settings(settings.model_copy(update={"blocked_reason": "CAPTCHA"}))
    old = message(w, 1, "/pause off", OWNER, OWNER)
    w.clock.jump(timedelta(hours=8))
    await run_updates(w, [old])
    assert w.store.global_settings().blocked_reason == "CAPTCHA"
    await run_updates(w, [message(w, 2, "/pause off", OWNER, OWNER)])
    assert w.store.global_settings().blocked_reason is None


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
    sent: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok({"message_id": 1})

    hostile = "<b>GOOD</b>\n@someone https://evil.example /pause\u202e"
    alert = make_alert(w, title=hostile * 5, risks=(hostile, *["x" * 200] * 30))
    await make_bot(w, handler).send_alert(alert, None)
    text = sent[0]["text"]
    assert text.splitlines()[0] == (
        "<b>JUNK | MODDED (firmware) | CHECK YOURSELF | BUNDLE | LATE</b>"
    )
    assert "Usual junk price, console only: ¥9,000, from 14 sales" in text
    assert text.endswith('<a href="https://example.invalid/item/m1">Open listing</a>')
    assert length(text) <= CAPTION_LIMIT
    for bad in ("<b>GOOD", "@someone", "evil.example", "/pause", "\u202e"):
        assert bad not in text
