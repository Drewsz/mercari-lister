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
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def _has_letters(text: str) -> str:
    if not any(c.isalnum() for c in text) or "\n" in text:
        raise ValueError("needs at least one letter or digit, on one line")
    return text


UtcDatetime = Annotated[AwareDatetime, AfterValidator(lambda d: d.astimezone(UTC))]
Yen = Annotated[int, Field(strict=True, ge=0)]
MicroUsd = Annotated[int, Field(strict=True, ge=0)]
Slug = Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
# Short text typed by the owner; must contain at least one letter or digit.
OwnerText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80),
    AfterValidator(lambda t: _has_letters(t)),
]
SellerHash = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --- Listings (made by source_mercari) --------------------------------------------------------


class ListingStatus(StrEnum):
    """The source gives SOLD for both sold and still in trade: the site's sold filter mixes them.
    So nothing may depend on TRADING, and an opened listing in trade counts as sold."""

    ON_SALE = "on_sale"
    TRADING = "trading"  # bought, not completed
    SOLD = "sold"


class Shipping(StrEnum):
    SELLER_PAYS = "seller_pays"  # 送料込み
    BUYER_PAYS = "buyer_pays"  # 着払い
    UNKNOWN = "unknown"  # for sale: priced like BUYER_PAYS, the cautious reading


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
    """What the item page shows. No names, no avatars, no profile text."""

    stars: float = Field(ge=0, le=5)
    reviews: int = Field(ge=0)


class SaleFormat(StrEnum):
    """Only FIXED_PRICE is supported. The source leaves the others out of search results; should
    one get through, the filter drops it, because its price is not what a buyer would pay."""

    FIXED_PRICE = "fixed_price"
    AUCTION = "auction"  # shows the current bid (現在)
    SHOP = "shop"  # a business seller's product
    UNKNOWN = "unknown"


class ListingSummary(Model):
    """What a search result shows. Only id, url, title, price, sale format, status and thumbnail
    can be counted on: the rest is usually None or UNKNOWN until the item page is opened. No page
    shows when a listing was sold."""

    listing_id: str = Field(pattern=r"^[A-Za-z0-9]{1,40}$")
    url: str  # set by the source; no other package builds Mercari URLs
    title: str  # UNTRUSTED
    price_jpy: Yen  # as shown, without any 着払い addition
    status: ListingStatus
    sale_format: SaleFormat  # no default on purpose: the source must say
    shipping: Shipping = Shipping.UNKNOWN
    condition: ItemCondition = ItemCondition.UNKNOWN
    thumbnail_url: str | None = None
    seller_hash: SellerHash | None = None  # contracts.privacy.hash_seller_id, applied in the source
    # Rough: the page only says "4 minutes ago", "3 days ago". None from about a month on.
    listed_at: UtcDatetime | None = None
    observed_at: UtcDatetime  # when we read it


class Comment(Model):
    """A public question or answer below a listing. Who wrote it is not kept."""

    by_seller: bool
    text: str  # UNTRUSTED. Deleted after 30 days.


class ListingDetail(ListingSummary):
    """What an item page shows."""

    description: str  # UNTRUSTED. Deleted after 30 days.
    photo_urls: tuple[str, ...]  # page order; [0] is the first photo. Deleted after 30 days.
    seller_hash: SellerHash
    seller_rating: SellerRating | None = None
    comments: tuple[Comment, ...] = ()  # the oldest first, without the names of those who wrote
    comments_unread: int = Field(default=0, ge=0)  # the page counts more than it showed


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
    SKIP_WORD = "skip_word"  # box only, parts, accessory, compatible product, owner's words...
    FAKE_WORD = "fake_word"
    NOT_FIXED_PRICE = "not_fixed_price"  # auction, shop, or not known
    WRONG_MODEL = "wrong_model"  # clearly another product or model
    CONDITION = "condition"  # a Mercari grade the watch does not accept
    SELLER_RATING = "seller_rating"  # below the watch's minimum


