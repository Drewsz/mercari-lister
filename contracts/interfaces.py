"""Interfaces between packages.

Calling rules, true everywhere:
- One asyncio event loop, one thread. `async` methods do I/O. Plain methods are quick (SQLite or
  pure) and are called straight from the loop. Slow CPU work (image scaling) goes to a thread.
- Dependencies are passed in through the factories of contracts/wiring.py. A package imports
  `contracts` and itself, nothing else of ours; `dealfinder.ops` is the exception, it wires.
- Methods raise only the exceptions named here, from contracts/errors.py, plus ValueError for a
  caller's mistake.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from contracts.models import (
    AIRequest,
    AIResponse,
    AIUsage,
    Alert,
    AlertDraft,
    Classification,
    DealDecision,
    DealInput,
    DedupResult,
    Feedback,
    FeedbackKind,
    FilterResult,
    GlobalSettings,
    HealthStatus,
    JudgeResult,
    JudgeVerdict,
    ListingDetail,
    ListingRecord,
    ListingSummary,
    ModelSettings,
    Notice,
    Photo,
    PriceKind,
    PurgeReport,
    ReadStage,
    RequestCount,
    SearchPage,
    SearchQuery,
    SoldClass,
    SoldSample,
    SpendEntry,
    SpendScope,
    SpendTotals,
    StoredListing,
    UsualPrice,
    WatchEntry,
)


class Clock(Protocol):
    """Real one: contracts.clock.SystemClock. Never call datetime.now or asyncio.sleep yourself
    (lint fails), so tests can move time."""

    def now(self) -> datetime:
        """Aware, UTC."""
        ...

    def monotonic(self) -> float:
        """Seconds. May stand still while the Mac sleeps, so detect sleep with now()."""
        ...

    async def sleep(self, seconds: float) -> None: ...


# --- source_mercari ---------------------------------------------------------------------------


class RateLimiter(Protocol):
    """Implemented once, in contracts.ratelimit.MercariRateLimiter."""

    async def acquire(self) -> None:
        """Wait for the next free slot. Call once before EVERY request to a Mercari host: search
        page, item page, photo. Raises RequestBudgetExhausted without waiting."""
        ...

    def requests_today(self) -> RequestCount: ...


class ListingSource(Protocol):
    """Implemented by source_mercari, the only code that may reach a Mercari host, photo servers
    included. It opens public pages in a normal browser: no login, no calls of its own to
    Mercari's internal API, no forged requests, nothing to get round a block.

    Read-only. Never retries. All methods raise SourceBlocked, SourceUnavailable, SourceChanged or
    RequestBudgetExhausted. SourceBlocked means "stop and tell the owner": after raising it once,
    the same source object raises it for every later call without sending anything. The pipeline
    makes no call at all while GlobalSettings.blocked_reason is set."""

    async def search(self, query: SearchQuery) -> SearchPage:
        """One page, newest first, one request."""
        ...

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        """One request. None = deleted or never existed. A sold listing is still returned."""
        ...

    async def fetch_photo(self, url: str) -> Photo | None:
        """One request. `url` must come from a listing, and the source refuses other hosts with
        ValueError. None = gone."""
        ...

    async def close(self) -> None:
        """Free the browser. Safe to call twice."""
        ...


# --- filters, dedup, pricing ------------------------------------------------------------------


class ListingFilter(Protocol):
    """Implemented by filters. Pure and free: no I/O, same input gives same output. KeyError if
    `pack_id` is not loaded.

    Text is matched by contracts.matching.match_text and by nothing else, so that packs, their
    cases and the filter mean the same thing. The rules, with examples, are in that module and in
    README ("How pack words match"). Drop reasons in order, first match wins: NOT_ON_SALE,
    PRICE_RANGE (outside every search of the pack), FAKE_WORD, SKIP_WORD, WRONG_MODEL."""

    def check_summary(self, listing: ListingSummary, pack_id: str) -> FilterResult:
        """Before opening. Sees the title only, so drops only what is certain."""
        ...

    def check_detail(self, listing: ListingDetail, pack_id: str) -> FilterResult:
        """After opening: title and description. This result is the one kept."""
        ...

    def classify_sold(self, listing: ListingSummary, pack_id: str) -> SoldClass | None:
        """For usual prices. The listing counts for the model its own title names, not for the
        one searched, so a limited edition never enters the plain model's median. None = leave
        out: not sold, dropped, bundle, modded, no single model named, or a variant that has no
        price of its own (pricing: base)."""
        ...


class Deduper(Protocol):
    """Implemented by dedup. Reads the store, never writes to it."""

    def is_seen(self, listing_id: str) -> bool:
        """True once the listing was opened (Store.save_listing). Checked before opening."""
        ...

    def photo_hash(self, photo: Photo) -> str:
        """Perceptual, so that a re-upload of the same picture matches. ValueError if the bytes
        are not an image."""
        ...

    def check(
        self, listing: ListingDetail, first_photo_hash: str | None, total_jpy: int
    ) -> DedupResult:
        """Same seller hash plus same first photo or same normalised title = same item. Only
        earlier listings that ALERTED suppress; the one with the lowest alerted total is compared.
        An earlier listing that never alerted gives NEW."""
        ...


class PricingEngine(Protocol):
    """Implemented by pricing. Reads settings and usual prices from the store."""

    def classify(
        self, filter_result: FilterResult, verdict: JudgeVerdict | None, *, unconfirmed: bool
    ) -> Classification:
        """The rules, all of them applied:

        rejected   item_kind BOX_ONLY, PARTS, ACCESSORY, SOFTWARE or OTHER; authenticity FAKE; or
                   the filter dropped it.
        junk       filter mark, or works NO or UNTESTED. The verdict cannot clear a filter mark.
        mod_kinds  HARDWARE: filter mark, reshell YES, or any mods. FIRMWARE: filter mark or
                   firmware_modded. The verdict cannot clear a mark. Being a variant or an import
                   (PackModel.flag) is never a mod.
        bundle     filter mark or verdict.
        unclear    no verdict; unconfirmed; works, damage, authenticity or item_kind UNCLEAR;
                   authenticity SUSPECT; reshell SUSPECTED; damage MAJOR; photos UNUSABLE;
                   confidence LOW; instructions_in_listing; verdict.model_id None or not in the
                   packs; or the pack model says check_yourself.
        model_id   verdict's if it is in a pack, else the filter's.
        """
        ...

    def decide(self, deal: DealInput) -> DealDecision:
        """Outcomes in order, first match wins: REJECTED, UNKNOWN_MODEL, SWITCHED_OFF (junk or
        modded unit with its switch off; a unit that is both needs both on), MUTED (the model or
        its price model is muted), then price.

        Prices and max prices are those of Pack.price_model(model_id): the model itself, or the
        base model for a variant with pricing "base". A variant with pricing "own" is never
        compared with the base price; until it has 8 sales it can alert only on its own max price.
        Junk is compared with the JUNK usual price and max_junk_jpy; all else with NORMAL and
        max_normal_jpy. ALERT if total <= 70% of usual OR total <= max. Otherwise NOT_ENOUGH_DATA
        if there is no median, else TOO_EXPENSIVE. `risks` includes PackModel.flag."""
        ...

    def record_sold(self, samples: Sequence[SoldSample]) -> None:
        """Store samples; repeats of a listing_id are ignored."""
        ...

    def refresh(self, model_id: str) -> tuple[UsualPrice, UsualPrice]:
        """Work out and save (NORMAL, JUNK) for one model that has its own price. Called daily
        after record_sold, for base models and for variants with pricing "own"."""
        ...


# --- judge ------------------------------------------------------------------------------------


class SpendLedger(Protocol):
    """Implemented by judge/ledger.py on its own SQLite file (contracts/ledger.sql), shared by all
    checkouts and processes. Reserve before a call, settle after it."""

    def reserve(
        self,
        scope: SpendScope,
        purpose: str,
        ai_model: str,
        estimate_micro_usd: int,
        listing_id: str | None = None,
    ) -> int:
        """Return an entry id, or raise BudgetExceeded if counted spend plus the estimate passes
        the scope's cap. Check and insert are one BEGIN IMMEDIATE transaction."""
        ...

    def settle(self, entry_id: int, usage: AIUsage, actual_micro_usd: int) -> None:
        """Once per entry; again raises ValueError. Zero cost only if certainly not billed."""
        ...

    def totals(self) -> SpendTotals: ...

    def entries(self, since: datetime) -> list[SpendEntry]: ...


