"""What the bot answers to the owner's texts and buttons. No network here: `Reply` objects go back
to bot.py. Changes go straight to the store.

Nothing that needs Confirm is stored before it. Proposals and undo steps live in memory, so after a
restart their buttons only answer that they have expired.

Button data is `w:<verb>:<arguments>`, 64 bytes at most. Buttons carry the value to set, never
"toggle", so an old or a repeated press does what its label said.
"""

import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from contracts.config import DealConfig, PaceConfig
from contracts.errors import AIError, StaleWatch
from contracts.interfaces import Clock, StatusProvider, Store, WatchParser
from contracts.models import FeedbackKind, Priority, Watch, WatchSpec, WatchState
from contracts.packs import Pack
from contracts.rules import Demand
from contracts.watches import Targets, searches_of, spec_from_pack, wanted
from dealfinder.telegram import cards, edit
from dealfinder.telegram.cards import on_off, own, title
from dealfinder.telegram.text import (
    clip,
    quiet,
    split,
    status_text,
    typed,
    untrusted,
)

log = logging.getLogger(__name__)

Rows = list[list[tuple[str, str]]]  # rows of (label, button data or https address)

FRESH = timedelta(minutes=2)  # an older "/resume" may be from before the block
GO_ON = "w:g:paused:off"
BLOCK_TOLD = "telegram_block_told"  # when the first message about the present block went out
ANSWER_WITHIN = timedelta(minutes=10)  # for a value the bot asked for
MAX_REMEMBERED = 50
MAX_WATCH_BUTTONS = 60

HELP = """<b>Just write what you want</b>
<i>wireless headphones under 15000, only black</i>
I show what I understood, and you confirm.

<b>To change a watch</b>
Open it with /list and tap, or reply to its card or alert:
<i>under 12000, no scratches</i>

<b>Commands</b>
/list - your watches
/add - add a watch, with words or from the menu
/pause - stop everything
/resume - go on, also after a block
<code>/watch w1</code> - one watch, with all its buttons
<code>/pause w1</code>, <code>/resume w1</code>, <code>/delete w1</code>
<code>/max w1 9000</code> - always alert at or under this total
<code>/max w1 3000 junk</code> - the same for junk units
/junk on or off, /modded on or off - for all watches
/settings - quiet hours, how often to check
/status - is it all working
/set w1 price 3000-15000 - any setting without buttons
"""
SET_HELP = f"""Use: /set w1 setting value
Settings: {", ".join(edit.FIELD_NAMES)}
Examples:
/set w1 price 15000 (or 3000-15000, or off)
/set w1 condition good+
/set w1 exclude +case, cable (or -case, or off)"""

# field -> (question, offered values with labels)
_QUESTIONS: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "price": (
        "Send a price or a range.\n"
        "<b>15000</b>: nothing dearer is shown, and everything up to it alerts, except junk.\n"
        "<b>3000-15000</b>: only the range; the deal line still decides.",
        [("Any price", "off")],
    ),
    "max": (
        "At or under this total, shipping included, I always alert, whatever the usual price.\n"
        "Send a price such as <b>9000</b>.",
        [("Off", "off")],
    ),
    "percent": (
        "I alert when the total is at or under this part of the usual price.\n"
        "Tap one or send a number.",
        [("50%", "50"), ("60%", "60"), ("70%", "70"), ("80%", "80"), ("Default", "default")],
    ),
    "words": (
        "Send the new search words, as Japanese sellers write them. Separate up to 3 searches "
        "with commas. They replace the old ones.",
        [],
    ),
    "exclude": (
        "Send words to add, separated by commas. A listing with one of them in its title is "
        "skipped. Tap a word to remove it.",
        [],
    ),
    "must": (
        "Send what it must have, such as <b>with box</b>. The AI checks each one. "
        "Tap one to remove it.",
        [],
    ),
    "condition": (
        "Which conditions, as graded by the seller?",
        [
            ("New", "new"),
            ("Like new or better", "like_new+"),
            ("Good or better", "good+"),
            ("Fair or better", "fair+"),
            ("Poor or better", "poor+"),
            ("Any", "any"),
        ],
    ),
    "stars": (
        "Lowest seller rating? Sellers without reviews then do not count.",
        [("4.0", "4"), ("4.5", "4.5"), ("4.8", "4.8"), ("Any", "off")],
    ),
    "priority": (
        "When the limits are short, low slows down first and high last.",
        [(p.value.capitalize(), p.value) for p in Priority],
    ),
    "name": ("Send the new name.", []),
}
_ADDS = ("exclude", "must")  # a typed answer adds to the list instead of replacing it
_LISTS = {"exclude": "exclude", "must": "must_have"}


@dataclass(frozen=True)
class Reading:
    """A sentence for Claude. It takes seconds or hangs, so bot.py runs it beside the rest."""

    text: str
    base: WatchSpec | None  # what the sentence changes; None = a new watch
    watch: Watch | None  # the saved watch behind it, as it is now
    token: str = ""  # the unconfirmed proposal it changes
    sentence: str = ""  # the first one, if this changes a proposal


@dataclass
class Reply:
    text: str
    rows: Rows = field(default_factory=list)
    edit: bool = False  # replace the message whose button was pressed
    reading: Reading | None = None  # pass it to Dialog.read and show the answer in place of this


def _expired() -> Reply:
    return Reply("This has expired. Please send it again.", [[("My watches", "w:l")]])


