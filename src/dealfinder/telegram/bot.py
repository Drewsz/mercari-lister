"""Sends to the owner's chat, and long-polls for the owner's buttons and commands."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field, ValidationError

from contracts.config import DealConfig, PaceConfig, TelegramConfig
from contracts.errors import DeliveryUnknown, NotDelivered, NotFound, NotifyError
from contracts.interfaces import Clock, StatusProvider, Store, WatchParser
from contracts.models import Alert, FeedbackKind, Notice, NoticeKind, Photo
from contracts.rules import is_quiet
from contracts.watches import Targets
from dealfinder.telegram.dialog import GO_ON, Dialog, Reading, Reply, Rows
from dealfinder.telegram.text import (
    alert_text,
    clip,
    duration,
    esc,
    notice_text,
    split,
)
from dealfinder.telegram.transport import Api, Rejected

log = logging.getLogger(__name__)

# Limits from https://core.telegram.org/bots/api and /bots/faq, read 2026-12-23.
SECONDS_BETWEEN_MESSAGES = 1.0  # "avoid sending more than one message per second" in a chat
MAX_PHOTO_BYTES = 10_000_000
POLL_SECONDS = 25  # short, because after a sleep the dead connection must time out first
MAX_BACKOFF_SECONDS = 60.0
FORWARDED = (
    "I ignore forwarded messages, because someone else wrote them. Please say it in your own words."
)
MAX_BUTTON_DATA = 64  # bytes
# The owner may have to act, or be about to buy.
LOUD = (NoticeKind.BLOCKED, NoticeKind.NO_POLL, NoticeKind.ERROR, NoticeKind.FOLLOW_UP)
OLD = timedelta(minutes=5)  # an answer to an older message says how old it is

BUTTONS = {"g": FeedbackKind.GOOD, "b": FeedbackKind.BAD, "m": FeedbackKind.MUTE}
_BUTTON_DATA = re.compile(r"v1:([gbm]):([0-9]{1,18})")


class _Id(BaseModel):
    id: int


class _Button(BaseModel):
    callback_data: str | None = None


class _Keyboard(BaseModel):
    inline_keyboard: list[list[_Button]]


class _RepliedTo(BaseModel):
    sender: _Id | None = Field(default=None, alias="from")
    reply_markup: _Keyboard | None = None


class _Message(BaseModel):
    message_id: int
    chat: _Id
    sender: _Id | None = Field(default=None, alias="from")
    date: int  # 0 for a message that is no longer accessible
    text: str | None = None
    reply_to_message: _RepliedTo | None = None
    forward_origin: object = None
    via_bot: object = None

    @property
    def is_his_own(self) -> bool:
        """Telegram names the owner as sender of what he forwards, too."""
        return self.forward_origin is None and self.via_bot is None

    def replied_to(self) -> list[str]:
        """The button data of the message this one replies to."""
        markup = self.reply_to_message.reply_markup if self.reply_to_message else None
        rows = markup.inline_keyboard if markup else []
        return [b.callback_data for row in rows for b in row if b.callback_data]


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
        targets: Targets,
        watch_parser: WatchParser | None,
        pace: PaceConfig,
        deal: DealConfig,
        clock: Clock,
    ) -> None:
        self._api = api
        self._owner = telegram.owner_chat_id
        self._store = store
        self._targets = targets
        self._clock = clock
        self._dialog = Dialog(store, targets, watch_parser, pace, deal, clock)
        self._reading: asyncio.Task[None] | None = None  # Dialog allows one at a time
        self._one_at_a_time = asyncio.Lock()
        self._next_send = 0.0  # monotonic
        self._flood_until = 0.0  # monotonic; Telegram told us to wait until then

    # --- Notifier -----------------------------------------------------------------------------

    async def send_alert(self, alert: Alert, photo: Photo | None, *, silent: bool = False) -> int:
        text = alert_text(alert, self._clock.now())
        watch = self._targets.watch(alert.watch_id)
        mute = "Mute model" if watch and watch.spec.pack_id else "Pause watch"
        rows = [
            [("Open listing", alert.url)],
            [("Good", f"v1:g:{alert.alert_id}"), ("Bad", f"v1:b:{alert.alert_id}")],
            [(mute, f"v1:m:{alert.alert_id}"), ("Open watch", f"w:o:{alert.watch_id}")],
        ]
        more = {"disable_notification": silent, **_markup(rows)}
        if photo is not None and len(photo.content) <= MAX_PHOTO_BYTES:
            try:
                return await self._send(
                    "sendPhoto",
                    {"caption": text, "parse_mode": "HTML", **more},
                    photo=(photo.content, photo.media_type),
                )
            except Rejected as e:
                if e.status not in (400, 413):
                    raise
                log.warning("photo refused, sending the alert without it: %s", e)
        return await self._send_text(text, more)

    async def send_notice(self, notice: Notice) -> None:
        settings = self._store.global_settings()
        rows: Rows = []
        if notice.kind is NoticeKind.BLOCKED or settings.blocked_reason is not None:
            rows = [[("Go on", GO_ON), ("Status", "w:st")]]
        elif notice.kind is NoticeKind.DAILY:
            rows = [[("My watches", "w:l"), ("Status", "w:st")]]
        silent = notice.kind not in LOUD or is_quiet(self._clock.now(), settings)
        await self._send_text(
            notice_text(notice.text), {"disable_notification": silent, **_markup(rows)}
        )

    async def _send_text(
        self, text: str, more: dict[str, object], method: str = "sendMessage"
    ) -> int:
        # No preview: Telegram would fetch the listing page from Mercari to make one.
        no_preview = {"is_disabled": True}
        return await self._send(
            method,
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
            blocked = self._store.global_settings().blocked_reason is not None  # before sending
            try:
                result = await self._api.call(
                    method, {"chat_id": self._owner, **params}, photo=photo
                )
            except Rejected as e:
                self._flood_until = self._clock.monotonic() + e.retry_after
                raise
            finally:
                self._next_send = self._clock.monotonic() + SECONDS_BETWEEN_MESSAGES
        answer = result if isinstance(result, dict) else {}
        message_id, date = answer.get("message_id"), answer.get("date")
        if not isinstance(message_id, int):
            raise DeliveryUnknown(f"{method}: accepted, but the answer has no message id")
        if isinstance(date, int) and blocked and method != "editMessageText":
            self._dialog.told_of_block(datetime.fromtimestamp(date, UTC))
        return message_id

    # --- Buttons and commands -----------------------------------------------------------------

    async def run(self, status: StatusProvider) -> None:
        """Updates that came in while the Mac slept (Telegram keeps them 24 h) are handled in
        order."""
        try:
            await self._poll(status)
        finally:
            if self._reading is not None:
                self._reading.cancel()
                await asyncio.wait([self._reading])

    async def _poll(self, status: StatusProvider) -> None:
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
                    await self._reply(
                        Reply("That failed. The log has the details. /list shows what is saved.")
                    )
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
                await self._on_press(press, status)
        elif (message := update.message) is not None:
            sender = message.sender.id if message.sender else None
            if sender == self._owner and message.chat.id == self._owner and message.text:
                if message.is_his_own:
                    await self._on_text(message, message.text, status)
                else:
                    await self._reply(Reply(FORWARDED))

    async def _on_text(self, message: _Message, text: str, status: StatusProvider) -> None:
        sent_at = datetime.fromtimestamp(message.date, UTC)
        age = self._clock.now() - sent_at
        replies = self._dialog.on_text(text, sent_at, message.replied_to(), status)
        note = f"(You sent this {duration(age)} ago.)\n" if age > OLD else ""
        for i, reply in enumerate(replies):
            await self._show(reply, note="" if i else note)

    async def _on_press(self, press: _Press, status: StatusProvider) -> None:
        data = press.data or ""
        if not data.startswith("w:"):
            toast, reply = self._feedback(data)
            if not await self._toast(press.id, toast) and reply is None:
                reply = Reply(esc(toast))  # pressed too long ago to be answered in place
            if reply is not None:
                await self._reply(reply)
            return
        await self._toast(press.id)  # stops the waiting sign; the answer is in the chat
        message_id = press.message.message_id if press.message else None
        date = press.message.date if press.message else 0
        sent_at = datetime.fromtimestamp(date, UTC) if date else None
        for reply in self._dialog.on_press(data, status, sent_at):
            await self._show(reply, message_id if reply.edit else None)

    async def _show(self, reply: Reply, message_id: int | None = None, note: str = "") -> None:
        reply.text = note + reply.text
        if reply.reading is None:
            await self._reply(reply, message_id)
        else:  # not awaited: /pause must work while Claude reads
            self._reading = asyncio.create_task(
                self._read(reply, reply.reading, message_id, note), name="telegram-reading"
            )

    async def _read(
        self, waiting: Reply, reading: Reading, message_id: int | None, note: str
    ) -> None:
        """Say that it is being read, and put the proposal in place of that message."""
        shown = None
        try:
            shown = await self._reply(waiting, message_id)
            answer = await self._dialog.read(reading)
            answer.text = note + answer.text
        except Exception:
            log.exception("could not read a sentence")
            answer = Reply("That failed, and nothing was changed. The log has the details.")
        finally:
            self._dialog.reading_over()
        await self._reply(answer, shown)

    def _feedback(self, data: str) -> tuple[str, Reply | None]:
        parsed = _BUTTON_DATA.fullmatch(data)
        if parsed is None:
            return "This button is not known any more.", None
        kind, alert_id = BUTTONS[parsed[1]], int(parsed[2])
        try:
            if kind is FeedbackKind.MUTE:
                return self._dialog.muted(alert_id)
            self._store.add_feedback(alert_id, kind, self._clock.now())
        except NotFound:
            return "This alert is not known any more.", None
        return f"Marked as {kind.value}.", None

    async def _toast(self, press_id: str, text: str = "") -> bool:
        return await self._quietly(
            "answerCallbackQuery", {"callback_query_id": press_id, "text": clip(text, 200)}
        )

    async def _quietly(self, method: str, params: dict[str, object]) -> bool:
        """For what is nice to have. False if it did not work."""
        try:
            await self._api.call(method, params)
        except NotifyError as e:
            log.info("%s", e)
            return False
        return True

    async def _reply(self, reply: Reply, message_id: int | None = None) -> int | None:
        """A new message, or a new text for an old one if that is still possible. Returns the id
        of the message that now shows it; None if it could not be sent."""
        *before, last = split(reply.text.split("\n"))
        try:
            # Too long for one message: the buttons come last, and only if all before it arrived,
            # so nothing can be confirmed unseen.
            for part in before:
                await self._put(part, [], message_id)
                message_id = None
            return await self._put(last, reply.rows, message_id)
        except NotifyError as e:
            log.warning("could not reply: %s", e)
            return None

    async def _put(self, text: str, rows: Rows, message_id: int | None) -> int:
        more = _markup(rows)
        if message_id is not None:
            try:
                edited = {"message_id": message_id, **more}
                return await self._send_text(text, edited, "editMessageText")
            except Rejected as e:
                if "not modified" in str(e):
                    return message_id
                if e.status != 400:
                    raise
        return await self._send_text(text, more)


def _markup(rows: Rows) -> dict[str, object]:
    """Telegram refuses the whole message for one button with too much data, so leave it out."""
    keyboard = [
        [
            {"text": label, "url" if data.startswith("https://") else "callback_data": data}
            for label, data in row
            if data.startswith("https://") or len(data.encode()) <= MAX_BUTTON_DATA
        ]
        for row in rows
    ]
    return {"reply_markup": {"inline_keyboard": [row for row in keyboard if row]}}