class PaidAI(Protocol):
    """Implemented by judge/client.py, the only file that may import the Anthropic SDK. The spend
    scope is fixed when it is built, so a caller cannot pick a roomier cap."""

    async def complete(self, request: AIRequest) -> AIResponse:
        """Reserve the worst case (all input plus max_output_tokens), call, settle. At most 2
        calls at once per process; backs off on 429. When it is unknown whether a call was billed
        (timeout), the reservation stays. Raises BudgetExceeded, AIUnavailable, AIBadResponse."""
        ...


class Judge(Protocol):
    """Implemented by judge."""

    async def judge(
        self,
        listing: ListingDetail,
        filter_result: FilterResult,
        photos: Sequence[Photo],
        stage: ReadStage,
    ) -> JudgeResult:
        """Photos in page order; extras beyond the stage's limit are ignored. An answer whose
        model_id is not in the pack comes back as None. Raises like PaidAI.complete. Does not
        save anything but the ledger entry."""
        ...


# --- telegram ---------------------------------------------------------------------------------


class Notifier(Protocol):
    """Implemented by telegram, called by pipeline. Writes only to the owner's chat."""

    async def send_alert(self, alert: Alert, photo: Photo | None) -> int:
        """Return Telegram's message id. Sends the image bytes, never the photo URL (Telegram
        would fetch it from Mercari). Does not touch the store. Raises NotDelivered or
        DeliveryUnknown."""
        ...

    async def send_notice(self, notice: Notice) -> None:
        """Plain message. Raises like send_alert."""
        ...


