"""Small pure rules that more than one package needs. Import these; do not write them again."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from contracts.config import AIPrice, DealConfig, PaceConfig
from contracts.models import (
    AIUsage,
    Classification,
    GlobalSettings,
    Heading,
    JudgeVerdict,
    ListingSummary,
    MustHaves,
    PollPlan,
    Priority,
    Shipping,
    WatchPace,
    WatchRules,
)

JST = ZoneInfo("Asia/Tokyo")


def total_price_jpy(listing: ListingSummary, deal: DealConfig) -> int:
    """Price with shipping. 着払い and unknown shipping add the fixed ¥1,000."""
    if listing.shipping is Shipping.SELLER_PAYS:
        return listing.price_jpy
    return listing.price_jpy + deal.buyer_pays_shipping_jpy


def sold_total_jpy(listing: ListingSummary, deal: DealConfig) -> int:
    """The same for a sold sample, but unknown shipping adds nothing. A sold page never shows
    shipping and sellers nearly always include it; adding it would raise every usual price."""
    if listing.shipping is Shipping.UNKNOWN:
        return listing.price_jpy
    return total_price_jpy(listing, deal)


JUNK_PERCENT = 70  # junk sells for about this much of a working unit (measured on 12 models)
# A listing with a working extra (packs.Extra) is worth this much of the extra's usual price more.
# Half, because inside a set it sells for less than alone, and nobody has tested it for us.
EXTRA_PERCENT = 50


def unit_total_jpy(total_jpy: int, units: int) -> int:
    """What one unit of a lot costs, rounded up."""
    return -(-total_jpy // max(units, 1))


def is_below_usual(
    total_jpy: int, usual_jpy: int, deal: DealConfig, percent: int | None = None
) -> bool:
    """Exactly 70% counts as a deal. `percent` is WatchRules.percent_of_usual."""
    return total_jpy * 100 <= usual_jpy * (percent or deal.max_percent_of_usual)


def owner_max_jpy(rules: WatchRules, price_model: str, *, junk: bool) -> int | None:
    """The max price that applies: the one set for the model, else the watch's."""
    for limit in rules.model_limits:
        own = limit.max_junk_total_jpy if junk else limit.max_total_jpy
        if limit.model_id == price_model and own is not None:
            return own
    return rules.max_junk_total_jpy if junk else rules.max_total_jpy


def excluded_by(
    unit: Classification, verdict: JudgeVerdict | None, rules: WatchRules, switches: GlobalSettings
) -> str | None:
    """Why the owner's settings rule this unit out, or None. A reason means SWITCHED_OFF."""
    if rules.models and unit.model_id is not None and unit.model_id not in rules.models:
        return "not one of the chosen models"
    if unit.junk and not (rules.allow_junk and switches.junk_on):
        return "junk is off"
    if unit.modded and not (rules.allow_modded and switches.modded_on):
        return "modded is off"
    if unit.bundle and not rules.allow_bundles:
        return "bundles are off"
    if rules.must_have and verdict is not None and verdict.must_haves is MustHaves.NOT_MET:
        return "must-have missing: " + ", ".join(verdict.unmet or rules.must_have)
    if unit.heading is Heading.CHECK_YOURSELF and not rules.allow_check_yourself:
        return "check yourself is off"
    return None


def percent_below(total_jpy: int, usual_jpy: int) -> int:
    """30 = 30% below usual, rounded down (so never overstated); negative = above usual."""
    return (usual_jpy - total_jpy) * 100 // usual_jpy


def fell_enough(new_total_jpy: int, alerted_total_jpy: int, deal: DealConfig) -> bool:
    """The re-alert rule for relists: exactly 10% lower counts."""
    return new_total_jpy * 100 <= alerted_total_jpy * (100 - deal.realert_drop_percent)


def jst_day(at: datetime) -> date:
    return at.astimezone(JST).date()


WEIGHTS = {Priority.HIGH: 3, Priority.NORMAL: 2, Priority.LOW: 1}
# How many times slower than the owner's pace (high, normal, low) polls, tried in this order.
_SLOWDOWNS = (
    (1, 1, 1),
    (1, 1, 2),
    (1, 2, 2),
    (1, 2, 4),
    (2, 2, 4),
    (2, 4, 4),
    (2, 4, 8),
    (4, 4, 8),
)


@dataclass(frozen=True)
class Demand:
    """What one active watch asks for."""

    watch_id: str
    priority: Priority
    searches: int