class FilterResult(Model):
    """`drop_reason is None` means the listing goes on. Marks never drop a listing."""

    watch_id: Slug
    drop_reason: DropReason | None = None
    model_id: Slug | None = None  # best guess from text; None = cannot tell
    junk: bool = False  # ジャンク, 動作未確認, 現状品
    mods: tuple[Slug, ...] = ()  # kinds of modification the pack knows and the text names
    bundle: bool = False  # まとめ, with games
    # The junk mark rests only on words in the description that may just mean "no returns"
    # (packs.AS_IS_WORDS), and no flaw is named. Only then may a second read price the unit as
    # working. Never true for a search result: a title that says junk means it.
    as_is: bool = False
    matched_words: tuple[str, ...] = ()  # words behind the drop or the marks, for the log

    @property
    def passed(self) -> bool:
        return self.drop_reason is None

    @property
    def modded(self) -> bool:
        return bool(self.mods)


# --- Judge ------------------------------------------------------------------------------------


class ItemKind(StrEnum):
    """What a buyer would receive."""

    PRODUCT = "product"  # the wanted product, alone or with extras
    PACKAGING = "packaging"  # box, manual
    PART = "part"  # a spare part, or a unit taken apart
    ACCESSORY = "accessory"  # something for the product
    OTHER = "other"  # another product, model line or size
    UNCLEAR = "unclear"


class Works(StrEnum):
    YES = "yes"  # seller says so, or a photo shows it running
    NO = "no"
    UNTESTED = "untested"
    UNCLEAR = "unclear"
    NOT_APPLICABLE = "not_applicable"  # nothing to switch on: a coat, a book


class Damage(StrEnum):
    NONE = "none"
    MINOR = "minor"  # normal wear
    MAJOR = "major"  # breaks, corrosion, a function lost...
    UNCLEAR = "unclear"


class Authenticity(StrEnum):
    GENUINE = "genuine"
    SUSPECT = "suspect"  # some signs; goes out as "check yourself"
    FAKE = "fake"  # more likely fake than not; never alerts
    UNCLEAR = "unclear"


class Altered(StrEnum):
    """Changed by someone other than the maker: replaced parts, refinishing, changed software.
    An import or a limited edition is not altered."""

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


class MustHaves(StrEnum):
    """Whether the listing meets every WatchRules.must_have line."""

    NONE_ASKED = "none_asked"
    MET = "met"
    NOT_MET = "not_met"  # at least one is clearly missing: never alerts
    UNCLEAR = "unclear"  # goes out as "check yourself"


class JudgeVerdict(Model):
    """The fixed JSON Claude returns, the same for every kind of product. JSON schema:
    contracts.verdict.VERDICT_JSON_SCHEMA."""

    model_id: str | None  # an id from Target.models; None = cannot tell. Another product: OTHER
    item_kind: ItemKind
    works: Works
    damage_level: Damage
    damage: tuple[str, ...]  # short English phrases
    missing_parts: tuple[str, ...]  # of Target.complete.required; if empty, what is plainly missing
    authenticity: Authenticity
    fake_signs: tuple[str, ...]
    altered: Altered
    alterations: tuple[str, ...]  # what was changed; not empty means modded
    bundle: bool  # sold with things beyond Target.complete
    photo_quality: PhotoQuality
    confidence: Confidence
    instructions_in_listing: bool  # the listing text tries to steer the reader (prompt injection)
    reasons: tuple[str, ...]  # short English phrases, most important first
    must_haves: MustHaves
    unmet: tuple[str, ...]  # the must-have lines that are NOT_MET or UNCLEAR
    # Added with prompt 2026-12-25.1. The defaults are what a stored verdict from before says: one
    # unit, no extras, which prices it as it was priced then.
    # How many units of the product are for sale together. For a lot, works, damage_level and
    # missing_parts are those of the worst unit.
    units: int = Field(default=1, ge=1, le=99)
    # Ids from Target.extras that are included, complete and not said or shown to be broken or
    # untested.
    extras: tuple[str, ...] = ()


