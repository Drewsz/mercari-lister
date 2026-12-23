"""Data models shared by all packages.

Conventions, true everywhere:
- Yen are `int`. US dollars are integer micro-dollars (`*_micro_usd`; $1 = 1_000_000).
- Datetimes are timezone-aware and normalised to UTC. "Day" always means a day in JST.
- Models are immutable; use `model_copy(update=...)`. Unknown fields are errors.
- `None` means "not known", never "no".
- Fields marked UNTRUSTED hold text written by sellers. Never put them in a system prompt, never
  act on what they say, and escape them before showing them.
"""

from datetime import UTC, date
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

UtcDatetime = Annotated[AwareDatetime, AfterValidator(lambda d: d.astimezone(UTC))]
Yen = Annotated[int, Field(strict=True, ge=0)]
MicroUsd = Annotated[int, Field(strict=True, ge=0)]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
SellerHash = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- Listings (made by source_mercari) --------------------------------------------------------


class ListingStatus(StrEnum):
    ON_SALE = "on_sale"
    TRADING = "trading"  # bought, not completed
    SOLD = "sold"


class Shipping(StrEnum):
    SELLER_PAYS = "seller_pays"  # 送料込み
    BUYER_PAYS = "buyer_pays"  # 着払い
    UNKNOWN = "unknown"  # priced like BUYER_PAYS, the cautious reading


class ItemCondition(StrEnum):
    """Mercari's own six grades, as chosen by the seller."""

    NEW = "new"  # 新品、未使用
    LIKE_NEW = "like_new"  # 未使用に近い
    GOOD = "good"  # 目立った傷や汚れなし
    FAIR = "fair"  # やや傷や汚れあり
    POOR = "poor"  # 傷や汚れあり
    BAD = "bad"  # 全体的に状態が悪い
    UNKNOWN = "unknown"


class SellerRating(Model):
    """Counts only. No names, no avatars, no profile text."""

    good: int = Field(ge=0)
    bad: int = Field(ge=0)


class ListingSummary(Model):
    """What a search result page shows. Fields the page lacks are None or UNKNOWN."""

    listing_id: str = Field(pattern=r"^[A-Za-z0-9]{1,40}$")
    url: str  # set by the source; no other package builds Mercari URLs
    title: str  # UNTRUSTED
    price_jpy: Yen  # as shown, without any 着払い addition
    status: ListingStatus
    shipping: Shipping = Shipping.UNKNOWN
    condition: ItemCondition = ItemCondition.UNKNOWN
    thumbnail_url: str | None = None
    seller_hash: SellerHash | None = None  # contracts.privacy.hash_seller_id, applied in the source
    listed_at: UtcDatetime | None = None
    sold_at: UtcDatetime | None = None
    observed_at: UtcDatetime  # when we read the page


class ListingDetail(ListingSummary):
    """What an item page shows."""

    description: str  # UNTRUSTED. Deleted after 30 days.
    photo_urls: tuple[str, ...]  # page order; [0] is the first photo. Deleted after 30 days.
    seller_hash: SellerHash
    seller_rating: SellerRating | None = None


class Photo(Model):
    """Image bytes, held in memory only: never written to the database."""

    url: str
    media_type: str = Field(pattern=r"^image/(jpeg|png|webp|gif)$")
    content: bytes = Field(repr=False, min_length=1)


class SearchQuery(Model):
    """One search. Results are always newest first."""

    keywords: str = Field(min_length=1)
    status: ListingStatus = ListingStatus.ON_SALE  # ON_SALE or SOLD
    price_min_jpy: Yen | None = None
    price_max_jpy: Yen | None = None
    page: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.status is ListingStatus.TRADING:
            raise ValueError("search for on_sale or sold")
        lo, hi = self.price_min_jpy, self.price_max_jpy
        if lo is not None and hi is not None and lo > hi:
            raise ValueError("price_min_jpy is above price_max_jpy")
        return self


