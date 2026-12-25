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
    Notice,
    Photo,
    PriceKind,
    PurgeReport,
    ReadStage,
    RequestCount,
    RereadEntry,
    SearchPage,
    SearchQuery,
    SetAside,
    SoldClass,
    SoldSample,
    SpendEntry,
    SpendScope,
    SpendTotals,
    StoredListing,
    UsualPrice,
    Watch,
    WatchSpec,
    WatchState,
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
        page, item page, photo. Raises RequestBudgetExhausted without waiting, and
        SourceBlocked while a block stands, whichever process met it."""
        ...

    def requests_today(self) -> RequestCount: ...

    def block(self, reason: str) -> None:
        """Stop every process that shares this limiter, also after a restart. Called by the source
        the moment it sees a block, before any clean-up that could fail."""
        ...

    def blocked_reason(self) -> str | None: ...

    def clear_block(self) -> None:
        """Only from ListingSource.clear_block, that is, only when the owner says so."""
        ...


class ListingSource(Protocol):
    """Implemented by source_mercari, the only code that may reach a Mercari host, photo servers
    included. It opens public pages in a normal browser: no login, no calls of its own to
    Mercari's internal API, no forged requests, nothing to get round a block.

    Read-only. Never retries. All methods raise SourceBlocked, SourceUnavailable, SourceChanged or
    RequestBudgetExhausted. SourceBlocked means "stop and tell the owner": after raising it once,
    the same source object raises it for every later call without sending anything. The pipeline
    makes no call at all while GlobalSettings.blocked_reason is set.

    "One request" in all limits is one page or photo opened by us, not the many files a browser
    fetches behind it. Pages are loaded with images blocked."""

    async def search(self, query: SearchQuery) -> SearchPage:
        """One page, newest first, one request. Auctions and shop products are left out. A SOLD
        search is also sorted by listing time. On a repeated first page, older listings may come
        from memory, with the observed_at of that time."""
        ...

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        """One request. None = deleted or never existed. A sold listing is still returned."""
        ...

    async def fetch_photo(self, url: str) -> Photo | None:
        """One request. `url` must come from a listing, and the source refuses other hosts with
        ValueError. None = gone."""
        ...

    def clear_block(self) -> None:
        """Forget an earlier SourceBlocked. Called by the pipeline when, and only when, the owner
        has cleared the block with `/pause off`; never automatically. Sends nothing."""
        ...

    async def close(self) -> None:
        """Free the browser. Safe to call twice; a later call may open it again."""
        ...


# --- filters, dedup, pricing ------------------------------------------------------------------


class ListingFilter(Protocol):
    """Implemented by filters. Pure and free: no I/O, same input gives same output. KeyError if
    `watch_id` is not in Targets. Look the target up on every call: the owner edits watches.

    The answers are those of contracts/matching.py and of nothing else, so that packs, their cases
    and the filter mean the same thing; the rules, with examples, are in that module. Drop reasons
    in order, first match wins: NOT_ON_SALE, NOT_FIXED_PRICE, PRICE_RANGE (outside every search of
    the target), CONDITION, SELLER_RATING, FAKE_WORD, SKIP_WORD, WRONG_MODEL."""

    def check_summary(self, listing: ListingSummary, watch_id: str) -> FilterResult:
        """Before opening. A search result shows little more than title and price, so condition,
        shipping and rating usually wait for check_detail."""
        ...

    def check_detail(self, listing: ListingDetail, watch_id: str) -> FilterResult:
        """After opening. This result is the one kept."""
        ...

    def classify_sold(self, listing: ListingSummary, watch_id: str) -> SoldClass | None:
        """For usual prices: contracts.matching.classify_sold. The listing counts for the model
        its own title names, not for the one searched, so a limited edition never enters the plain
        model's median."""
        ...


class Deduper(Protocol):
    """Implemented by dedup. Reads the store, never writes to it."""

    def is_seen(self, listing_id: str, watch_id: str) -> bool:
        """True once the listing was opened for this watch (Store.save_listing). Checked before
        opening."""
        ...

    def photo_hash(self, photo: Photo) -> str:
        """Perceptual, so that a re-upload of the same picture matches. ValueError if the bytes
        are not an image."""
        ...

    def check(
        self, listing: ListingDetail, watch_id: str, first_photo_hash: str | None, total_jpy: int
    ) -> DedupResult:
        """SEEN if this watch has opened it. Then only the seller's earlier listings that ALERTED
        count, whichever watch it was for, so overlapping watches do not alert twice:

        - same listing id or same normalised title: RELIST, or RELIST_CHEAPER if the total is 10%
          or more below the lowest total alerted for a match;
        - else same first photo: POSSIBLE_RELIST, which goes on;
        - else NEW."""
        ...