class ReadStage(StrEnum):
    FIRST = "first"  # cheap model, up to 4 photos, every survivor of the filters
    SECOND = "second"  # better model, up to 10 photos, only when FIRST led to an alert


class JudgeResult(Model):
    listing_id: str
    watch_id: Slug
    must_have: tuple[str, ...] = ()  # the watch's must-haves this was judged against
    prompt_version: str = ""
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


Effort = Literal["low", "medium", "high"]


class AIRequest(Model):
    """One paid call. The wrapper sends `system` as the system prompt and everything else as
    user content, with `untrusted_text` clearly delimited as data."""

    purpose: str
    ai_model: str  # must have a price in config
    system: str  # fixed text from our code; never contains listing text
    trusted_text: str = ""  # from our code, packs or the owner
    untrusted_text: str  # UNTRUSTED
    photos: tuple[Photo, ...] = ()
    json_schema: dict[str, object]
    max_output_tokens: int = Field(gt=0)  # thinking included
    effort: Effort = "medium"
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
    total_jpy: Yen  # contracts.rules.sold_total_jpy: unknown shipping adds nothing
    seen_sold_at: UtcDatetime  # when we first read it on a sold page; the time of sale is unknown
    # UNTRUSTED. Kept so that a usual price can be checked by eye; "" once emptied after 30 days.
    # None = read before titles were kept, by rules that took accessories for units.
    title: str | None = None


class UsualPrice(Model):
    """Median of the samples whose seen_sold_at is in the last 60 days. The page is sorted by
    listing time, so the first one read for a new watch may hold older sales. `median_jpy` is None
    when there are fewer than 8 (config: deal.min_sales), which reads "not enough data".

    Samples from before titles were kept cannot be checked. They count only until 8 that can be
    have been read; `sample_count` is the number that counted."""

    model_id: Slug  # prices belong to models, so watches on the same pack share them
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
    mods: tuple[str, ...] = ()  # kinds from the filter, then the verdict's alterations
    unclear: bool = False  # may be true together with junk or modded
    bundle: bool = False
    model_id: Slug | None = None  # verdict's model, else the filter's guess

    @property
    def modded(self) -> bool:
        return bool(self.mods)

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
    SWITCHED_OFF = "switched_off"  # the watch or a global switch excludes it: see excluded_by
    MUTED = "muted"  # the model is muted in the watch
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
    second_read: bool = False  # `verdict` is from the second read; only that clears an as-is mark


class DealDecision(Model):
    outcome: Outcome
    classification: Classification
    total_jpy: Yen  # of the whole listing, lots included
    usual: UsualPrice | None  # the one compared with, for ONE unit; None if the model is unknown
    # What the whole listing is taken to be worth: `units` times `unit_worth_jpy`, plus
    # `extras_jpy`. For one unit without extras it differs from usual.median_jpy only for junk
    # that is valued from working units (rules.JUNK_PERCENT): then it is an estimate.
    worth_jpy: Yen | None = None
    units: int = Field(default=1, ge=1)  # more than 1: a lot, priced per unit
    unit_worth_jpy: Yen | None = None  # None in decisions stored before lots: then worth_jpy
    extras_jpy: Yen = 0  # rules.EXTRA_PERCENT of the usual prices of the extras that count
    owner_max_jpy: Yen | None
    reasons: tuple[DealReason, ...] = ()  # non-empty exactly when outcome is ALERT
    percent_below: int | None = None  # 30 = total_jpy is 30% below worth_jpy; negative = above
    risks: tuple[str, ...] = ()  # short English lines for the alert
    excluded_by: str | None = None  # contracts.rules.excluded_by, exactly when SWITCHED_OFF

    @model_validator(mode="after")
    def _reasons_match(self) -> Self:
        if (self.outcome is Outcome.ALERT) != bool(self.reasons):
            raise ValueError("reasons must be given exactly when outcome is alert")
        if self.outcome is Outcome.ALERT and self.classification.rejected:
            raise ValueError("a rejected listing can never alert")
        return self


