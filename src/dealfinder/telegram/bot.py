"""Sends to the owner's chat, and long-polls for the owner's buttons and commands."""

import asyncio
import logging
import re
from datetime import UTC, datetime

from pydantic import BaseModel, Field, ValidationError

from contracts.config import PaceConfig, TelegramConfig
from contracts.errors import DeliveryUnknown, NotDelivered, NotFound, NotifyError
from contracts.interfaces import Clock, StatusProvider, Store
from contracts.models import Alert, FeedbackKind, Notice, Photo
from contracts.rules import is_late
from contracts.wiring import Packs
from dealfinder.telegram.commands import Commands
from dealfinder.telegram.text import MESSAGE_LIMIT, alert_text, clip, duration, esc
from dealfinder.telegram.transport import Api, Rejected

log = logging.getLogger(__name__)

# Limits from https://core.telegram.org/bots/api and /bots/faq, read 2026-12-23.
SECONDS_BETWEEN_MESSAGES = 1.0  # "avoid sending more than one message per second" in a chat
MAX_PHOTO_BYTES = 10_000_000
POLL_SECONDS = 25  # short, because after a sleep the dead connection must time out first
MAX_BACKOFF_SECONDS = 60.0

BUTTONS = {"g": FeedbackKind.GOOD, "b": FeedbackKind.BAD, "m": FeedbackKind.MUTE}
_BUTTON_DATA = re.compile(r"v1:([gbm]):([0-9]{1,18})")


class _Id(BaseModel):
    id: int


class _Message(BaseModel):
    chat: _Id
    sender: _Id | None = Field(default=None, alias="from")
    date: int  # 0 for a message that is no longer accessible
    text: str | None = None


class _Press(BaseModel):
    id: str
    sender: _Id = Field(alias="from")
    message: _Message | None = None
    data: str | None = None


class _Update(BaseModel):
    message: _Message | None = None
    callback_query: _Press | None = None