class PricingEngine(Protocol):
    """Implemented by pricing. Reads the switches and usual prices from the store, and the Target
    with its WatchRules by filter_result.watch_id, on every call. KeyError if that is gone."""

    def classify(
        self,
        filter_result: FilterResult,
        verdict: JudgeVerdict | None,
        *,
        unconfirmed: bool,
        second_read: bool = False,
    ) -> Classification:
        """The rules, all of them applied:

        rejected   item_kind anything but PRODUCT or UNCLEAR; authenticity FAKE; or the filter
                   dropped it.
        junk       filter mark; works NO or UNTESTED; or works UNCLEAR with missing_parts. The
                   verdict cannot clear a filter mark, with one exception: a mark that rests only
                   on words that may just mean "no returns" (FilterResult.as_is) is cleared when
                   the SECOND read (`second_read`, not `unconfirmed`) says item_kind PRODUCT,
                   works YES, damage NONE or MINOR, no missing_parts, confidence not LOW, photos
                   not UNUSABLE and no instructions_in_listing. A risk line then says that the
                   seller sells it as junk. The first read never clears a mark.
        mods       the filter's kinds, then the verdict's alterations (or "altered" if it says YES
                   and names none). The verdict cannot clear a mark. Being a variant or an import
                   (ProductModel.flag) is never a mod.
        bundle     filter mark or verdict; also a lot (verdict.units above 1).
        unclear    no verdict; unconfirmed; works, damage, authenticity or item_kind UNCLEAR;
                   works NOT_APPLICABLE although Target.can_be_tested is true; authenticity
                   SUSPECT; altered SUSPECTED; damage MAJOR; photos UNUSABLE; confidence LOW;
                   instructions_in_listing; verdict.model_id None or not in this target; the
                   verdict and the filter name models with different price models (an edition with
                   its own price differs from its base, an import priced as the base does not);
                   authenticity GENUINE, altered NO or damage NONE although signs of it are listed;
                   must_haves UNCLEAR, or NONE_ASKED although the watch asks for some; or the
                   model says check_yourself.
        model_id   verdict's if it is in this target, else the filter's.
        """
        ...

    def decide(self, deal: DealInput) -> DealDecision:
        """Outcomes in order, first match wins: REJECTED, UNKNOWN_MODEL, SWITCHED_OFF (when
        contracts.rules.excluded_by gives a reason), MUTED (the model or its price model is in
        muted_models), then price.

        If a verdict calls it the product but nobody names the model, it is taken for the wanted
        base model with the lowest usual price (without any, for one that has a max price), is
        unclear, and a risk line says so. UNKNOWN_MODEL is left for when there is no such model or
        no verdict.

        Prices and max prices are those of Target.price_model(model_id): the model itself, or the
        base model for a variant with pricing "base". A variant with pricing "own" is never
        compared with the base price; until it has 8 sales it can alert only on its own max price.
        Junk is compared with the JUNK usual price, all else with NORMAL. Junk without a JUNK median
        is compared with JUNK_PERCENT of the NORMAL one: that is `worth_jpy`, `usual` is then the
        NORMAL price and a risk line says so. The max price is contracts.rules.owner_max_jpy.
        `percent_below` is from `worth_jpy`. ALERT if total <= percent_of_usual (default 70%) OR
        total <= max. Otherwise NOT_ENOUGH_DATA if there is no median, else TOO_EXPENSIVE. `risks`
        includes ProductModel.flag and unconfirmed must-haves.

        Lots: with verdict.units above 1 the usual price is taken `units` times, and the owner's
        max is held against the price per unit (rules.unit_total_jpy). The verdict describes the
        worst unit, so a lot with one unit that fails or was not tested is junk, every unit of
        it. A risk line says that it is a lot and what one unit costs.

        Extras: each of verdict.extras that the target knows and that has a NORMAL usual price
        adds rules.EXTRA_PERCENT of it to `worth_jpy`, once, with a risk line. Without a usual
        price for the unit they add nothing, and an extra sold alone is REJECTED like any
        accessory."""
        ...

    def record_sold(self, samples: Sequence[SoldSample]) -> None:
        """Store samples; repeats of a listing_id are ignored."""
        ...

    def refresh(self, model_id: str) -> tuple[UsualPrice, UsualPrice]:
        """Work out and save (NORMAL, JUNK) for one model. Called daily after record_sold, for each
        of PriceJob.refresh. Samples without a title (None: read before titles were kept) count
        only while fewer than deal.min_sales others are in the window."""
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
        """Reserve the worst case (all input plus max_output_tokens), call, settle. At most
        max_parallel_calls (2) at once ON THIS MACHINE, over all processes, because the key is
        shared; backs off on 429. When it is unknown whether a call was billed (timeout), the
        reservation stays. Raises BudgetExceeded, AIUnavailable, AIBadResponse."""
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
        model_id is not in the target comes back as None. Raises like PaidAI.complete. Does not
        save anything but the ledger entry.

        The target comes from Targets by filter_result.watch_id on every call; KeyError if it is
        gone. The system prompt names no product. What the product is, its models, signs and
        faults, and the owner's must_have go into trusted_text, as far as the target has them."""
        ...