def poll_plan(
    demands: Sequence[Demand], pace: PaceConfig, poll_minutes: int | None = None
) -> PollPlan:
    """Everyone at the owner's pace while the day's search pages suffice; then LOW watches slow
    down first and HIGH ones last. `poll_minutes` = GlobalSettings.poll_minutes. Work it out
    before and after a change and show the owner the difference before he confirms."""
    day = max(poll_minutes or 0, pace.day_poll_minutes)
    night = max(day, pace.night_poll_minutes)
    night_minutes = max(0, pace.night_end_hour_jst - pace.night_start_hour_jst) * 60
    per_search = (1440 - night_minutes) / day + night_minutes / night
    order = (Priority.HIGH, Priority.NORMAL, Priority.LOW)
    for slowdown in _SLOWDOWNS:
        times = dict(zip(order, slowdown, strict=True))
        pages = sum(d.searches * per_search / times[d.priority] for d in demands)
        if pages <= pace.search_pages_per_day:
            break
    return PollPlan(
        paces=tuple(
            WatchPace(
                watch_id=d.watch_id,
                searches=d.searches,
                day_minutes=day * times[d.priority],
                night_minutes=night * times[d.priority],
            )
            for d in demands
        ),
        pages_per_day=round(pages),
        slowed=tuple(d.watch_id for d in demands if times[d.priority] > 1),
    )


def poll_interval(at: datetime, pace: PaceConfig, watch: WatchPace) -> timedelta:
    """The night pace runs from 02:00 up to but not including 06:00 JST."""
    night = pace.night_start_hour_jst <= at.astimezone(JST).hour < pace.night_end_hour_jst
    return timedelta(minutes=watch.night_minutes if night else watch.day_minutes)


def late_after(interval: timedelta, pace: PaceConfig) -> timedelta:
    """An alert older than this is "late": 30 minutes when polling every 15."""
    return interval + timedelta(minutes=pace.late_margin_minutes)


def is_late(event_at: datetime, now: datetime, allowed: timedelta) -> bool:
    """`event_at` is AlertDraft.event_at, `allowed` is late_after(the watch's interval)."""
    return now - event_at > allowed


def catch_up_after(interval: timedelta) -> timedelta:
    """If the last good poll of a search is longer ago, read on past page 1 until a listing is
    known (at most catch_up_max_pages)."""
    return interval * 1.5


def no_poll_limit(interval: timedelta) -> timedelta:
    """Warn the owner when no poll has worked for this long: two polls missed. `interval` is the
    shortest among the active watches."""
    return interval * 2 + timedelta(minutes=5)


def share_of(watch_id: str, demands: Sequence[Demand], per_day: int) -> int:
    """This watch's part of a daily amount, by priority. At least 1."""
    total = sum(WEIGHTS[d.priority] for d in demands)
    mine = next((WEIGHTS[d.priority] for d in demands if d.watch_id == watch_id), 0)
    return max(1, per_day * mine // total) if total else 0


def may_spend(at: datetime, used: int, used_by_all: int, share: int, per_day: int) -> bool:
    """Whether a watch may have one more second read (second_reads_per_day). It is sure of its
    share; beyond that it may use what others have left over up to this time of the JST day. So
    one broad watch cannot starve the rest."""
    if used < share:
        return True
    local = at.astimezone(JST)
    return used_by_all * 1440 < per_day * (local.hour * 60 + local.minute)


def is_quiet(at: datetime, settings: GlobalSettings) -> bool:
    """Quiet hours may run over midnight (23 to 7)."""
    start, end = settings.quiet_start_hour_jst, settings.quiet_end_hour_jst
    if start is None or end is None or start == end:
        return False
    hour = at.astimezone(JST).hour
    return start <= hour < end if start < end else hour >= start or hour < end


def cost_micro_usd(usage: AIUsage, price: AIPrice) -> int:
    """Rounded up. Tokens times dollars-per-million-tokens is micro-dollars."""
    cost = (
        usage.input_tokens * price.input_usd_per_mtok
        + usage.output_tokens * price.output_usd_per_mtok
        # Cache reads are counted at the full input price: never less than the real bill.
        + usage.cache_read_tokens * price.input_usd_per_mtok
        # Cache writes cost up to twice the input price.
        + usage.cache_write_tokens * price.input_usd_per_mtok * 2
    )
    return int(Decimal(cost).to_integral_value(rounding=ROUND_CEILING))
