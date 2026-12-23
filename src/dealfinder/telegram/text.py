"""Message texts, as Telegram HTML. Seller text goes through `untrusted` or `untrusted_code`."""

import html
import re
import unicodedata
from collections.abc import Iterable
from datetime import datetime, timedelta

from contracts.models import (
    Alert,
    AlertTrigger,
    DealReason,
    GlobalSettings,
    Heading,
    HealthStatus,
    PriceKind,
    RunState,
    Shipping,
)
from contracts.rules import JST
from contracts.wiring import Packs

CAPTION_LIMIT = 1024  # Bot API: "0-1024 characters after entities parsing"
MESSAGE_LIMIT = 4096
MAX_RISKS = 6
MAX_UNKNOWN = 5  # alerts of unknown delivery listed in /status, the newest

_JOINER = "\u2060"  # word joiner: invisible, no line break
# Telegram makes links of bare URLs, @names, #tags, /commands and phone numbers by itself.
_LINKABLE = re.compile(r"[@#$/.:+\\]|\d(?=[\d-])")


def esc(text: str) -> str:
    return html.escape(text)


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def untrusted(text: str, limit: int = 100) -> str:
    """One line that cannot format, link, mention, offer a command or reverse the text around it."""
    visible = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in text)
    return esc(_LINKABLE.sub(rf"\g<0>{_JOINER}", clip(" ".join(visible.split()), limit)))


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


def jst(at: datetime) -> str:
    return f"{at.astimezone(JST):%d %b %H:%M} JST"


def split(blocks: Iterable[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Join blocks into as few messages as fit."""
    messages: list[str] = []
    for block in blocks:
        if messages and length(messages[-1]) + 1 + length(block) <= limit:
            messages[-1] += "\n" + block
        else:
            messages.append(block)
    return messages


# --- Alerts -----------------------------------------------------------------------------------


def alert_text(alert: Alert, packs: Packs, now: datetime) -> str:
    """Fits a photo caption. When it is too long, risks are left out from the end, and it says
    so; marks, prices and link always stay."""
    risks = [f"- {untrusted(risk)}" for risk in alert.decision.risks]
    for shown in range(min(MAX_RISKS, len(risks)), -1, -1):
        lines = risks[:shown]
        if left := len(risks) - shown:
            lines.append(f"- and {left} more")
        message = "\n".join(
            [
                *_marks(alert, now),
                *_prices(alert, packs),
                *(["<b>Risks</b>", *lines] if lines else []),
                untrusted_code(alert.title),
                f'<a href="{esc(alert.url)}">Open listing</a>',
            ]
        )
        if length(message) <= CAPTION_LIMIT:
            break
    return message


def _marks(alert: Alert, now: datetime) -> list[str]:
    unit = alert.decision.classification
    marks = []
    if unit.junk:
        marks.append("JUNK")
    if unit.modded:
        # Says which kind, so that custom firmware is not taken for a reshell.
        marks.append(f"MODDED ({' + '.join(kind.value for kind in unit.mod_kinds)})")
    if unit.unclear:
        marks.append("CHECK YOURSELF")
    if not marks:
        marks.append(Heading.GOOD.value)
    if unit.bundle:
        marks.append("BUNDLE")
    if alert.late:
        marks.append("LATE")
    lines = [f"<b>{' | '.join(marks)}</b>"]
    if alert.late:
        lines.append(f"Late: {duration(now - alert.event_at)} old, may be gone")
    if not alert.judged:
        lines.append("Photos not checked: text filters only")
    return lines


def _prices(alert: Alert, packs: Packs) -> list[str]:
    decision = alert.decision
    total = f"<b>{yen(decision.total_jpy)}</b> total"
    added = decision.total_jpy - alert.price_jpy
    if alert.shipping is Shipping.SELLER_PAYS:
        total += ", shipping included"
    elif alert.shipping is Shipping.BUYER_PAYS:
        total += f" ({yen(alert.price_jpy)} + about {yen(added)} shipping)"
    else:
        total += f" ({yen(alert.price_jpy)} + {yen(added)}, shipping not stated)"
    lines = [f"<b>{esc(clip(alert.model_name, 80))}</b> ({alert.model_id})", total]

    usual = decision.usual
    if usual is None or usual.median_jpy is None:
        count = usual.sample_count if usual else 0
        lines.append(f"Usual price: not enough data ({count} sales)")
    else:
        what = "Usual junk price" if usual.kind is PriceKind.JUNK else "Usual price"
        if usual.model_id != alert.model_id:
            what += f" of {usual.model_id}"
        if decision.classification.bundle:
            what += ", console only"
        lines.append(f"{what}: {yen(usual.median_jpy)}, from {usual.sample_count} sales")
        if decision.percent_below is not None:
            below = decision.percent_below
            lines.append(f"<b>{abs(below)}% {'below' if below >= 0 else 'above'} usual</b>")
    if DealReason.BELOW_MAX in decision.reasons and decision.owner_max_jpy is not None:
        lines.append(f"Within your max of {yen(decision.owner_max_jpy)}")
    if alert.trigger is AlertTrigger.PRICE_DROP:
        lines.append("The price was lowered")
    elif alert.trigger is AlertTrigger.RELIST_CHEAPER:
        lines.append("Listed again, cheaper than before")
    return lines


# --- /status ----------------------------------------------------------------------------------


def status_text(health: HealthStatus, settings: GlobalSettings, unknown: list[Alert]) -> str:
    state = {
        RunState.RUNNING: "Running",
        RunState.PAUSED: "PAUSED. /pause off resumes",
        RunState.BLOCKED: "BLOCKED by Mercari. /pause off clears it",
    }[health.state]
    lines = [f"<b>{state}</b>"]
    if settings.blocked_reason:
        lines.append(f"Reason: {untrusted(settings.blocked_reason, 300)}")
    poll = health.last_successful_poll_at
    lines.append(
        f"Last good poll: {duration(health.now - poll)} ago" if poll else "No good poll yet"
    )
    if health.last_gap_from and health.last_gap_to:
        lines.append(f"Last gap: {jst(health.last_gap_from)} to {jst(health.last_gap_to)}")
    spend = health.spend
    if health.text_only_reason:
        ai = f"off, text filters only ({untrusted(health.text_only_reason, 200)})"
    else:
        ai = "on"
    today, cap = spend.running_today_micro_usd / 1e6, spend.running_cap_micro_usd / 1e6
    lines += [
        f"Up since: {jst(health.started_at)}",
        f"Mercari requests today: {health.requests_today:,} of {health.requests_cap:,}",
        f"AI: {ai}",
        f"AI cost today: ${today:.2f} of ${cap:.2f}",
        f"Waiting for a price drop: {health.watch_count}",
        f"Late alerts in 24 h: {health.late_alerts_24h}",
        f"Alerts waiting to be sent: {health.undelivered_alerts}",
        f"Alerts that may not have arrived: {health.unknown_delivery_alerts}",
    ]
    for alert in unknown[-MAX_UNKNOWN:]:
        name = esc(clip(alert.model_name, 80))
        lines.append(f'- <a href="{esc(alert.url)}">{name}, {yen(alert.decision.total_jpy)}</a>')
    junk, modded = ("on" if on else "off" for on in (settings.junk_on, settings.modded_on))
    lines.append(f"Junk alerts {junk}, modded alerts {modded}")
    return "\n".join(lines)