# --- Dedup and the re-read list ---------------------------------------------------------------


class ListingRecord(Model):
    """What the store remembers about a listing opened for one watch. Two watches that both open
    a listing have a record each. Kept after the 30-day purge, which empties the title, so it
    holds no description and no photos."""

    listing_id: str
    watch_id: Slug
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
    SEEN = "seen"  # already opened for this watch
    RELIST = "relist"  # same seller and title, already alerted, not 10% cheaper: stop
    RELIST_CHEAPER = "relist_cheaper"  # the same, but 10% or more cheaper: go on
    # Same seller and first photo, other title, already alerted: go on, and mark the alert. Some
    # sellers photograph every unit from the same spot, so the photo alone proves nothing.
    POSSIBLE_RELIST = "possible_relist"


class DedupResult(Model):
    status: DedupStatus
    matched_listing_id: str | None = None  # the earlier listing, for the relist ones

    @property
    def proceed(self) -> bool:
        return self.status not in (DedupStatus.SEEN, DedupStatus.RELIST)


class RereadEntry(Model):
    """A listing that passed the check but cost too much, looked at again every 6 h."""

    listing_id: str
    watch_id: Slug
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
    CANCELLED = "cancelled"  # was PENDING when its watch was paused or deleted


class AlertDraft(Model):
    listing_id: str
    watch_id: Slug
    watch_name: str  # as it was when the alert was made
    trigger: AlertTrigger
    title: str  # UNTRUSTED: escape before formatting
    url: str
    photo_url: str | None
    model_id: Slug
    model_name: str  # ProductModel.name
    decision: DealDecision
    price_jpy: Yen
    shipping: Shipping
    judged: bool  # False = text filters only; the alert must say so
    possible_relist: bool = False  # DedupStatus.POSSIBLE_RELIST; the alert must say so
    event_at: UtcDatetime  # listed_at (rough), else first_seen_at; for PRICE_DROP the re-read time
    created_at: UtcDatetime
    # What a buyer asks first. None: nobody read it, or an alert from before these were kept.
    works: Works | None = None
    condition: ItemCondition = ItemCondition.UNKNOWN  # Mercari's own grade
    listed_at: UtcDatetime | None = None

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
    MUTE = "mute"  # watch with a pack: mutes the model in it. Without: pauses the watch


class Feedback(Model):
    """A button press. GOOD and BAD replace each other; MUTE is kept beside them."""

    alert_id: int
    kind: FeedbackKind
    at: UtcDatetime


class NoticeKind(StrEnum):
    STARTED = "started"
    BLOCKED = "blocked"
    NO_POLL = "no_poll"  # contracts.rules.no_poll_limit has passed
    RECOVERED = "recovered"
    TEXT_ONLY = "text_only"  # AI off: cap reached or no key
    WOKE_UP = "woke_up"  # catching up after sleep
    DAILY = "daily"  # one a morning: what the last day brought
    FOLLOW_UP = "follow_up"  # an alerted listing reads differently now, by a comment for example
    ERROR = "error"


class Notice(Model):
    kind: NoticeKind
    text: str  # plain text, no secrets, no seller text


# --- Settings and health ----------------------------------------------------------------------


class GlobalSettings(Model):
    junk_on: bool = True
    modded_on: bool = True
    paused: bool = False
    blocked_reason: str | None = None  # set on SourceBlocked, cleared by /pause off
    # Alerts go out without a sound from start up to end (JST hours). Equal or None = never.
    quiet_start_hour_jst: int | None = Field(default=None, ge=0, le=23)
    quiet_end_hour_jst: int | None = Field(default=None, ge=0, le=23)
    # None = config. Slower is free to choose; anything faster than config is raised to it.
    poll_minutes: int | None = Field(default=None, ge=1, le=1440)


