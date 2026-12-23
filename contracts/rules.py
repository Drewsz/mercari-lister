"""Small pure rules that more than one package needs. Import these; do not write them again."""

from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from contracts.config import AIPrice, DealConfig, PaceConfig
from contracts.models import AIUsage, ListingSummary, Shipping

JST = ZoneInfo("Asia/Tokyo")


def total_price_jpy(listing: ListingSummary, deal: DealConfig) -> int:
    """Price with shipping. 着払い and unknown shipping add the fixed ¥1,000."""
    if listing.shipping is Shipping.SELLER_PAYS:
        return listing.price_jpy
    return listing.price_jpy + deal.buyer_pays_shipping_jpy


def is_below_usual(total_jpy: int, usual_jpy: int, deal: DealConfig) -> bool:
    """Exactly 70% counts as a deal."""
    return total_jpy * 100 <= usual_jpy * deal.max_percent_of_usual


def percent_below(total_jpy: int, usual_jpy: int) -> int:
    """30 = 30% below usual, rounded down (so never overstated); negative = above usual."""
    return (usual_jpy - total_jpy) * 100 // usual_jpy


def fell_enough(new_total_jpy: int, alerted_total_jpy: int, deal: DealConfig) -> bool:
    """The re-alert rule for relists: exactly 10% lower counts."""
    return new_total_jpy * 100 <= alerted_total_jpy * (100 - deal.realert_drop_percent)


def jst_day(at: datetime) -> date:
    return at.astimezone(JST).date()


def poll_interval(at: datetime, pace: PaceConfig) -> timedelta:
    """10 minutes from 02:00 up to but not including 06:00 JST, otherwise 5."""
    night = pace.night_start_hour_jst <= at.astimezone(JST).hour < pace.night_end_hour_jst
    return timedelta(minutes=pace.night_poll_minutes if night else pace.day_poll_minutes)


def is_late(event_at: datetime, now: datetime, pace: PaceConfig) -> bool:
    """Older than 30 minutes. `event_at` is AlertDraft.event_at."""
    return now - event_at > timedelta(minutes=pace.late_after_minutes)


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