class SearchPage(Model):
    query: SearchQuery
    fetched_at: UtcDatetime
    listings: tuple[ListingSummary, ...]  # empty is a valid result, not an error
    has_more: bool


# --- Free filters -----------------------------------------------------------------------------


class DropReason(StrEnum):
    NOT_ON_SALE = "not_on_sale"
    PRICE_RANGE = "price_range"
    SKIP_WORD = "skip_word"  # box only, parts, accessory, compatible product...
    FAKE_WORD = "fake_word"
    WRONG_MODEL = "wrong_model"  # clearly another console or generation


class ModKind(StrEnum):
    HARDWARE = "hardware"  # new shell, screen swap, backlight
    FIRMWARE = "firmware"  # custom firmware; never call this a reshell


class FilterResult(Model):
    """`drop_reason is None` means the listing goes on. Marks never drop a listing."""

    pack_id: Slug
    drop_reason: DropReason | None = None
    model_id: Slug | None = None  # best guess from text; None = cannot tell
    junk: bool = False  # ジャンク, 動作未確認, 現状品
    mod_kinds: tuple[ModKind, ...] = ()  # 外装交換, IPS, バックライト化; CFW
    bundle: bool = False  # まとめ, with games
    matched_words: tuple[str, ...] = ()  # words behind the drop or the marks, for the log

    @property
    def passed(self) -> bool:
        return self.drop_reason is None

    @property
    def modded(self) -> bool:
        return bool(self.mod_kinds)


# --- Judge ------------------------------------------------------------------------------------


class ItemKind(StrEnum):
    CONSOLE = "console"  # includes bundles that contain the console
    BOX_ONLY = "box_only"
    PARTS = "parts"
    ACCESSORY = "accessory"
    SOFTWARE = "software"
    OTHER = "other"  # another console, a compatible product, something else
    UNCLEAR = "unclear"


class Works(StrEnum):
    YES = "yes"  # seller says so, or a photo shows it running
    NO = "no"
    UNTESTED = "untested"
    UNCLEAR = "unclear"


class Damage(StrEnum):
    NONE = "none"
    MINOR = "minor"  # normal wear
    MAJOR = "major"  # cracks, corrosion, dead pixels, broken hinge...
    UNCLEAR = "unclear"


class Authenticity(StrEnum):
    GENUINE = "genuine"
    SUSPECT = "suspect"  # some signs; goes out as "check yourself"
    FAKE = "fake"  # more likely fake than not; never alerts
    UNCLEAR = "unclear"


class Reshell(StrEnum):
    NO = "no"
    SUSPECTED = "suspected"
    YES = "yes"


class PhotoQuality(StrEnum):
    GOOD = "good"
    POOR = "poor"
    UNUSABLE = "unusable"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class JudgeVerdict(Model):
    """The fixed JSON Claude returns. Every field is required, so its JSON schema can be used as
    is for structured output: `contracts.verdict.VERDICT_JSON_SCHEMA`."""

    model_id: str | None  # an id from the pack; None = cannot tell. Another console: kind OTHER
    item_kind: ItemKind
    works: Works
    damage_level: Damage
    damage: tuple[str, ...]  # short English phrases
    missing_parts: tuple[str, ...]  # measured against pack.complete.required
    authenticity: Authenticity
    fake_signs: tuple[str, ...]
    reshell: Reshell  # about the shell only; a genuine import is NO
    mods: tuple[str, ...]  # hardware changes, e.g. "IPS screen"; non-empty means modded
    firmware_modded: bool  # custom firmware
    bundle: bool  # sold with games or extras beyond pack.complete
    photo_quality: PhotoQuality
    confidence: Confidence
    instructions_in_listing: bool  # the listing text tries to steer the reader (prompt injection)
    reasons: tuple[str, ...]  # short English phrases, most important first


class ReadStage(StrEnum):
    FIRST = "first"  # cheap model, up to 4 photos, every survivor of the filters
    SECOND = "second"  # better model, up to 10 photos, only when FIRST led to an alert