class WatchParser(Protocol):
    """Implemented by judge, called by telegram."""

    async def propose(self, text: str, current: WatchSpec | None) -> WatchSpec:
        """Turn the owner's sentence into a watch, or into an edited copy of `current`. Is told
        the ids, names and models of the packs, and sets pack_id if one fits. Uses
        PaidAI (first-read model, purpose "watch_text", schema contracts.verdict.WATCH_JSON_SCHEMA)
        with the sentence as trusted_text. Saves nothing: the owner confirms first. Raises like
        PaidAI.complete; AIBadResponse also when the answer is not a valid WatchSpec or names an
        unknown pack or model.

        Conventions: phrases are what Japanese sellers write (brand and model number, at most 3).
        "under 15,000" sets price_max_jpy AND max_total_jpy, so nothing dearer alerts and anything
        in range does. Colour, box and the like go to must_have, in the owner's words. What the
        sentence does not mention keeps its default or its current value."""
        ...


# --- telegram ---------------------------------------------------------------------------------


class Notifier(Protocol):
    """Implemented by telegram, called by pipeline. Writes only to the owner's chat."""

    async def send_alert(self, alert: Alert, photo: Photo | None, *, silent: bool = False) -> int:
        """Return Telegram's message id. `silent` (quiet hours) = delivered without a sound. Sends
        the image bytes, never the photo URL (Telegram would fetch it from Mercari). Does not
        touch the store. Raises NotDelivered or DeliveryUnknown."""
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
        every other chat and user without replying. Writes watches, settings and feedback straight
        to the store; everyone reads them afresh for each decision.

        Button data (64 bytes at most): `v1:g:<alert_id>`, `v1:b:<alert_id>`, `v1:m:<alert_id>`.

        Buttons and commands about watches: README, "Telegram". Their button data is
        telegram's own business; it starts with `w:`."""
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
        """Insert or update by (listing_id, filter_result.watch_id); first_seen_at and alert fields
        are kept."""
        ...

    def get_record(self, listing_id: str, watch_id: str) -> ListingRecord | None: ...

    def records_by_seller(self, seller_hash: str) -> list[ListingRecord]:
        """Of all watches, newest first_seen_at first."""
        ...

    def save_result(self, result: JudgeResult) -> None:
        """One per listing, watch and stage; a repeat replaces. NotFound if the listing is unknown
        for this watch."""
        ...

    def get_stored(self, listing_id: str, watch_id: str) -> StoredListing | None:
        """None if unknown or already stripped by purge."""
        ...

    def unalerted(self, watch_id: str) -> list[str]:
        """Listing ids of this watch's records that never alerted, have no alert row and are not
        on the re-read list. Newest first_seen_at first. After an edit they may deserve another
        look: see README, Edits."""
        ...

    def forget(self, listing_id: str, watch_id: str) -> None:
        """Delete one such record with its content and verdicts, so that the listing counts as
        unseen again. Does nothing if it is absent, has an alert row or is on the re-read list."""
        ...

    def set_aside(self, entries: Sequence[SetAside]) -> None:
        """Insert or replace by (listing_id, watch_id). No listing record is needed."""
        ...

    def asides(
        self, *, watch_id: str | None = None, listing_ids: Sequence[str] | None = None
    ) -> list[SetAside]:
        """Those of one watch, of these listings, or both; the cheapest first."""
        ...


class RereadStore(Protocol):
    """The re-read list, keyed by (listing_id, watch_id)."""

    def put_reread(self, entry: RereadEntry, limit: int) -> None:
        """Insert or update; NotFound if the listing is unknown. Over the limit, the watch with the
        most entries loses its one with the oldest added_at, until it fits: a broad watch cannot
        push the others out."""
        ...

    def due_rereads(self, now: datetime) -> list[RereadEntry]:
        """next_read_at <= now, oldest first."""
        ...

    def reread_entries(self, watch_id: str) -> list[RereadEntry]:
        """All entries of one watch, due or not, oldest added_at first."""
        ...

    def remove_reread(self, listing_id: str, watch_id: str) -> None:
        """No error if absent."""
        ...

    def reread_count(self) -> int: ...