class StatusProvider(Protocol):
    """Implemented by pipeline, called by telegram for /status."""

    def status(self) -> HealthStatus: ...


class TelegramBot(Notifier, Protocol):
    async def run(self, status: StatusProvider) -> None:
        """Long-poll for buttons and commands until cancelled; survives network errors. Ignores
        every other chat and user without replying. Writes settings and feedback straight to the
        store; the pipeline reads settings afresh for each decision.

        Button data (64 bytes at most): `v1:g:<alert_id>`, `v1:b:<alert_id>`, `v1:m:<alert_id>`.

        /list                         models with usual prices, max prices, mute state
        /add <model>                  unmute a model
        /max <model> <yen|off> [junk] set or clear a max price; `junk` sets the junk one
        /junk on|off, /modded on|off
        /pause, /pause off            stop everything; resume (also clears a block)
        /status
        <model> is any pack model id, any case. /max on a variant with pricing "base" answers
        that the base model's max price applies."""
        ...


# --- pipeline and ops -------------------------------------------------------------------------


class Pipeline(StatusProvider, Protocol):
    """Implemented by pipeline. The order of work is in contracts/README.md."""

    async def run(self) -> None:
        """Poll, re-read, refresh prices, send alerts, purge; until cancelled."""
        ...


# --- store ------------------------------------------------------------------------------------