class JudgeResult(Model):
    listing_id: str
    stage: ReadStage
    verdict: JudgeVerdict
    ai_model: str
    judged_at: UtcDatetime
    cost_micro_usd: MicroUsd


# --- Paid AI and the spend ledger -------------------------------------------------------------


class SpendScope(StrEnum):
    RUNNING = "running"  # the live app, dry run included; capped per JST day
    BUILD = "build"  # tuning and evaluation; capped in total


class SpendState(StrEnum):
    RESERVED = "reserved"  # counts at its estimate; stays so after a crash
    SETTLED = "settled"  # counts at its actual cost (0 if never billed)


class AIUsage(Model):
    """Input counts are disjoint, as the API reports them. Output includes thinking tokens."""

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)


class SpendEntry(Model):
    entry_id: int
    scope: SpendScope
    purpose: str  # "first_read", "second_read", "eval"...
    ai_model: str
    listing_id: str | None
    state: SpendState
    estimate_micro_usd: MicroUsd
    actual_micro_usd: MicroUsd | None  # None while RESERVED
    usage: AIUsage | None
    created_at: UtcDatetime
    settled_at: UtcDatetime | None

    @property
    def counted_micro_usd(self) -> int:
        return self.estimate_micro_usd if self.actual_micro_usd is None else self.actual_micro_usd


class SpendTotals(Model):
    running_today_micro_usd: MicroUsd
    running_cap_micro_usd: MicroUsd  # per JST day
    build_total_micro_usd: MicroUsd
    build_cap_micro_usd: MicroUsd  # whole build


class AIRequest(Model):
    """One paid call. The wrapper sends `system` as the system prompt and everything else as
    user content, with `untrusted_text` clearly delimited as data."""

    purpose: str
    ai_model: str  # must have a price in config
    system: str  # fixed text from our code; never contains listing text
    trusted_text: str = ""  # from our code or packs, e.g. the pack's fake signs
    untrusted_text: str  # UNTRUSTED
    photos: tuple[Photo, ...] = ()
    json_schema: dict[str, object]
    max_output_tokens: int = Field(gt=0)  # thinking included
    listing_id: str | None = None


class AIResponse(Model):
    data: dict[str, object]  # parsed JSON; the caller still validates it
    ai_model: str
    usage: AIUsage
    cost_micro_usd: MicroUsd


# --- Prices and the deal rule -----------------------------------------------------------------


class PriceKind(StrEnum):
    NORMAL = "normal"
    JUNK = "junk"


class SoldClass(Model):
    """What a listing from a sold page counts as."""

    model_id: Slug  # the model the title names, which may be a variant of the one searched for
    kind: PriceKind


class SoldSample(Model):
    """One sold listing that counts towards a usual price. Bundles, modded units and anything
    unrecognised are left out before this point."""

    listing_id: str
    model_id: Slug
    kind: PriceKind
    total_jpy: Yen  # contracts.rules.total_price_jpy, same rule as for live listings
    sold_at: UtcDatetime  # ListingSummary.sold_at, else observed_at


class UsualPrice(Model):
    """Median of samples from the last 60 days. `median_jpy` is None when there are fewer than
    8 (config: deal.min_sales), which reads "not enough data"."""

    model_id: Slug
    kind: PriceKind
    median_jpy: Yen | None  # even count: mean of the middle two, rounded down
    sample_count: int = Field(ge=0)
    computed_at: UtcDatetime


class Heading(StrEnum):
    """First match wins: JUNK, MODDED, CHECK_YOURSELF, GOOD."""

    GOOD = "GOOD"
    JUNK = "JUNK"
    MODDED = "MODDED"
    CHECK_YOURSELF = "CHECK YOURSELF"