class Priority(StrEnum):
    """Who slows down last, and who gets more, when the shared limits are short."""

    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class ModelLimit(Model):
    """A max price for one model of the watch's pack; wins over the watch's own."""

    model_id: Slug
    max_total_jpy: Yen | None = None
    max_junk_total_jpy: Yen | None = None


class WatchRules(Model):
    """What the owner accepts, beyond what the product is. Every Target carries it."""

    percent_of_usual: int | None = Field(default=None, ge=1, le=100)  # None = config (70)
    # At or below this total, alert whatever the usual price. NOT a ceiling: the ceiling is
    # WatchSpec.price_max_jpy.
    max_total_jpy: Yen | None = None
    max_junk_total_jpy: Yen | None = None
    model_limits: tuple[ModelLimit, ...] = ()
    models: tuple[Slug, ...] = ()  # with a pack: only these models; empty = all
    muted_models: tuple[Slug, ...] = ()  # with a pack: no alerts for these
    conditions: tuple[ItemCondition, ...] = ()  # accepted grades; empty = all. UNKNOWN passes
    min_seller_stars: float | None = Field(default=None, ge=1, le=5)  # no reviews: fails
    allow_junk: bool = True  # each works together with the global switch: both must be on
    allow_modded: bool = True
    allow_bundles: bool = True
    allow_check_yourself: bool = True  # False also silences the watch while the AI is off
    # Free text from the owner: trusted. Checked by the judge only.
    must_have: Annotated[tuple[OwnerText, ...], Field(max_length=5)] = ()


class WatchSpec(WatchRules):
    """Everything the owner can edit on a watch."""

    name: OwnerText
    pack_id: Slug | None = None  # expert knowledge to use; None = none
    # 1 to 3 phrases, each one search. Without a pack they also say what the product is: a title
    # fits if it has all the words of one phrase. With a pack they may be empty, and then the
    # pack's own searches are used; the pack decides what a listing is either way.
    phrases: Annotated[tuple[OwnerText, ...], Field(max_length=3)] = ()
    exclude: Annotated[tuple[OwnerText, ...], Field(max_length=20)] = ()  # drop if in the TITLE
    price_min_jpy: Yen | None = None  # item price without shipping; outside = dropped
    price_max_jpy: Yen | None = None
    priority: Priority = Priority.NORMAL

    @model_validator(mode="after")
    def _check(self) -> Self:
        lo, hi = self.price_min_jpy, self.price_max_jpy
        if lo is not None and hi is not None and lo >= hi:
            raise ValueError("the lowest price must be below the highest")
        if len(set(self.phrases)) != len(self.phrases):
            raise ValueError("the same search words twice")
        if self.pack_id is None:
            if not self.phrases:
                raise ValueError("search words are needed when no pack is used")
            if self.models or self.muted_models or self.model_limits:
                raise ValueError("models can only be chosen with a pack")
        return self