class PriceStore(Protocol):
    def add_sold(self, samples: Sequence[SoldSample]) -> int:
        """Returns how many were new. A known (listing_id, model_id) keeps what it has, but takes
        the title if it had none (None): it has then been checked by the rules of today."""
        ...

    def drop_sold(self, listing_ids: Sequence[str], model_ids: Sequence[str]) -> int:
        """Delete the samples of these listings under these models: read again, they no longer
        count. Returns how many there were."""
        ...

    def sold_since(self, model_id: str, kind: PriceKind, since: datetime) -> list[SoldSample]:
        """seen_sold_at >= since, newest first."""
        ...

    def save_usual(self, price: UsualPrice) -> None: ...

    def get_usual(self, model_id: str, kind: PriceKind) -> UsualPrice | None:
        """The latest saved one, with or without a median. None if never worked out."""
        ...


class AlertStore(Protocol):
    def create_alert(self, draft: AlertDraft) -> Alert:
        """State PENDING. NotFound if the listing is unknown for this watch. If the listing already
        has a PENDING alert, or a SENDING or SENT one with the same or a lower total, for
        whichever watch, that alert is returned instead: safe to repeat. CANCELLED ones do not
        count. So an alert whose delivery is unknown does not hold back a later price drop."""
        ...

    def mark_sending(self, alert_id: int, *, late: bool) -> None:
        """PENDING -> SENDING, committed before the network call. ValueError from other states."""
        ...

    def mark_pending(self, alert_id: int) -> None:
        """SENDING -> PENDING, only after NotDelivered. If a cheaper alert for the listing is
        PENDING by now, this one becomes CANCELLED instead: the cheaper one says it all."""
        ...

    def cancel_alert(self, alert_id: int) -> None:
        """PENDING -> CANCELLED. ValueError from other states."""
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
        """Repeat presses are harmless. MUTE also, in the same transaction, adds the alert's model
        to muted_models of a watch with a pack, or sets an ACTIVE watch without one PAUSED.
        NotFound if the alert is unknown."""
        ...

    def feedback_for(self, alert_id: int) -> list[Feedback]: ...


class SettingsStore(Protocol):
    def global_settings(self) -> GlobalSettings: ...

    def save_global_settings(self, settings: GlobalSettings) -> None: ...

    def get_state(self, key: str) -> str | None:
        """Small pipeline state that must outlive a restart, e.g. `last_successful_poll_at`."""
        ...

    def set_state(self, key: str, value: str) -> None: ...


class WatchStore(Protocol):
    """The owner's watches. Every change here also raises watches_revision."""

    def watches(self) -> list[Watch]:
        """All of them, DELETED included, by number."""
        ...

    def add_watch(self, spec: WatchSpec) -> Watch:
        """ACTIVE, with the next free id w1, w2..."""
        ...

    def update_watch(self, watch_id: str, spec: WatchSpec, expected_revision: int) -> Watch:
        """Replace the spec; an unchanged one changes nothing. StaleWatch if the revision has moved
        on, NotFound if unknown. If `phrases` or `pack_id` change it may be another product: the
        same transaction deletes the watch's re-read entries and, filed under the watch's own id,
        sold samples and usual prices. Prices of pack models stay."""
        ...

    def set_watch_state(self, watch_id: str, state: WatchState) -> Watch:
        """Safe to repeat. DELETED also deletes the watch's re-read entries; nothing else. A
        deleted watch can be made ACTIVE again. NotFound if unknown."""
        ...

    def watches_revision(self) -> int:
        """Cheap: called on every lookup in Targets."""
        ...


class Store(
    WatchStore,
    ListingStore,
    RereadStore,
    PriceStore,
    AlertStore,
    SettingsStore,
    Protocol,
):
    """Implemented by store on contracts/schema.sql. Every method is one transaction and may also
    raise StoreError. Take a narrower protocol above when that is all you need."""

    def purge(self, now: datetime) -> PurgeReport:
        """For listings first seen over 30 days ago: delete description, photo URLs, verdicts and
        the re-read entry, and blank the photo URL and risks of their alerts; their mods, which
        may quote the listing, become ("altered",). Titles, which may name a buyer, become "" in
        records and alerts. Records and prices stay. Sold samples over 90 days old go too, and
        what was set aside over 30 days ago. Safe to repeat."""
        ...

    def close(self) -> None: ...