class Bot:
    def __init__(
        self,
        api: Api,
        telegram: TelegramConfig,
        store: Store,
        packs: Packs,
        pace: PaceConfig,
        clock: Clock,
    ) -> None:
        self._api = api
        self._owner = telegram.owner_chat_id
        self._store = store
        self._packs = packs
        self._pace = pace
        self._clock = clock
        self._commands = Commands(store, packs, clock)
        self._one_at_a_time = asyncio.Lock()
        self._next_send = 0.0  # monotonic
        self._flood_until = 0.0  # monotonic; Telegram told us to wait until then

    # --- Notifier -----------------------------------------------------------------------------

    async def send_alert(self, alert: Alert, photo: Photo | None) -> int:
        text = alert_text(alert, self._packs, self._clock.now())
        names = {"g": "Good", "b": "Bad", "m": "Mute model"}
        row = [
            {"text": name, "callback_data": f"v1:{key}:{alert.alert_id}"}
            for key, name in names.items()
        ]
        markup: dict[str, object] = {"reply_markup": {"inline_keyboard": [row]}}
        if photo is not None and len(photo.content) <= MAX_PHOTO_BYTES:
            try:
                return await self._send(
                    "sendPhoto",
                    {"caption": text, "parse_mode": "HTML", **markup},
                    photo=(photo.content, photo.media_type),
                )
            except Rejected as e:
                if e.status not in (400, 413):
                    raise
                log.warning("photo refused, sending the alert without it: %s", e)
        return await self._send_text(text, **markup)

    async def send_notice(self, notice: Notice) -> None:
        await self._send_text(esc(clip(notice.text, MESSAGE_LIMIT // 2)))

    async def _send_text(self, text: str, **more: object) -> int:
        # No preview: Telegram would fetch the listing page from Mercari to make one.
        no_preview = {"is_disabled": True}
        return await self._send(
            "sendMessage",
            {"text": text, "parse_mode": "HTML", "link_preview_options": no_preview, **more},
        )

    async def _send(
        self, method: str, params: dict[str, object], photo: tuple[bytes, str] | None = None
    ) -> int:
        async with self._one_at_a_time:
            now = self._clock.monotonic()
            if now < self._flood_until:
                raise NotDelivered(f"{method}: Telegram asked to wait")
            if now < self._next_send:
                await self._clock.sleep(self._next_send - now)
            try:
                result = await self._api.call(
                    method, {"chat_id": self._owner, **params}, photo=photo
                )
            except Rejected as e:
                self._flood_until = self._clock.monotonic() + e.retry_after
                raise
            finally:
                self._next_send = self._clock.monotonic() + SECONDS_BETWEEN_MESSAGES
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int):
            raise DeliveryUnknown(f"{method}: accepted, but the answer has no message id")
        return message_id

    # --- Buttons and commands -----------------------------------------------------------------

    async def run(self, status: StatusProvider) -> None:
        """Updates that came in while the Mac slept (Telegram keeps them 24 h) are handled in
        order."""
        offset: int | None = None
        failures = 0
        while True:
            params: dict[str, object] = {
                "timeout": POLL_SECONDS,
                "allowed_updates": ["message", "callback_query"],
            }
            if offset is not None:
                params["offset"] = offset
            try:
                updates = await self._api.call(
                    "getUpdates", params, read_timeout=POLL_SECONDS + 10.0
                )
                if not isinstance(updates, list):
                    raise DeliveryUnknown("getUpdates: the result is not a list")
            except NotifyError as e:
                if failures == 0:
                    log.warning("no updates from Telegram, trying again: %s", e)
                wait = min(2.0**failures, MAX_BACKOFF_SECONDS)
                failures = min(failures + 1, 10)
                await self._clock.sleep(max(wait, e.retry_after if isinstance(e, Rejected) else 0))
                continue
            if failures:
                log.info("updates from Telegram work again")
            failures = 0
            # This call confirmed all before `offset`. Do not keep it: after a quiet week
            # Telegram starts again from a random id, which may be lower.
            offset = None
            for update in updates:
                try:
                    await self._handle(update, status)
                except Exception:
                    # One bad update must not stop the bot, nor come back for ever.
                    log.exception("could not handle an update")
                    await self._reply("That failed. The log has the details.")
                offset = int(update["update_id"]) + 1

    async def _handle(self, raw: object, status: StatusProvider) -> None:
        try:
            update = _Update.model_validate(raw)
        except ValidationError:
            log.warning("skipped an update of unknown form")
            return
        if (press := update.callback_query) is not None:
            chat = press.message.chat.id if press.message else None
            if press.sender.id == self._owner and chat == self._owner:
                await self._on_press(press)
        elif (message := update.message) is not None:
            sender = message.sender.id if message.sender else None
            if sender == self._owner and message.chat.id == self._owner and message.text:
                await self._on_text(message.text, message.date, status)

    async def _on_text(self, text: str, date: int, status: StatusProvider) -> None:
        sent_at = datetime.fromtimestamp(date, UTC)
        now = self._clock.now()
        replies = self._commands.answer(text, sent_at, status)
        if is_late(sent_at, now, self._pace):
            replies[0] = f"(You sent this {duration(now - sent_at)} ago.)\n{replies[0]}"
        for reply in replies:
            await self._reply(reply)

    async def _on_press(self, press: _Press) -> None:
        answer = self._apply(press.data or "")
        try:
            await self._api.call(
                "answerCallbackQuery", {"callback_query_id": press.id, "text": clip(answer, 200)}
            )
        except Rejected:
            await self._reply(esc(answer))  # pressed too long ago to be answered in place
        except NotifyError as e:
            log.warning("could not confirm a button press: %s", e)

    def _apply(self, data: str) -> str:
        parsed = _BUTTON_DATA.fullmatch(data)
        if parsed is None:
            return "This button is not known any more."
        kind, alert_id = BUTTONS[parsed[1]], int(parsed[2])
        try:
            self._store.add_feedback(alert_id, kind, self._clock.now())
        except NotFound:
            return "This alert is not known any more."
        if kind is not FeedbackKind.MUTE:
            return f"Marked as {kind.value}."
        alert = self._store.get_alert(alert_id)
        return f"Muted. To undo: /add {alert.model_id}" if alert else "Muted."

    async def _reply(self, text: str) -> None:
        try:
            await self._send_text(text)
        except NotifyError as e:
            log.warning("could not reply: %s", e)
