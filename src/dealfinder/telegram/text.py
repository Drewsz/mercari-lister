"""Message texts, as Telegram HTML. Seller text goes through `untrusted` or `untrusted_code`."""

import html
import re
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from contracts.models import (
    Alert,
    AlertTrigger,
    DealDecision,
    DealReason,
    GlobalSettings,
    Heading,
    HealthStatus,
    ItemCondition,
    PriceKind,
    RunState,
    Shipping,
    WatchDay,
    Works,
)
from contracts.rules import JST, no_poll_limit, unit_total_jpy
from contracts.watches import Targets

CAPTION_LIMIT = 1024  # Bot API: "0-1024 characters after entities parsing"
MESSAGE_LIMIT = 4096
MAX_RISKS = 3
MAX_LISTED = 5  # lines of one kind in /status

_JOINER = "\u2060"  # word joiner: invisible, no line break
# Telegram makes links of bare URLs, @names, #tags, /commands and phone numbers by itself.
_LINKABLE = re.compile(r"[@#$/.:+\\。．｡]|\d(?=[\d-])")


def esc(text: str) -> str:
    return html.escape(text)


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def untrusted(text: str, limit: int = 100) -> str:
    """One line that cannot format, link, mention, offer a command or reverse the text around it."""
    visible = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    return esc(_LINKABLE.sub(rf"\g<0>{_JOINER}", clip(" ".join(visible.split()), limit)))


def typed(text: str) -> str:
    """What the owner sent, without the joiners he may have copied from a card."""
    return text.replace(_JOINER, "")


def untrusted_code(text: str, limit: int = 100) -> str:
    """The same as fixed-width text, which marks it as a quotation. No link can be inside."""
    return f"<code>{untrusted(text, limit)}</code>"


def length(message: str) -> int:
    """Length after Telegram has parsed the tags, in UTF-16 units: never less than its count."""
    return len(html.unescape(re.sub(r"<[^>]*>", "", message)).encode("utf-16-le")) // 2


def yen(amount: int) -> str:
    return f"¥{amount:,}"


def duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h" if minutes < 48 * 60 else f"{minutes // (24 * 60)} days"


def split(blocks: Iterable[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Join blocks into as few messages as fit. Nothing is left out: a block too long for one
    message goes out in pieces, as plain text."""
    messages: list[str] = []
    for block in blocks:
        pieces = [block]
        if length(block) > limit:
            text, size = html.unescape(re.sub(r"<[^>]*>", "", block)), limit // 2
            pieces = [esc(text[i : i + size]) for i in range(0, len(text), size)]
        for piece in pieces:
            if messages and length(messages[-1]) + 1 + length(piece) <= limit:
                messages[-1] += "\n" + piece
            else:
                messages.append(piece)
    return messages


# --- Notices ----------------------------------------------------------------------------------

# What may be tapped in a notice. A bare "/pause" may not: it stops everything.
_TAPPABLE = re.compile(r"(https://jp\.mercari\.com/[\w/-]+|(?<!\S)/(?:resume|status|list)\b)")


def notice_text(text: str) -> str:
    """Notices hold names of watches and words from Mercari's pages."""
    lines = []
    for line in text.splitlines():
        parts = _TAPPABLE.split(clip(line, MESSAGE_LIMIT // 2))
        lines.append("".join(p if i % 2 else _plain(p) for i, p in enumerate(parts)))
    return split(lines)[0] if lines else ""


def _plain(text: str) -> str:
    """`untrusted` drops the spaces at the ends."""
    before, after = text[:1].isspace(), text[-1:].isspace()
    inner = untrusted(text, MESSAGE_LIMIT)
    return f"{' ' * before}{inner}{' ' * after}" if inner else " " * before


# --- Alerts -----------------------------------------------------------------------------------

_WORKS = {
    Works.YES: "Works",
    Works.NO: "Does not work",
    Works.UNTESTED: "Untested",
    Works.UNCLEAR: "Unclear if it works",
}
# Risk lines of the pricing package. Those named in neither list are what Claude saw on this very
# unit, and stand between the two.
_WORST = (
    "lot of",
    "seller sells it as junk",
    "listing text tries",
    "possibly fake",
    "cannot tell if genuine",
    "judged genuine, yet",
    "unclear what is being sold",
    "does not work",
    "in the comments:",
    "model not",
    "text says",
    "major damage",
    "unclear if it works",
    "untested",
    "must-haves not",
    "not confirmed:",
)
_MILD = (
    "possibly altered",
    "text mentions",
    "judged un",
    "condition unclear",
    "photos unusable",
    "low confidence",
    "second check failed",
)
_SAID_ABOVE = ("does not work", "untested", "unclear if it works")


def alert_text(alert: Alert, now: datetime) -> str:
    """Fits a photo caption. The first line is all that a locked phone shows. When it is too long,
    risks are left out from the end, and it says how many."""
    risks = _risks(alert)
    for shown in range(min(MAX_RISKS, len(risks)), -1, -1):
        lines = [f"- {untrusted(risk)}" for risk in risks[:shown]]
        if left := len(risks) - shown:
            lines.append(f"+{left} more" if shown else f"{left} risks, see the listing")
        message = "\n".join(
            [
                _offer(alert),
                _unit(alert, now),
                *_marks(alert),
                *lines,
                *_prices(alert),
                untrusted_code(alert.title),
                f"Watch: {untrusted(alert.watch_name, 80)} ({alert.watch_id})",
            ]
        )
        if length(message) <= CAPTION_LIMIT:
            break
    return message


def _estimated(decision: DealDecision) -> bool:
    """Junk valued from the price of working units."""
    usual, worth = decision.usual, _unit_worth(decision)
    return usual is not None and worth is not None and worth != usual.median_jpy


def _unit_worth(decision: DealDecision) -> int | None:
    """Of one unit, without extras. Alerts from before lots have only the one figure."""
    return decision.worth_jpy if decision.unit_worth_jpy is None else decision.unit_worth_jpy


def _offer(alert: Alert) -> str:
    decision = alert.decision
    line = f"{esc(clip(alert.model_name, 40))} {yen(decision.total_jpy)}"
    if decision.units > 1:
        each = unit_total_jpy(decision.total_jpy, decision.units)
        line += f" · lot of {decision.units}, {yen(each)} each"
    below = decision.percent_below
    if below is not None and (below > 0 or DealReason.BELOW_USUAL in decision.reasons):
        line += f" · {below}% under " + ("estimate" if _estimated(decision) else "usual")
    elif decision.owner_max_jpy is not None:
        line += f" · within your max {yen(decision.owner_max_jpy)}"
    return f"<b>{line}</b>"


def _unit(alert: Alert, now: datetime) -> str:
    parts = [_WORKS[alert.works]] if alert.works in _WORKS else []
    if alert.condition is not ItemCondition.UNKNOWN:
        parts.append(f"Mercari grade: {alert.condition.value.replace('_', ' ')}")
    if alert.listed_at is not None:
        parts.append(f"listed {duration(now - alert.listed_at)} ago")
    elif alert.trigger is not AlertTrigger.PRICE_DROP:  # there it is the time of the drop
        parts.append(f"at least {duration(now - alert.event_at)} old")
    return " · ".join(parts) or "Age not known"


def _marks(alert: Alert) -> list[str]:
    unit = alert.decision.classification
    named = [(unit.junk, "JUNK"), (unit.modded, "MODDED"), (unit.unclear, "CHECK YOURSELF")]
    marks = [mark for on, mark in named if on] or [Heading.GOOD.value]
    if alert.decision.units > 1:
        marks.append(f"LOT OF {alert.decision.units}")
    elif unit.bundle:
        marks.append("BUNDLE")
    if alert.late:
        marks.append("LATE, may be gone")
    lines = [f"<b>{' | '.join(marks)}</b>"]
    if not alert.judged:
        lines.append("Photos not checked: text filters only")
    if alert.possible_relist:
        lines.append("Possible relist: same photo as an earlier alert")
    return lines


def _risks(alert: Alert) -> list[str]:
    """The most serious first, without what other lines say already."""

    def rank(risk: str) -> int:
        for i, start in enumerate(_WORST):
            if risk.startswith(start):
                return i
        return len(_WORST) + risk.startswith(_MILD)

    said: tuple[str, ...] = _SAID_ABOVE if alert.works in _WORKS else ()
    if not alert.judged:
        said = (*said, "photos not checked")
    if _estimated(alert.decision):
        said = (*said, "too few junk sales")
    return sorted((r for r in alert.decision.risks if not r.startswith(said)), key=rank)


def _prices(alert: Alert) -> list[str]:
    decision, usual = alert.decision, alert.decision.usual
    if usual is None or usual.median_jpy is None:
        count = usual.sample_count if usual else 0
        lines = [f"Usual price: not enough data ({count} sales)"]
    else:
        what = "Usual junk price" if usual.kind is PriceKind.JUNK else "Usual price"
        if usual.model_id != alert.model_id:
            what += f" of {usual.model_id}"
        if decision.units > 1:
            what += ", one unit"
        elif decision.classification.bundle:
            what += ", product only"
        lines = [f"{what}: {yen(usual.median_jpy)}, from {usual.sample_count} sales"]
        one = _unit_worth(decision)
        if one is not None and _estimated(decision):
            lines = [f"Worth as junk: about {yen(one)}, an estimate from working units", *lines]
        if decision.extras_jpy and decision.worth_jpy is not None:
            lines.append(
                f"Extras add {yen(decision.extras_jpy)}: worth {yen(decision.worth_jpy)} in all"
            )
    if DealReason.BELOW_MAX in decision.reasons and decision.owner_max_jpy is not None:
        lines.append(f"Within your max of {yen(decision.owner_max_jpy)}")
    if alert.trigger is AlertTrigger.PRICE_DROP:
        lines.append("The price was lowered")
    elif alert.trigger is AlertTrigger.RELIST_CHEAPER:
        lines.append("Listed again, cheaper than before")
    added = decision.total_jpy - alert.price_jpy
    if alert.shipping is Shipping.SELLER_PAYS:
        lines.append("Shipping included")
    elif alert.shipping is Shipping.BUYER_PAYS:
        lines.append(f"{yen(alert.price_jpy)} + about {yen(added)} shipping")
    else:
        lines.append(f"{yen(alert.price_jpy)} + {yen(added)}, shipping not stated")
    return lines


# --- /status ----------------------------------------------------------------------------------


def status_text(
    health: HealthStatus, settings: GlobalSettings, unknown: list[Alert], targets: Targets
) -> str:
    blocks = [_working(health, settings, targets), _today(health)]
    problems = [
        f"- NOT WORKING: {_named(targets, watch_id)}: {esc(clip(problem, 100))}"
        for watch_id, problem in targets.problems().items()
    ]
    if health.undelivered_alerts:
        problems.append(f"Alerts waiting to be sent: {health.undelivered_alerts}")
    if health.unknown_delivery_alerts:
        problems.append(f"May not have arrived: {health.unknown_delivery_alerts}")
    for alert in unknown[-MAX_LISTED:]:
        what = f"{esc(clip(alert.model_name, 80))}, {yen(alert.decision.total_jpy)}"
        problems.append(f'- <a href="{esc(alert.url)}">{what}</a>')
    spend = health.spend
    claude = "Claude is working"
    if health.text_only_reason:
        claude = f"Claude is off, text filters only: {untrusted(health.text_only_reason, 200)}"
    today, cap = spend.running_today_micro_usd / 1e6, spend.running_cap_micro_usd / 1e6
    small = [
        claude,
        f"{health.requests_today:,} of {health.requests_cap:,} requests, "
        f"${today:.2f} of ${cap:.2f} today",
    ]
    return "\n\n".join("\n".join(b) for b in (*blocks, problems, small) if b)


def _named(targets: Targets, watch_id: str) -> str:
    watch = targets.watch(watch_id)
    return f"{untrusted(watch.spec.name, 40)} ({watch_id})" if watch else watch_id


def _working(health: HealthStatus, settings: GlobalSettings, targets: Targets) -> list[str]:
    if health.state is RunState.BLOCKED:
        lines = ["<b>Stopped: Mercari blocked the app.</b>"]
        if reason := settings.blocked_reason or health.blocked_reason:
            lines.append(f"Reason: {untrusted(reason, 300)}")
        return [*lines, "Look at Mercari in your own browser, then send /resume"]
    if health.state is RunState.PAUSED:
        return ["<b>Paused by you.</b> Nothing is checked. /resume goes on."]
    if health.state is RunState.IDLE:
        return ["<b>Nothing to do:</b> no active watch. /add one, or resume one in /list"]
    if health.requests_today >= health.requests_cap:
        return ["<b>Done for today:</b> the day's requests are used up. Goes on at 00:00 JST."]
    count = f"{health.active_watches} active watch{'es' * (health.active_watches != 1)}"
    poll = health.last_successful_poll_at
    if poll is None:
        return [f"<b>Starting.</b> No check done yet, {count}."]
    ago = health.now - poll
    paces = health.poll_plan.paces
    # The slowest pace, at night: never call it broken when it only waits for its turn.
    if paces and ago > no_poll_limit(timedelta(minutes=min(p.night_minutes for p in paces))):
        return [f"<b>Not working now.</b> Mercari was last checked {duration(ago)} ago."]
    return [f"<b>Working.</b> Last check {duration(ago)} ago, {count}."]


def _today(health: HealthStatus) -> list[str]:
    day = health.today

    def counts(parts: list[tuple[int, str]]) -> str:
        return ", ".join(f"{n} {what}{'s' * (what == 'alert' and n != 1)}" for n, what in parts)

    def outcomes(watches: Sequence[WatchDay]) -> list[tuple[int, str]]:
        parts = [
            (sum(w.not_wanted for w in watches), "not the product"),
            (sum(w.too_dear for w in watches), "too dear"),
            (sum(w.no_price for w in watches), "without a usual price"),
        ]
        return [part for part in parts if part[0]]

    opened = (sum(w.opened for w in day.watches), "opened")
    alerts = (sum(w.alerts for w in day.watches), "alert")
    lines = [f"<b>Today:</b> {counts([opened, *outcomes(day.watches), alerts])}"]
    for w in sorted(day.watches, key=lambda w: (-w.alerts, -w.opened)):
        rest = [part for part in ((w.alerts, "alert"), (w.waiting, "waiting")) if part[0]]
        if w.opened or rest:
            parts = counts([(w.opened, "opened"), *outcomes([w]), *rest])
            lines.append(f"- {untrusted(w.name, 40)}: {parts}")
    if day.nearest:
        lines += ["", "<b>Nearest misses</b>"]
    for miss in day.nearest:
        what = f"{esc(clip(miss.model_name, 60))} {yen(miss.total_jpy)}"
        lines.append(f'- <a href="{esc(miss.url)}">{what}</a>, alerts at {yen(miss.alert_at_jpy)}')
    if day.stops:
        lines += ["", "<b>Stops</b>"]
    for stop in day.stops:
        if stop.end is None:
            lines.append(f"- since {_hour(stop.start)}: {untrusted(stop.reason, 200)}")
        else:
            lasted = duration(stop.end - stop.start)
            when = f"{_hour(stop.start)} to {_hour(stop.end)} ({lasted})"
            lines.append(f"- {when}: {untrusted(stop.reason, 200)}")
    return lines


def _hour(at: datetime) -> str:
    return f"{at.astimezone(JST):%H:%M}"


def quiet(settings: GlobalSettings) -> str:
    start, end = settings.quiet_start_hour_jst, settings.quiet_end_hour_jst
    if start is None or end is None or start == end:
        return "off"
    return f"{start}:00 to {end}:00 JST"