class WatchState(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    DELETED = "deleted"  # hidden and never polled; can be brought back


class Watch(Model):
    """Something the owner is looking for: the core of the app. All work follows from the active
    watches; with none, nothing is requested from Mercari."""

    watch_id: Slug  # w1, w2...; never reused
    state: WatchState
    spec: WatchSpec
    revision: int = Field(ge=1)  # goes up by one with each change of `spec`
    created_at: UtcDatetime
    updated_at: UtcDatetime


class WatchPace(Model):
    watch_id: Slug
    searches: int = Field(ge=0)
    day_minutes: int = Field(ge=1)
    night_minutes: int = Field(ge=1)


class PollPlan(Model):
    """How the active watches share the search pages of a day: contracts.rules.poll_plan."""

    paces: tuple[WatchPace, ...]
    pages_per_day: int = Field(ge=0)
    slowed: tuple[Slug, ...]  # watches polled slower than the owner's pace for lack of room

    def pace_of(self, watch_id: str) -> WatchPace | None:
        return next((p for p in self.paces if p.watch_id == watch_id), None)


class RunState(StrEnum):
    RUNNING = "running"
    IDLE = "idle"  # no active watch, so no traffic
    PAUSED = "paused"
    BLOCKED = "blocked"


class WatchDay(Model):
    """What became of the listings opened for one watch since 00:00 JST."""

    watch_id: Slug
    name: str
    opened: int = Field(default=0, ge=0)
    not_wanted: int = Field(default=0, ge=0)  # another product, a part, a fake, switched off
    too_dear: int = Field(default=0, ge=0)
    no_price: int = Field(default=0, ge=0)  # model or usual price not known
    alerts: int = Field(default=0, ge=0)
    waiting: int = Field(default=0, ge=0)  # in the queue now


class NearMiss(Model):
    watch_id: Slug
    model_name: str  # ours, never the seller's title
    total_jpy: Yen
    alert_at_jpy: Yen  # it would have alerted at this total
    url: str


class Stop(Model):
    """A time without searches."""

    start: UtcDatetime
    end: UtcDatetime | None  # None = it still lasts
    reason: str  # plain English, no seller text


class DayReport(Model):
    day: date  # JST
    watches: tuple[WatchDay, ...] = ()
    nearest: tuple[NearMiss, ...] = ()  # at most 3, the closest first, one per listing
    stops: tuple[Stop, ...] = ()


class HealthStatus(Model):
    """The content of /status."""

    now: UtcDatetime
    started_at: UtcDatetime
    state: RunState
    last_successful_poll_at: UtcDatetime | None
    last_gap_from: UtcDatetime | None = None  # latest sleep or outage
    last_gap_to: UtcDatetime | None = None
    requests_today: int = Field(ge=0)
    requests_cap: int = Field(ge=0)
    text_only_reason: str | None  # None = the judge is on
    spend: SpendTotals
    reread_count: int = Field(ge=0)
    late_alerts_24h: int = Field(ge=0)
    undelivered_alerts: int = Field(ge=0)  # PENDING
    unknown_delivery_alerts: int = Field(ge=0)  # stuck in SENDING
    active_watches: int = Field(ge=0)
    poll_plan: PollPlan
    today: DayReport
    blocked_reason: str | None = None


class PurgeReport(Model):
    listings_stripped: int = Field(ge=0)
    sold_samples_deleted: int = Field(ge=0)  # the titles of others are emptied after 30 days


class RequestCount(Model):
    day: date  # JST
    count: int = Field(ge=0)


class AsideReason(StrEnum):
    """Why a listing was left without its page being read to the end."""

    FILTER = "filter"  # dropped by its title
    TOO_DEAR = "too_dear"  # above the price up to which a page is worth opening
    QUEUE_FULL = "queue_full"
    GAVE_UP = "gave_up"  # its page failed too often
    REFUSED = "refused"  # Mercari refused its page; never asked for again
    NO_PAGE = "no_page"  # its page was gone when it was asked for
    GONE = "gone"  # it left its search page before its turn came
    STOPPED = "stopped"  # its watch was paused or deleted, or lost the search


class SetAside(Model):
    """One listing that a search showed and that was not judged, for one watch. The latest reason
    replaces the one before. Purged with the other seller text."""

    listing_id: str
    watch_id: Slug
    title: str  # UNTRUSTED
    price_jpy: Yen  # as the search page showed it
    reason: AsideReason
    detail: str = ""  # our own words: the rule or word, never the seller's text
    limit_jpy: Yen | None = None  # TOO_DEAR: the price it was compared with
    at: UtcDatetime
