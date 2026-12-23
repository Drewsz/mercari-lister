"""What each command does. Changes go straight to the store; answers are Telegram HTML."""

import difflib
import re
import unicodedata
from datetime import datetime, timedelta

from contracts.interfaces import Clock, StatusProvider, Store
from contracts.models import PriceKind
from contracts.packs import PackModel
from contracts.wiring import Packs
from dealfinder.telegram.text import esc, split, status_text, untrusted, yen

HELP = """<b>Commands</b>
/list - models, usual prices, your max prices
/add ags-001 - unmute a model
/max ags-001 9000 - alert at or under this total
/max ags-001 3000 junk - the same for junk units
/max ags-001 off - clear it
/junk on or off - alerts for junk units
/modded on or off - alerts for modded units
/pause - stop everything
/pause off - resume, also after a block
/status"""

MAX_YEN = 9_999_999
# An older "/pause off" may have been sent before the block, so it does not clear one.
FRESH = timedelta(minutes=2)


class Commands:
    def __init__(self, store: Store, packs: Packs, clock: Clock) -> None:
        self._store = store
        self._clock = clock
        # model id -> (its entry, the id whose prices apply)
        self._models: dict[str, tuple[PackModel, str]] = {
            m.id: (m, pack.price_model(m.id)) for pack in packs.values() for m in pack.models
        }

    def answer(self, text: str, sent_at: datetime, status: StatusProvider) -> list[str]:
        """The messages to reply with. NFKC because a Japanese keyboard types full-width."""
        words = unicodedata.normalize("NFKC", text).lower().split()
        if not words or not words[0].startswith("/"):
            return ["Send /help for the commands."]
        command, args = words[0].split("@")[0], words[1:]
        match command:
            case "/start" | "/help":
                return [HELP]
            case "/list":
                return split(self._describe(model_id) for model_id in self._models)
            case "/add":
                return [self._add(args)]
            case "/max":
                return [self._max(args)]
            case "/junk" | "/modded":
                return [self._switch(command[1:], args)]
            case "/pause":
                return [self._pause(args, sent_at)]
            case "/status":
                return [
                    status_text(
                        status.status(),
                        self._store.global_settings(),
                        self._store.unknown_delivery_alerts(),
                    )
                ]
            case _:
                return [f"Unknown command.\n\n{HELP}"]

    def _describe(self, model_id: str) -> str:
        model, priced_as = self._models[model_id]
        settings = self._store.model_settings(model_id)
        head = f"<b>{model_id}</b> {esc(model.name)}{' - MUTED' if settings.muted else ''}"
        if priced_as != model_id:
            return f"{head}\n    priced as {priced_as}"
        limits = [
            f"max {yen(settings.max_normal_jpy)}" if settings.max_normal_jpy is not None else "",
            f"junk max {yen(settings.max_junk_jpy)}" if settings.max_junk_jpy is not None else "",
        ]
        parts = [
            f"usual {self._usual(model_id, PriceKind.NORMAL)}",
            f"junk {self._usual(model_id, PriceKind.JUNK)}",
            *filter(None, limits),
        ]
        return f"{head}\n    {', '.join(parts)}"

    def _usual(self, model_id: str, kind: PriceKind) -> str:
        usual = self._store.get_usual(model_id, kind)
        if usual is None:
            return "not known yet"
        if usual.median_jpy is None:
            return f"not enough data ({usual.sample_count} sales)"
        return f"{yen(usual.median_jpy)} ({usual.sample_count} sales)"

    def _unknown_model(self, name: str) -> str:
        close = difflib.get_close_matches(name, self._models, n=3)
        hint = f" Did you mean {', '.join(close)}?" if close else " /list shows them all."
        return f"No model {untrusted(name, 40)}.{hint}"

    def _add(self, args: list[str]) -> str:
        if len(args) != 1:
            return "Use: /add ags-001"
        if args[0] not in self._models:
            return self._unknown_model(args[0])
        settings = self._store.model_settings(args[0])
        if not settings.muted:
            return f"{args[0]} was not muted."
        self._store.save_model_settings(settings.model_copy(update={"muted": False}))
        return f"{args[0]} is no longer muted."

    def _max(self, args: list[str]) -> str:
        usage = "Use: /max ags-001 9000, or /max ags-001 off. Add junk at the end for junk units."
        if len(args) not in (2, 3) or (len(args) == 3 and args[2] != "junk"):
            return usage
        model_id, value = args[0], args[1]
        if model_id not in self._models:
            return self._unknown_model(model_id)
        priced_as = self._models[model_id][1]
        if priced_as != model_id:
            return f"Nothing changed: for {model_id} the max price of {priced_as} applies."
        if value == "off":
            amount = None
        elif re.fullmatch(r"[¥\\]?([0-9]{1,3}(,[0-9]{3})+|[0-9]{1,7})", value):
            amount = int(re.sub(r"[^0-9]", "", value))
            if not 0 < amount <= MAX_YEN:
                return f"The max price must be from ¥1 to {yen(MAX_YEN)}."
        else:
            return usage
        junk = len(args) == 3
        settings = self._store.model_settings(model_id)
        field = "max_junk_jpy" if junk else "max_normal_jpy"
        self._store.save_model_settings(settings.model_copy(update={field: amount}))
        what = f"{'Junk max' if junk else 'Max'} price for {model_id}"
        muted = f" It is muted: /add {model_id}" if settings.muted else ""
        return f"{what}: {'off' if amount is None else yen(amount)}.{muted}"

    def _switch(self, name: str, args: list[str]) -> str:
        settings = self._store.global_settings()
        field = f"{name}_on"
        if args not in (["on"], ["off"]):
            now = "on" if getattr(settings, field) else "off"
            return f"{name.capitalize()} alerts are {now}. Use: /{name} on or /{name} off"
        self._store.save_global_settings(settings.model_copy(update={field: args == ["on"]}))
        return f"{name.capitalize()} alerts are {args[0]}."

    def _pause(self, args: list[str], sent_at: datetime) -> str:
        settings = self._store.global_settings()
        if args in ([], ["on"]):
            self._store.save_global_settings(settings.model_copy(update={"paused": True}))
            return "Paused. /pause off resumes."
        if args != ["off"]:
            return "Use: /pause or /pause off"
        reason = settings.blocked_reason
        if reason is not None and self._clock.now() - sent_at > FRESH:
            return (
                f"Still stopped. Mercari blocked the app: {untrusted(reason, 300)}\n"
                "Your /pause off is old and may be from before the block. "
                "Send it again to clear the block."
            )
        self._store.save_global_settings(
            settings.model_copy(update={"paused": False, "blocked_reason": None})
        )
        if reason is not None:
            return f"Block cleared, running again. It was: {untrusted(reason, 300)}"
        return "Running." if settings.paused else "It was not paused."