@dataclass(frozen=True)
class Proposal:
    """Something that waits for Confirm, or, as "undo", the settings before a change."""

    kind: Literal["add", "edit", "resume", "delete", "undo"]
    spec: WatchSpec
    watch: Watch | None = None  # as it was then; None = a new one
    note: str = ""
    sentence: str = ""


@dataclass(frozen=True)
class _Asked:
    """The next plain text answers this."""

    at: datetime
    watch_id: str = ""
    field: str = ""
    token: str = ""  # a proposal to change


class Dialog:
    def __init__(
        self,
        store: Store,
        targets: Targets,
        watch_parser: WatchParser | None,
        pace: PaceConfig,
        deal: DealConfig,
        clock: Clock,
    ) -> None:
        self._store = store
        self._targets = targets
        self._parser = watch_parser
        self._pace = pace
        self._deal = deal
        self._percent = deal.max_percent_of_usual  # where a watch sets none
        self._reading = False
        self._clock = clock
        self._proposals: dict[str, Proposal] = {}
        self._asked: _Asked | None = None

    # --- Texts --------------------------------------------------------------------------------

    def on_text(
        self, text: str, sent_at: datetime, replied_to: list[str], status: StatusProvider
    ) -> list[Reply]:
        """`replied_to` = the button data of the message this one is a Telegram reply to."""
        text = typed(text)
        asked, self._asked = self._asked, None
        try:
            if text.lstrip()[:1] in "/／":
                return self._command(text.strip(), sent_at, status)
            if asked is not None and sent_at - asked.at <= ANSWER_WITHIN:
                about = asked.token or asked.watch_id
                if not replied_to or any(about in data.split(":") for data in replied_to):
                    return [self._answered(asked, text)]
            for data in replied_to:
                if (reply := self._about(data, text)) is not None:
                    return [reply]
            watch, sentence = self._named(text)
            return [self._sentence(sentence, watch)]
        except ValueError as e:
            if asked is not None:
                self._asked = asked  # a slip in the answer: he may just send it again
            return [Reply(f"Nothing changed: {untrusted(edit.explain(e), 500)}.")]

    def _answered(self, asked: _Asked, text: str) -> Reply:
        if asked.token:
            return self._amend(asked.token, text)
        watch = self._watch(asked.watch_id)
        value = text.strip()
        if asked.field in _ADDS and value[:1] not in "+-" and edit.plain(value) not in edit.OFF:
            value = f"+{value}"
        return self._submit(watch, edit.changed(watch.spec, asked.field, value, self._packs))

    def _about(self, data: str, text: str) -> Reply | None:
        """A text sent as a reply to a proposal, a card or an alert."""
        if found := re.fullmatch(r"w:y:(\w+)", data):
            return self._amend(found[1], text)
        if found := re.match(r"w:[a-z]+:(w[0-9]+)(?::|$)", data):
            return self._sentence(text, self._watch(found[1]))
        if found := re.fullmatch(r"v1:g:([0-9]{1,18})", data):
            alert = self._store.get_alert(int(found[1]))
            if alert is not None:
                return self._sentence(text, self._watch(alert.watch_id))
        return None

    def _named(self, text: str) -> tuple[Watch | None, str]:
        """The watch a sentence is about: "w3 under 9000", or one whose name it contains."""
        if found := re.match(r"\s*(w[0-9]+)\b[\s:,]*(.*)", text, re.IGNORECASE | re.DOTALL):
            watch = self._targets.watch(found[1].lower())
            if watch is not None and found[2]:
                return self._watch(watch.watch_id), found[2]
        said = f" {' '.join(edit.plain(text).split())} "
        hits = [
            w for w in self._shown() if f" {' '.join(edit.plain(w.spec.name).split())} " in said
        ]
        return (hits[0] if len(hits) == 1 else None), text

    def _sentence(self, text: str, watch: Watch | None) -> Reply:
        return self._start(Reading(text, watch.spec if watch else None, watch, sentence=text))

    def _amend(self, token: str, text: str) -> Reply:
        old = self._proposals.get(token)
        if old is None or old.kind not in ("add", "edit"):
            return _expired()
        return self._start(Reading(text, old.spec, old.watch, token, old.sentence))

    def _start(self, reading: Reading) -> Reply:
        if self._parser is None:
            return self._unread(reading)
        if self._reading:
            raise ValueError("I am still reading your last message; send this again in a moment")
        self._reading = True
        return Reply("Reading…", reading=reading)

    async def read(self, reading: Reading) -> Reply:
        """The proposal for a sentence. Everything else goes on meanwhile, so look again at what
        it was about."""
        spec = None
        try:
            if self._parser is not None:
                spec = await self._parser.propose(reading.text, reading.base)
                self._targets.preview("new", spec)
        except (AIError, ValueError) as e:
            log.info("sentence not read: %s", type(e).__name__)
            spec = None
        try:
            return self._read(reading, spec)
        except ValueError as e:
            return Reply(f"Nothing changed: {untrusted(edit.explain(e), 500)}.")

    def reading_over(self) -> None:
        """Call it after `read`, however that ended: the next sentence may come."""
        self._reading = False

    def _read(self, reading: Reading, spec: WatchSpec | None) -> Reply:
        watch = reading.watch
        if watch is not None:
            now = self._watch(watch.watch_id)
            if now.revision != watch.revision:
                return self._card(
                    now,
                    "Out of date: the watch was changed while I was reading, so I did not use "
                    "your message. Send it again if you still want it. This is how it is now:",
                )
            watch = now  # it may have been paused
        if reading.token and reading.token not in self._proposals:
            return Reply(
                "You confirmed or cancelled that while I was reading, so I did not use your "
                "last message.",
                [[("My watches", "w:l")]],
            )
        if spec is None:
            return self._unread(reading)
        self._proposals.pop(reading.token, None)
        kind: Literal["add", "edit"] = "edit" if watch else "add"
        return self._propose(
            Proposal(kind, spec, watch, note="I understood:", sentence=reading.sentence)
        )

    def _unread(self, reading: Reading) -> Reply:
        """What is left without Claude."""
        if reading.token:
            return Reply(
                "The AI cannot read this now. Confirm first, then use the buttons, or start again.",
                self._confirm_rows(reading.token),
            )
        if reading.watch is not None:
            return self._card(
                self._any_watch(reading.watch.watch_id),
                "The AI cannot read this now. Nothing changed; please use the buttons.",
            )
        note = "The AI cannot read this now, so I took your words as the search:"
        spec = edit.without_ai(reading.text)
        return self._propose(Proposal("add", spec, note=note, sentence=reading.text))

    # --- Commands -----------------------------------------------------------------------------

    def _command(self, text: str, sent_at: datetime, status: StatusProvider) -> list[Reply]:
        words = text.split(maxsplit=1)
        command = edit.plain(words[0]).split("@")[0]
        rest = words[1].strip() if len(words) > 1 else ""
        args = edit.plain(rest).split()
        match command:
            case "/start" | "/help":
                return [Reply(HELP, [[("My watches", "w:l"), ("Add a watch", "w:am")]])]
            case "/list":
                return self._list()
            case "/status":
                return [self._status(status)]
            case "/settings":
                return [self._settings_command(args)]
            case "/junk" | "/modded":
                if args not in (["on"], ["off"]):
                    return [Reply(f"Use: {command} on or {command} off", self._settings().rows)]
                return [self._set_global(command[1:], args[0])]
            case "/add":
                return [self._sentence(rest, None) if rest else self._add_menu()]
            case "/pause":
                return [self._pause(args, sent_at)]
            case "/resume" if not args:
                return [self._go_on(self._clock.now() - sent_at <= FRESH)]
            case "/watch" | "/resume" | "/delete":
                if len(args) != 1:
                    return [Reply(f"Use: {command} w1"), *self._list()]
                watch = self._any_watch(args[0])
                if command == "/watch":
                    return [self._card(watch)]
                return [
                    self._ask_resume(watch) if command == "/resume" else self._ask_delete(watch)
                ]
            case "/max":
                return [self._max(args)]
            case "/set":
                parts = rest.split(maxsplit=2)
                if len(parts) != 3:
                    return [Reply(SET_HELP)]
                watch_id, name, value = parts
                watch = self._watch(edit.plain(watch_id))
                return [self._submit(watch, edit.changed(watch.spec, name, value, self._packs))]
            case _:
                return [Reply(f"Unknown command.\n\n{HELP}")]

    def _max(self, args: list[str]) -> Reply:
        junk = args[-1:] == ["junk"]
        args = args[: len(args) - junk]
        if len(args) not in (2, 3):
            return Reply("Use: /max w1 9000, or /max w1 off. You may add a model id, and junk.")
        watch = self._watch(args[0])
        if len(args) == 2:
            spec = edit.changed(watch.spec, "junkmax" if junk else "max", args[1], self._packs)
        else:
            amount = edit.yen_or_off(args[1])
            spec = edit.with_limit(watch.spec, args[2], amount, junk, self._packs)
        return self._submit(watch, spec)

    def _pause(self, args: list[str], sent_at: datetime) -> Reply:
        if args and args[0] not in ("on", "off"):
            return self._pause_watch(self._watch(args[0]))
        if args == ["off"]:
            return self._go_on(self._clock.now() - sent_at <= FRESH)
        settings = self._store.global_settings()
        self._store.save_global_settings(settings.model_copy(update={"paused": True}))
        return Reply(
            "<b>Everything is paused.</b> No checks and no alerts until /resume",
            [[("Go on", GO_ON)]],
        )

    def _go_on(self, after_block: bool) -> Reply:
        """`after_block`: he asked for it when he could know of the present block."""
        settings = self._store.global_settings()
        reason = settings.blocked_reason
        if reason is not None and not after_block:
            return Reply(
                f"<b>Still stopped.</b> Mercari blocked the app: {untrusted(reason, 300)}\n"
                "What you sent or pressed may be from before the block. "
                "To clear the block, send /resume"
            )
        self._store.set_state(BLOCK_TOLD, "")
        self._store.save_global_settings(
            settings.model_copy(update={"paused": False, "blocked_reason": None})
        )
        active = len(self._targets.active())
        now = f"Running, {active} active watch{'es' * (active != 1)}."
        if reason is not None:
            return Reply(f"<b>Block cleared.</b> {now} It was: {untrusted(reason, 300)}")
        return Reply(now)

    # --- Buttons ------------------------------------------------------------------------------

    def told_of_block(self, sent_at: datetime) -> None:
        """A message went out while the app was blocked. "Go on" under it or a later one may clear
        this block; under an older one it may not."""
        blocked = self._store.global_settings().blocked_reason is not None
        if blocked and not self._store.get_state(BLOCK_TOLD):
            self._store.set_state(BLOCK_TOLD, sent_at.isoformat())

    def _knew_of_block(self, sent_at: datetime | None) -> bool:
        told = self._store.get_state(BLOCK_TOLD)
        return bool(told and sent_at and sent_at >= datetime.fromisoformat(told))

    def on_press(
        self, data: str, status: StatusProvider, sent_at: datetime | None = None
    ) -> list[Reply]:
        """For data that starts with "w:". The first reply takes the place of the message, which
        was sent at `sent_at` by Telegram's clock; None = not known."""
        self._asked = None
        if data == GO_ON:
            reply = self._go_on(self._knew_of_block(sent_at))
            reply.edit = True
            return [reply]
        _, verb, *rest = [*data.split(":"), "", "", ""]
        a, b, c, d = (*rest, "")[:4]
        try:
            if verb == "l":
                replies = self._list()
                replies[0].edit = len(replies) == 1
                return replies
            reply = self._pressed(verb, a, b, c, d, status)
        except ValueError as e:
            return [Reply(f"Nothing changed: {untrusted(edit.explain(e), 500)}.")]
        reply.edit = verb != "o"
        return [reply]

    def _pressed(self, verb: str, a: str, b: str, c: str, d: str, status: StatusProvider) -> Reply:
        match verb:
            case "o" | "v":
                return self._card(self._any_watch(a))
            case "e":
                return self._ask(self._watch(a), b)
            case "s":
                watch = self._watch(a)
                return self._submit(watch, edit.changed(watch.spec, b, c, self._packs))
            case "rm":
                return self._remove(self._watch(a), b, int(c), int(d))
            case "m":
                watch = self._watch(a)
                spec = edit.with_model(watch.spec, c, b == "on", self._packs)
                return self._submit(watch, spec, menu=True)
            case "p":
                return self._pause_watch(self._watch(a))
            case "r":
                return self._ask_resume(self._any_watch(a))
            case "x":
                return self._ask_delete(self._watch(a))
            case "y":
                return self._confirm(a)
            case "n":
                return self._cancel(a)
            case "c" if a in self._proposals:
                self._asked = _Asked(self._clock.now(), token=a)
                old = self._proposals[a]
                return Reply(
                    f"{self._proposal_text(old)}\n\n<b>Write what to change.</b>",
                    self._confirm_rows(a),
                )
            case "t" if a in self._proposals:
                return self._propose(self._proposals.pop(a))
            case "pp" if b in self._proposals:
                self._store.set_watch_state(self._watch(a).watch_id, WatchState.PAUSED)
                return self._propose(self._proposals.pop(b))
            case "i" if a in self._proposals:
                rows = [[(self._label(w), f"w:ii:{w.watch_id}:{a}")] for w in self._shown()]
                return Reply(
                    "Which watch did you mean?",
                    [*rows[:MAX_WATCH_BUTTONS], [("Cancel", f"w:n:{a}")]],
                )
            case "ii" if b in self._proposals:
                reply = self._sentence(self._proposals[b].sentence, self._watch(a))
                self._proposals.pop(b)
                return reply
            case "nw" if a in self._proposals:
                reply = self._sentence(self._proposals[a].sentence, None)
                self._proposals.pop(a)
                return reply
            case "u":
                return self._undo(a)
            case "am":
                return self._add_menu()
            case "ap":
                if a not in self._packs:
                    raise ValueError("that pack is gone")
                spec = spec_from_pack(self._packs[a])
                return self._propose(Proposal("add", spec, note="New watch:"))
            case "d":
                return self._deleted()
            case "g":
                return self._set_global(a, b) if a else self._settings()
            case "st":
                return self._status(status)
            case _:
                return _expired()

    def muted(self, alert_id: int) -> tuple[str, Reply | None]:
        """Mute under an alert: a short answer, and a message that can undo it."""
        alert = self._store.get_alert(alert_id)
        if alert is None:
            return "This alert is not known any more.", None
        watch = self._targets.watch(alert.watch_id)
        if watch is None or watch.state is WatchState.DELETED:
            return "Its watch is deleted already.", None
        self._store.add_feedback(alert_id, FeedbackKind.MUTE, self._clock.now())
        if watch.spec.pack_id is None:
            now = self._watch(alert.watch_id)
            return "Paused.", Reply(
                f"{title(now)}\n<b>Paused.</b> No more checks or alerts for this watch.",
                [[("Resume", f"w:r:{now.watch_id}"), ("Open watch", f"w:v:{now.watch_id}")]],
            )
        return "Muted.", Reply(
            f"{title(watch)}\n<b>Muted: {own(alert.model_name, 80)}.</b> "
            "The other models in this watch still alert.",
            [
                [("Undo", f"w:m:{watch.watch_id}:on:{alert.model_id}")],
                [("Open watch", f"w:v:{watch.watch_id}")],
            ],
        )

    # --- Changing a watch ---------------------------------------------------------------------

    @property
    def _packs(self) -> dict[str, Pack]:
        return self._targets.packs

    def _any_watch(self, watch_id: str) -> Watch:
        watch = self._targets.watch(watch_id)
        if watch is None:
            raise ValueError(f"there is no watch {watch_id}; /list shows them all")
        return watch

    def _watch(self, watch_id: str) -> Watch:
        watch = self._any_watch(watch_id)
        if watch.state is WatchState.DELETED:
            raise ValueError(f"{watch_id} is deleted; /resume {watch_id} brings it back")
        return watch

    def _targets_watch(self, watch: Watch | None) -> Watch:
        """The same watch as it is now."""
        if watch is None:
            raise ValueError("that watch is gone")
        return self._any_watch(watch.watch_id)

    def _shown(self) -> list[Watch]:
        return [w for w in self._store.watches() if w.state is not WatchState.DELETED]

    def _remember(self, proposal: Proposal) -> str:
        token = secrets.token_hex(4)
        self._proposals[token] = proposal
        while len(self._proposals) > MAX_REMEMBERED:
            del self._proposals[next(iter(self._proposals))]
        return token

    def _submit(self, watch: Watch, spec: WatchSpec, *, menu: bool = False) -> Reply:
        """Apply a change made by hand, or ask first if it changes what is searched and how
        often."""
        self._targets.preview(watch.watch_id, spec)
        old = watch.spec
        if spec == old:
            return self._card(watch, "Nothing changed: it was so already.")
        if (spec.phrases, spec.pack_id, spec.priority) != (old.phrases, old.pack_id, old.priority):
            return self._propose(Proposal("edit", spec, watch, note="Change:"))
        return self._save(watch, spec, menu=menu)

    def _save(self, watch: Watch, spec: WatchSpec, *, menu: bool = False) -> Reply:
        try:
            saved = self._store.update_watch(watch.watch_id, spec, watch.revision)
        except StaleWatch:
            return self._card(
                self._targets_watch(watch),
                "Not saved: the watch was changed in the meantime. This is how it is now:",
            )
        lines = cards.differences(watch.spec, spec, self._targets, self._percent)
        note = "\n".join(["<b>Saved.</b>", *lines])
        undo = self._remember(Proposal("undo", watch.spec, saved))
        reply = self._models(saved, note) if menu else self._card(saved, note)
        reply.rows.insert(0, [("Undo", f"w:u:{undo}")])
        return reply

    def _undo(self, token: str) -> Reply:
        step = self._proposals.pop(token, None)
        if step is None or step.kind != "undo" or step.watch is None:
            return _expired()
        now = self._watch(step.watch.watch_id)
        if now.revision != step.watch.revision:
            return self._card(now, "Not undone: the watch was changed after that.")
        return self._submit(now, step.spec)

    def _demands_after(self, proposal: Proposal) -> list[Demand] | None:
        """None if the polls stay as they are, because the watch is paused."""
        if proposal.kind == "add":
            return self._targets.demands_with(None, proposal.spec)
        assert proposal.watch is not None  # noqa: S101 - only "add" has none
        watch_id = proposal.watch.watch_id
        if proposal.kind == "resume" or self._targets.is_active(watch_id):
            return self._targets.demands_with(watch_id, proposal.spec)
        return None

    def _propose(self, proposal: Proposal) -> Reply:
        """Show what Confirm would do. Nothing is stored in the database."""
        after = self._demands_after(proposal)
        if proposal.kind == "edit" and proposal.watch and proposal.spec == proposal.watch.spec:
            return self._card(self._targets_watch(proposal.watch), "I see nothing to change here.")
        token = self._remember(proposal)
        text = self._proposal_text(proposal)
        if after is not None and self._too_many(after):
            return self._no_room(token, text, after)
        return Reply(text, self._confirm_rows(token))

    def _too_many(self, after: list[Demand]) -> bool:
        most = max(self._pace.max_active_searches, searches_of(self._targets.demands()))
        return searches_of(after) > most

    def _proposal_text(self, p: Proposal) -> str:
        switches = self._store.global_settings()
        after = self._demands_after(p)
        if p.watch is None:
            lines = [p.note, f"<b>{own(p.spec.name)}</b>"]
            lines += cards.settings_lines(p.spec, self._targets, switches, self._percent, full=True)
            lines += [f"You already have {title(w)} for this." for w in self._twins(p)]
        elif p.kind == "resume":
            lines = [title(p.watch), "Start checking again?"]
        else:
            lines = [title(p.watch), p.note]
            lines += cards.differences(p.watch.spec, p.spec, self._targets, self._percent)
            if (p.spec.phrases, p.spec.pack_id) != (p.watch.spec.phrases, p.watch.spec.pack_id):
                lines.append("Listings waiting for a price drop are dropped.")
        lines.append("")
        if after is None:
            lines.append("The watch stays paused.")
        else:
            watch_id = p.watch.watch_id if p.watch else None
            lines += cards.cost_lines(watch_id, after, self._targets, switches, self._pace)
        return "\n".join(lines)

    def _twins(self, p: Proposal) -> list[Watch]:
        """Watches he has for what a new one would look for."""
        if p.kind != "add":
            return []
        words = {edit.plain(x) for x in p.spec.phrases}
        return [
            w
            for w in self._shown()
            if (p.spec.pack_id and w.spec.pack_id == p.spec.pack_id)
            or words & {edit.plain(x) for x in w.spec.phrases}
        ][:3]

    def _change_rows(self, token: str) -> Rows:
        p = self._proposals.get(token)
        twins = self._twins(p) if p and p.sentence else []
        return [[(f"Change {self._label(w)}", f"w:ii:{w.watch_id}:{token}")] for w in twins]

    def _confirm_rows(self, token: str) -> Rows:
        p = self._proposals.get(token)
        rows = self._change_rows(token)
        yes = "Add a new watch" if rows else "Confirm"
        rows.append([(yes, f"w:y:{token}"), ("Cancel", f"w:n:{token}")])
        if p and p.kind in ("add", "edit") and self._parser is not None:
            rows.append([("Change something", f"w:c:{token}")])
            if p.kind == "add" and p.sentence and self._shown() and not self._change_rows(token):
                rows.append([("I meant a watch I have", f"w:i:{token}")])
            if p.kind == "edit" and p.sentence:
                rows.append([("Make it a new watch", f"w:nw:{token}")])
        return rows

    def _no_room(self, token: str, text: str, after: list[Demand]) -> Reply:
        order = list(Priority)  # high first
        others = sorted(
            self._targets.demands(), key=lambda d: (order.index(d.priority), d.searches)
        )
        rows = self._change_rows(token)
        mine = self._proposals[token].watch
        others = [d for d in others if mine is None or d.watch_id != mine.watch_id]
        for demand in reversed(others[-8:]):
            watch = self._any_watch(demand.watch_id)
            label = f"Pause {clip(watch.spec.name, 30)} (frees {demand.searches})"
            rows.append([(label, f"w:pp:{demand.watch_id}:{token}")])
        rows.append([("Try again", f"w:t:{token}"), ("Cancel", f"w:n:{token}")])
        most = self._pace.max_active_searches
        return Reply(
            f"{text}\n\n<b>No room:</b> that would be {searches_of(after)} searches, and {most} "
            "is the most. Pause something first:",
            rows,
        )

    def _confirm(self, token: str) -> Reply:
        p = self._proposals.pop(token, None)
        if p is None or p.kind == "undo":
            return _expired()
        if p.watch is not None:
            now = self._any_watch(p.watch.watch_id)
            if (now.revision, now.state) != (p.watch.revision, p.watch.state):
                return self._card(
                    now, "Not done: the watch was changed in the meantime. This is how it is now:"
                )
        if p.kind == "delete" and p.watch is not None:
            gone = self._store.set_watch_state(p.watch.watch_id, WatchState.DELETED)
            return Reply(
                f"{title(gone)}\n<b>Deleted.</b> It is not checked any more.",
                [[("Bring back", f"w:r:{gone.watch_id}"), ("My watches", "w:l")]],
            )
        self._targets.preview(p.watch.watch_id if p.watch else "new", p.spec)
        after = self._demands_after(p)
        if after is not None and self._too_many(after):  # others were added since
            return self._propose(p)
        if p.watch is None:
            return self._card(self._store.add_watch(p.spec), "<b>Saved. This is now in force:</b>")
        if p.kind == "resume":
            watch = self._store.set_watch_state(p.watch.watch_id, WatchState.ACTIVE)
            return self._card(watch, "<b>Running again. This is now in force:</b>")
        return self._save(p.watch, p.spec)

    def _cancel(self, token: str) -> Reply:
        p = self._proposals.pop(token, None)
        if p is None:
            return _expired()
        if p.watch is not None:
            return self._card(self._targets_watch(p.watch), "Cancelled, nothing changed.")
        return Reply("Cancelled, nothing was saved.", [[("My watches", "w:l")]])

    def _pause_watch(self, watch: Watch) -> Reply:
        paused = self._store.set_watch_state(watch.watch_id, WatchState.PAUSED)
        return self._card(paused, "<b>Paused.</b> No checks and no alerts until you resume it.")

    def _ask_resume(self, watch: Watch) -> Reply:
        if watch.state is WatchState.ACTIVE:
            return self._card(watch, "It is running already.")
        return self._propose(Proposal("resume", watch.spec, watch))

    def _ask_delete(self, watch: Watch) -> Reply:
        if watch.state is WatchState.DELETED:
            return self._card(watch, "It is deleted already.")
        token = self._remember(Proposal("delete", watch.spec, watch))
        return Reply(
            f"{title(watch)}\nDelete this watch? You can bring it back later.",
            [[("Delete", f"w:y:{token}"), ("Keep it", f"w:n:{token}")]],
        )

    def _remove(self, watch: Watch, name: str, index: int, revision: int) -> Reply:
        """Remove one word of a list. The place in the list counts only for that revision."""
        if name not in _LISTS:
            return _expired()
        old: tuple[str, ...] = getattr(watch.spec, _LISTS[name])
        if watch.revision != revision or index >= len(old):
            return self._card(watch, "Nothing changed: that button was old.")
        kept = old[:index] + old[index + 1 :]
        return self._submit(watch, edit.rebuilt(watch.spec, **{_LISTS[name]: kept}))

    # --- Screens ------------------------------------------------------------------------------

    def _label(self, watch: Watch) -> str:
        paused = " (paused)" if watch.state is WatchState.PAUSED else ""
        return f"{clip(' '.join(watch.spec.name.split()), 40)}{paused}"

    def _card(self, watch: Watch, note: str = "") -> Reply:
        switches = self._store.global_settings()
        text = cards.card(watch, self._targets, self._store, switches, self._pace, self._deal)
        w, spec = watch.watch_id, watch.spec
        if watch.state is WatchState.DELETED:
            rows: Rows = [[("Bring back", f"w:r:{w}")], [("My watches", "w:l")]]
            return Reply(f"{note}\n\n{text}" if note else text, rows)

        def switch(label: str, name: str, now: bool) -> tuple[str, str]:
            return f"{label}: {on_off(now)}", f"w:s:{w}:{name}:{on_off(not now)}"

        third = [("Condition", f"w:e:{w}:condition"), ("Seller", f"w:e:{w}:stars")]
        if spec.pack_id in self._packs:
            third.append(("Models", f"w:e:{w}:models"))
        paused = watch.state is WatchState.PAUSED
        rows = [
            [
                ("Price", f"w:e:{w}:price"),
                ("Always alert", f"w:e:{w}:max"),
                ("% of usual", f"w:e:{w}:percent"),
            ],
            [
                ("Search", f"w:e:{w}:words"),
                ("Exclude", f"w:e:{w}:exclude"),
                ("Must have", f"w:e:{w}:must"),
            ],
            third,
            [
                switch("Junk", "junk", spec.allow_junk),
                switch("Modded", "modded", spec.allow_modded),
            ],
            [
                switch("Bundles", "bundles", spec.allow_bundles),
                switch("Unsure ones", "check", spec.allow_check_yourself),
            ],
            [("Priority", f"w:e:{w}:priority"), ("Name", f"w:e:{w}:name")],
            [
                ("Resume", f"w:r:{w}") if paused else ("Pause", f"w:p:{w}"),
                ("Delete", f"w:x:{w}"),
                ("My watches", "w:l"),
            ],
        ]
        if self._parser is not None:
            text += "\n\n<i>Or reply to this message with the change.</i>"
        return Reply(f"{note}\n\n{text}" if note else text, rows)

    def _ask(self, watch: Watch, name: str) -> Reply:
        if name == "models":
            return self._models(watch)
        if name not in _QUESTIONS:
            return _expired()
        question, offers = _QUESTIONS[name]
        w = watch.watch_id
        self._asked = _Asked(self._clock.now(), watch_id=w, field=name)
        labels = {
            "price": ("Item price", "Always alert", "Always alert, junk"),
            "max": ("Always alert", "Always alert, junk"),
            "percent": ("Deal line",),
            "words": ("Search",),
            "exclude": ("Not in title",),
            "must": ("Must have",),
            "condition": ("Condition",),
            "stars": ("Seller",),
            "priority": ("Priority",),
            "name": ("Name",),
        }[name]
        facts = cards.facts(watch.spec, self._targets, self._percent)
        now = "\n".join(f"{k}: <b>{facts[k]}</b>" for k in labels)
        if name in ("price", "max"):
            question += f"\n\nJunk units have their own always-alert price: /max {w} 3000 junk"
        if name == "percent":
            question += f" The default is {self._percent}%."
        buttons = [(label, f"w:s:{w}:{name}:{value}") for label, value in offers]
        rows: Rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        if name in _LISTS:
            old: tuple[str, ...] = getattr(watch.spec, _LISTS[name])
            rows += [
                [(f"Remove {clip(x, 40)}", f"w:rm:{w}:{name}:{i}:{watch.revision}")]
                for i, x in enumerate(old)
            ]
        elif name == "words" and watch.spec.pack_id and watch.spec.phrases:
            rows.append([("Use the pack's words", f"w:s:{w}:words:off")])
        rows.append([("Back", f"w:v:{w}")])
        return Reply(f"{title(watch)}\n{now}\n\n{question}", rows)

    def _models(self, watch: Watch, note: str = "") -> Reply:
        pack = self._packs.get(watch.spec.pack_id or "")
        if pack is None:
            return self._card(watch, "Models can only be chosen with a pack.")
        w = watch.watch_id
        rows: Rows = []
        for m in pack.models[:MAX_WATCH_BUTTONS]:
            base = pack.price_model(m.id)
            now = wanted(watch.spec, m.id, base)
            with_base = base != m.id and base in watch.spec.muted_models
            label = f"{'ON' if now else 'off'}: {clip(m.name, 50)}"
            label += " (off with its base model)" if with_base else ""
            rows.append([(label, f"w:m:{w}:{on_off(not now)}:{m.id}")])
        rows.append([("All on", f"w:s:{w}:models:all"), ("Back", f"w:v:{w}")])
        text = f"{title(watch)}\nTap a model to switch its alerts on or off."
        return Reply(f"{note}\n\n{text}" if note else text, rows)

    def _list(self) -> list[Reply]:
        watches = self._shown()
        gone = len(self._store.watches()) - len(watches)
        last: list[tuple[str, str]] = [("Add a watch", "w:am")]
        if gone:
            last.append((f"Deleted ({gone})", "w:d"))
        if not watches:
            return [Reply(f"No watches yet, so nothing is checked.\n\n{HELP}", [last])]
        plan = cards.plan_of(self._targets.demands(), self._pace, self._store.global_settings())
        active = sum(w.state is WatchState.ACTIVE for w in watches)
        head = f"<b>Your watches</b>: {active} active, {len(watches) - active} paused"
        settings = self._store.global_settings()
        if settings.blocked_reason or settings.paused:
            head += "\n<b>Everything is stopped now.</b> /status says why."
        texts = split([head, *(cards.list_block(w, self._targets, plan) for w in watches)])
        buttons = [(self._label(w), f"w:v:{w.watch_id}") for w in watches[:MAX_WATCH_BUTTONS]]
        replies = [Reply(text) for text in texts]
        replies[-1].rows = [*([b] for b in buttons), last]
        return replies

    def _deleted(self) -> Reply:
        gone = [w for w in self._store.watches() if w.state is WatchState.DELETED]
        rows: Rows = [
            [(f"Bring back {self._label(w)}", f"w:r:{w.watch_id}")]
            for w in gone[-MAX_WATCH_BUTTONS:]
        ]
        return Reply("Deleted watches:", [*rows, [("My watches", "w:l")]])

    def _add_menu(self) -> Reply:
        used = {w.spec.pack_id for w in self._shown()}
        rows: Rows = [
            [(clip(p.name, 50), f"w:ap:{p.id}")] for p in self._packs.values() if p.id not in used
        ][:MAX_WATCH_BUTTONS]
        text = (
            "<b>Write what you are looking for</b>, for example\n"
            "<i>wireless headphones under 15000, only black</i>"
        )
        if self._parser is None:
            text = (
                "<b>Send</b> /add <b>and the search words</b>, as sellers write them. "
                "You may end with <i>under 15000</i>. Buttons do the rest."
            )
        if rows:
            text += "\n\nOr take one I already know well:"
        return Reply(text, [*rows, [("My watches", "w:l")]])

    def _status(self, status: StatusProvider) -> Reply:
        settings = self._store.global_settings()
        text = status_text(
            status.status(), settings, self._store.unknown_delivery_alerts(), self._targets
        )
        rows: Rows = [[("My watches", "w:l"), ("Settings", "w:g"), ("Refresh", "w:st")]]
        if settings.paused or settings.blocked_reason is not None:
            rows.insert(0, [("Go on", GO_ON)])
        return Reply(text, rows)

    # --- Settings for all watches ---------------------------------------------------------------

    def _settings(self, note: str = "") -> Reply:
        s = self._store.global_settings()
        plan = cards.plan_of(self._targets.demands(), self._pace, s)
        fastest = self._pace.day_poll_minutes
        minutes = max(s.poll_minutes or 0, fastest)
        night = max(minutes, self._pace.night_poll_minutes)
        lines = [
            "<b>Settings for all watches</b>",
            f"Checks: <b>every {minutes} min</b> (night {night})",
            f"Deal line: <b>{self._percent}% of usual</b>, where a watch has none of its own",
            f"Quiet hours: <b>{quiet(s)}</b>",
            f"Junk: <b>{on_off(s.junk_on)}</b>",
            f"Modded: <b>{on_off(s.modded_on)}</b>",
            f"Everything paused: <b>{'yes' if s.paused else 'no'}</b>",
        ]
        if plan.slowed:
            lines.append(f"{len(plan.slowed)} watches are slower, to stay within the day's limit.")
        lines += [
            "",
            "In quiet hours alerts come without a sound.",
            "Other values: /settings quiet 22-6, /settings poll 45",
        ]
        rows: Rows = [
            [(f"{fastest * n} min", f"w:g:poll:{fastest * n}") for n in (1, 2, 4, 8)],
            [
                ("Quiet 23-7", "w:g:quiet:23-7"),
                ("Quiet 0-8", "w:g:quiet:0-8"),
                ("Never quiet", "w:g:quiet:off"),
            ],
            [
                (f"Junk: {on_off(s.junk_on)}", f"w:g:junk:{on_off(not s.junk_on)}"),
                (f"Modded: {on_off(s.modded_on)}", f"w:g:modded:{on_off(not s.modded_on)}"),
            ],
            [
                ("Go on", GO_ON) if s.paused else ("Pause all", "w:g:paused:on"),
                ("My watches", "w:l"),
            ],
        ]
        text = "\n".join(lines)
        return Reply(f"{note}\n\n{text}" if note else text, rows)

    def _settings_command(self, args: list[str]) -> Reply:
        if not args:
            return self._settings()
        if len(args) != 2 or args[0] not in ("quiet", "poll"):
            raise ValueError("use /settings quiet 23-7, /settings quiet off or /settings poll 30")
        return self._set_global(*args)

    def _set_global(self, name: str, value: str) -> Reply:
        s = self._store.global_settings()
        update: dict[str, object]
        if name in ("junk", "modded", "paused") and value in ("on", "off"):
            key = name if name == "paused" else f"{name}_on"
            back, update = on_off(getattr(s, key)), {key: value == "on"}
        elif name == "quiet":
            back = f"{s.quiet_start_hour_jst}-{s.quiet_end_hour_jst}"
            back = "off" if quiet(s) == "off" else back
            update = _quiet_hours(value)
        elif name == "poll":
            back = str(s.poll_minutes or "off")
            update = {"poll_minutes": self._poll_minutes(value)}
        else:
            raise ValueError("that is not a setting")
        new = s.model_copy(update=update)
        if new == s:
            return self._settings("Nothing changed: it was so already.")
        self._store.save_global_settings(new)
        reply = self._settings("<b>Saved. This is now in force:</b>")
        reply.rows.insert(0, [("Undo", f"w:g:{name}:{back}")])
        return reply

    def _poll_minutes(self, value: str) -> int | None:
        if value in edit.OFF:
            return None
        fastest = self._pace.day_poll_minutes
        if not value.isdecimal() or not fastest <= int(value) <= 1440:
            raise ValueError(f"send minutes from {fastest} to 1440")
        return int(value)


def _quiet_hours(value: str) -> dict[str, object]:
    if value in edit.OFF:
        return {"quiet_start_hour_jst": None, "quiet_end_hour_jst": None}
    found = re.fullmatch(r"([0-9]{1,2})(?::00)?-([0-9]{1,2})(?::00)?", value)
    if found is None or int(found[1]) > 23 or int(found[2]) > 24 or found[1] == found[2]:
        raise ValueError("send hours in Japan time such as 23-7, or off")
    return {"quiet_start_hour_jst": int(found[1]), "quiet_end_hour_jst": int(found[2]) % 24}