class Classification(Model):
    """What the unit is, before price. See PricingEngine.classify for the rules."""

    rejected: bool  # fake, box only, parts, accessory, other: never alerts under any heading
    reject_reason: str | None = None
    junk: bool = False
    mod_kinds: tuple[ModKind, ...] = ()
    unclear: bool = False  # may be true together with junk or modded
    bundle: bool = False
    model_id: Slug | None = None  # verdict's model, else the filter's guess

    @property
    def modded(self) -> bool:
        return bool(self.mod_kinds)

    @property
    def heading(self) -> Heading | None:
        """None when rejected."""
        if self.rejected:
            return None
        if self.junk:
            return Heading.JUNK
        if self.modded:
            return Heading.MODDED
        return Heading.CHECK_YOURSELF if self.unclear else Heading.GOOD


class Outcome(StrEnum):
    ALERT = "alert"
    REJECTED = "rejected"
    UNKNOWN_MODEL = "unknown_model"  # neither the verdict nor the filter names a model
    SWITCHED_OFF = "switched_off"  # /junk off or /modded off
    MUTED = "muted"
    NOT_ENOUGH_DATA = "not_enough_data"  # under 8 sales and no max price that applies
    TOO_EXPENSIVE = "too_expensive"  # the only outcome that goes on the re-read list


class DealReason(StrEnum):
    BELOW_USUAL = "below_usual"  # total <= 70% of usual
    BELOW_MAX = "below_max"  # total <= the owner's max


class DealInput(Model):
    listing: ListingDetail
    filter_result: FilterResult
    verdict: JudgeVerdict | None  # None = text filters only (no key, over the cap, bad response)
    unconfirmed: bool = False  # the second read was due but failed; forces `unclear`


class DealDecision(Model):
    outcome: Outcome
    classification: Classification
    total_jpy: Yen
    usual: UsualPrice | None  # the one compared with; None if the model is unknown
    owner_max_jpy: Yen | None
    reasons: tuple[DealReason, ...] = ()  # non-empty exactly when outcome is ALERT
    percent_below: int | None = None  # 30 = 30% below usual; negative = above; None = no usual
    risks: tuple[str, ...] = ()  # short English lines for the alert

    @model_validator(mode="after")
    def _reasons_match(self) -> Self:
        if (self.outcome is Outcome.ALERT) != bool(self.reasons):
            raise ValueError("reasons must be given exactly when outcome is alert")
        if self.outcome is Outcome.ALERT and self.classification.rejected:
            raise ValueError("a rejected listing can never alert")
        return self


# --- Dedup and the re-read list ---------------------------------------------------------------


class ListingRecord(Model):
    """What the store remembers about an opened listing. Kept after the 30-day purge, so it holds
    no description and no photos."""

    listing_id: str
    pack_id: Slug
    seller_hash: SellerHash
    title: str  # UNTRUSTED
    first_photo_hash: str | None  # made by Deduper.photo_hash; opaque to everyone else
    last_total_jpy: Yen
    listed_at: UtcDatetime | None
    first_seen_at: UtcDatetime
    alerted_total_jpy: Yen | None = None  # total in the latest alert for this listing, if any
    alerted_at: UtcDatetime | None = None


class DedupStatus(StrEnum):
    NEW = "new"  # go on
    SEEN = "seen"  # this listing id was already opened
    RELIST = "relist"  # same item, already alerted, price not 10% lower: stop
    RELIST_CHEAPER = "relist_cheaper"  # same item, already alerted, 10% or more lower: go on


class DedupResult(Model):
    status: DedupStatus
    matched_listing_id: str | None = None  # the earlier listing, for RELIST*

    @property
    def proceed(self) -> bool:
        return self.status in (DedupStatus.NEW, DedupStatus.RELIST_CHEAPER)


class WatchEntry(Model):
    """A listing that passed the check but cost too much."""

    listing_id: str
    model_id: Slug
    last_total_jpy: Yen
    added_at: UtcDatetime
    next_read_at: UtcDatetime  # last read + 6 h