class ListingStore(Protocol):
    def save_listing(
        self,
        detail: ListingDetail,
        filter_result: FilterResult,
        first_photo_hash: str | None,
        total_jpy: int,
    ) -> ListingRecord:
        """Insert or update by listing_id; first_seen_at and alert fields are kept."""
        ...

    def get_record(self, listing_id: str) -> ListingRecord | None: ...

    def records_by_seller(self, seller_hash: str) -> list[ListingRecord]:
        """Newest first_seen_at first."""
        ...

    def save_result(self, result: JudgeResult) -> None:
        """One per listing and stage; a repeat replaces. NotFound if the listing is unknown."""
        ...

    def get_stored(self, listing_id: str) -> StoredListing | None:
        """None if unknown or already stripped by purge."""
        ...


class WatchStore(Protocol):
    def put_watch(self, entry: WatchEntry, limit: int) -> None:
        """Insert or update. Over the limit, entries with the oldest added_at are removed."""
        ...

    def due_watches(self, now: datetime) -> list[WatchEntry]:
        """next_read_at <= now, oldest first."""
        ...

    def remove_watch(self, listing_id: str) -> None:
        """No error if absent."""
        ...

    def watch_count(self) -> int: ...


class PriceStore(Protocol):
    def add_sold(self, samples: Sequence[SoldSample]) -> int:
        """Returns how many were new; a known (listing_id, model_id) is ignored."""
        ...

    def sold_since(self, model_id: str, kind: PriceKind, since: datetime) -> list[SoldSample]:
        """sold_at >= since, newest first."""
        ...

    def save_usual(self, price: UsualPrice) -> None: ...

    def get_usual(self, model_id: str, kind: PriceKind) -> UsualPrice | None:
        """The latest saved one, with or without a median. None if never worked out."""
        ...


class AlertStore(Protocol):
    def create_alert(self, draft: AlertDraft) -> Alert:
        """State PENDING. If the listing already has a PENDING or SENDING alert, or a SENT one
        with the same or a lower total, that alert is returned instead: safe to repeat."""
        ...

    def mark_sending(self, alert_id: int, *, late: bool) -> None:
        """PENDING -> SENDING, committed before the network call. ValueError from other states."""
        ...

    def mark_pending(self, alert_id: int) -> None:
        """SENDING -> PENDING, only after NotDelivered."""
        ...

    def mark_sent(self, alert_id: int, message_id: int, at: datetime) -> None:
        """SENDING -> SENT; also sets the listing record's alerted_total_jpy and alerted_at."""
        ...

    def get_alert(self, alert_id: int) -> Alert | None: ...

    def pending_alerts(self) -> list[Alert]:
        """Oldest first."""
        ...

    def unknown_delivery_alerts(self) -> list[Alert]:
        """SENDING ones, oldest first."""
        ...

    def late_alerts_since(self, since: datetime) -> int: ...

    def add_feedback(self, alert_id: int, kind: FeedbackKind, at: datetime) -> None:
        """Repeat presses are harmless. MUTE also mutes the alert's model, in one transaction.
        NotFound if the alert is unknown."""
        ...

    def feedback_for(self, alert_id: int) -> list[Feedback]: ...


class SettingsStore(Protocol):
    def global_settings(self) -> GlobalSettings: ...

    def save_global_settings(self, settings: GlobalSettings) -> None: ...

    def model_settings(self, model_id: str) -> ModelSettings:
        """Defaults if no row exists."""
        ...

    def save_model_settings(self, settings: ModelSettings) -> None: ...

    def get_state(self, key: str) -> str | None:
        """Small pipeline state that must outlive a restart, e.g. `last_successful_poll_at`."""
        ...

    def set_state(self, key: str, value: str) -> None: ...


class Store(ListingStore, WatchStore, PriceStore, AlertStore, SettingsStore, Protocol):
    """Implemented by store on contracts/schema.sql. Every method is one transaction. Take the
    narrower protocol above when that is all you need."""

    def purge(self, now: datetime) -> PurgeReport:
        """For listings first seen over 30 days ago: delete description, photo URLs, verdicts and
        the watch entry, and blank the photo URL and risks of their alerts. Records, titles and
        prices stay. Sold samples over 90 days old go too. Safe to repeat."""
        ...

    def close(self) -> None: ...