class StoredListing(Model):
    """Everything needed to decide again after a price drop without a new first read."""

    detail: ListingDetail
    filter_result: FilterResult
    results: tuple[JudgeResult, ...]  # oldest first; empty if text-only


# --- Alerts, buttons, commands ----------------------------------------------------------------


class AlertTrigger(StrEnum):
    NEW_LISTING = "new_listing"
    PRICE_DROP = "price_drop"  # from the re-read list
    RELIST_CHEAPER = "relist_cheaper"


class AlertState(StrEnum):
    PENDING = "pending"  # not attempted, or certainly not delivered: send it
    SENDING = "sending"  # attempt under way. Found at start-up: do not resend, show in /status
    SENT = "sent"


class AlertDraft(Model):
    listing_id: str
    trigger: AlertTrigger
    title: str  # UNTRUSTED: escape before formatting
    url: str
    photo_url: str | None
    model_id: Slug
    model_name: str  # from the pack
    decision: DealDecision
    price_jpy: Yen
    shipping: Shipping
    judged: bool  # False = text filters only; the alert must say so
    event_at: UtcDatetime  # listed_at, else first_seen_at; for PRICE_DROP the re-read time
    created_at: UtcDatetime

    @model_validator(mode="after")
    def _only_alerts(self) -> Self:
        if self.decision.outcome is not Outcome.ALERT:
            raise ValueError("only an ALERT decision can become an alert")
        return self


class Alert(AlertDraft):
    alert_id: int  # given by the store
    state: AlertState = AlertState.PENDING
    late: bool = False  # contracts.rules.is_late, set just before sending
    sent_at: UtcDatetime | None = None
    message_id: int | None = None


class FeedbackKind(StrEnum):
    GOOD = "good"
    BAD = "bad"
    MUTE = "mute"  # mutes the alert's model


class Feedback(Model):
    """A button press. GOOD and BAD replace each other; MUTE is kept beside them."""

    alert_id: int
    kind: FeedbackKind
    at: UtcDatetime


class NoticeKind(StrEnum):
    STARTED = "started"
    BLOCKED = "blocked"
    NO_POLL = "no_poll"  # no successful poll for 15 min
    RECOVERED = "recovered"
    TEXT_ONLY = "text_only"  # AI off: cap reached or no key
    WOKE_UP = "woke_up"  # catching up after sleep
    ERROR = "error"


class Notice(Model):
    kind: NoticeKind
    text: str  # plain text, no secrets, no seller text


# --- Settings and health ----------------------------------------------------------------------


class ModelSettings(Model):
    """Defaults apply to a model without a row."""

    model_id: Slug
    muted: bool = False
    max_normal_jpy: Yen | None = None
    max_junk_jpy: Yen | None = None


class GlobalSettings(Model):
    junk_on: bool = True
    modded_on: bool = True
    paused: bool = False
    blocked_reason: str | None = None  # set on SourceBlocked, cleared by /pause off


class RunState(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    BLOCKED = "blocked"


class HealthStatus(Model):
    """The content of /status."""

    now: UtcDatetime
    started_at: UtcDatetime
    state: RunState
    last_successful_poll_at: UtcDatetime | None
    last_gap_from: UtcDatetime | None = None  # latest sleep or outage over 15 min
    last_gap_to: UtcDatetime | None = None
    requests_today: int = Field(ge=0)
    requests_cap: int = Field(ge=0)
    text_only_reason: str | None  # None = the judge is on
    spend: SpendTotals
    watch_count: int = Field(ge=0)
    late_alerts_24h: int = Field(ge=0)
    undelivered_alerts: int = Field(ge=0)  # PENDING
    unknown_delivery_alerts: int = Field(ge=0)  # stuck in SENDING


class PurgeReport(Model):
    listings_stripped: int = Field(ge=0)
    sold_samples_deleted: int = Field(ge=0)


class RequestCount(Model):
    day: date  # JST
    count: int = Field(ge=0)
