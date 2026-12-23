"""Fake filter, dedup and pricing. Simple stand-ins that follow the documented rules."""

import hashlib
import io
from collections.abc import Mapping, Sequence
from datetime import timedelta
from statistics import median

from PIL import Image, UnidentifiedImageError

from contracts.config import Config
from contracts.interfaces import Clock, Store
from contracts.matching import reference_result
from contracts.models import (
    Authenticity,
    Classification,
    Confidence,
    Damage,
    DealDecision,
    DealInput,
    DealReason,
    DedupResult,
    DedupStatus,
    DropReason,
    FilterResult,
    ItemKind,
    JudgeVerdict,
    ListingDetail,
    ListingStatus,
    ListingSummary,
    ModKind,
    Outcome,
    Photo,
    PhotoQuality,
    PriceKind,
    Reshell,
    SoldClass,
    SoldSample,
    UsualPrice,
    Works,
)
from contracts.packs import Pack
from contracts.rules import fell_enough, is_below_usual, percent_below, total_price_jpy


class FakeFilter:
    """Uses the shared matching rules. The real one adds little: see the filters row in README."""

    def __init__(self, packs: Mapping[str, Pack]) -> None:
        self._packs = packs

    def check_summary(self, listing: ListingSummary, pack_id: str) -> FilterResult:
        pack = self._packs[pack_id]
        return reference_result(pack, listing.title, "", listing.price_jpy, listing.status)

    def check_detail(self, listing: ListingDetail, pack_id: str) -> FilterResult:
        pack = self._packs[pack_id]
        return reference_result(
            pack, listing.title, listing.description, listing.price_jpy, listing.status
        )

    def classify_sold(self, listing: ListingSummary, pack_id: str) -> SoldClass | None:
        pack = self._packs[pack_id]
        if listing.status is not ListingStatus.SOLD:
            return None
        f = reference_result(pack, listing.title, "", listing.price_jpy, ListingStatus.ON_SALE)
        dropped = f.drop_reason not in (None, DropReason.PRICE_RANGE)
        if dropped or f.modded or f.bundle or f.model_id is None:
            return None
        if pack.price_model(f.model_id) != f.model_id:
            return None
        return SoldClass(model_id=f.model_id, kind=PriceKind.JUNK if f.junk else PriceKind.NORMAL)


class FakeDeduper:
    """Follows the relist rule; the photo hash is exact on pixels instead of perceptual."""

    def __init__(self, store: Store, config: Config) -> None:
        self._store = store
        self._deal = config.deal

    def is_seen(self, listing_id: str) -> bool:
        return self._store.get_record(listing_id) is not None

    def photo_hash(self, photo: Photo) -> str:
        try:
            with Image.open(io.BytesIO(photo.content)) as image:
                pixels = image.convert("L").resize((16, 16)).tobytes()
        except UnidentifiedImageError:
            raise ValueError("not an image") from None
        return hashlib.sha256(pixels).hexdigest()[:16]

    def check(
        self, listing: ListingDetail, first_photo_hash: str | None, total_jpy: int
    ) -> DedupResult:
        if self.is_seen(listing.listing_id):
            return DedupResult(status=DedupStatus.SEEN)
        same = [
            (r.alerted_total_jpy, r.listing_id)
            for r in self._store.records_by_seller(listing.seller_hash)
            if r.alerted_total_jpy is not None
            and (
                (first_photo_hash is not None and r.first_photo_hash == first_photo_hash)
                or "".join(r.title.split()) == "".join(listing.title.split())
            )
        ]
        if not same:
            return DedupResult(status=DedupStatus.NEW)
        lowest, match = min(same)
        cheaper = fell_enough(total_jpy, lowest, self._deal)
        status = DedupStatus.RELIST_CHEAPER if cheaper else DedupStatus.RELIST
        return DedupResult(status=status, matched_listing_id=match)


def ids(pack: Pack) -> list[str]:
    return [m.id for m in pack.models]


class FakePricing:
    """The deal rule as written in PricingEngine. Seed usual prices with `set_usual`."""

    def __init__(
        self, store: Store, packs: Mapping[str, Pack], config: Config, clock: Clock
    ) -> None:
        self._store = store
        self._models = {m.id: m for p in packs.values() for m in p.models}
        self._price_model = {i: p.price_model(i) for p in packs.values() for i in ids(p)}
        self._deal = config.deal
        self._clock = clock

    def set_usual(
        self, model_id: str, median_jpy: int | None, kind: PriceKind = PriceKind.NORMAL
    ) -> None:
        price = UsualPrice(
            model_id=model_id,
            kind=kind,
            median_jpy=median_jpy,
            sample_count=0 if median_jpy is None else 20,
            computed_at=self._clock.now(),
        )
        self._store.save_usual(price)

    def classify(
        self, filter_result: FilterResult, verdict: JudgeVerdict | None, *, unconfirmed: bool
    ) -> Classification:
        f, v = filter_result, verdict
        if v is None:
            model = self._models.get(f.model_id or "")
            return Classification(
                rejected=not f.passed,
                reject_reason=f.drop_reason,
                junk=f.junk,
                mod_kinds=f.mod_kinds,
                bundle=f.bundle,
                unclear=True,
                model_id=model.id if model else None,
            )
        reason: str | None = f.drop_reason
        if v.item_kind not in (ItemKind.CONSOLE, ItemKind.UNCLEAR):
            reason = v.item_kind
        elif v.authenticity is Authenticity.FAKE:
            reason = "fake"
        named = self._models.get(v.model_id or "")
        model = named or self._models.get(f.model_id or "")
        unclear = (
            unconfirmed
            or named is None
            or bool(model and model.check_yourself)
            or v.item_kind is ItemKind.UNCLEAR
            or v.works is Works.UNCLEAR
            or v.damage_level in (Damage.MAJOR, Damage.UNCLEAR)
            or v.authenticity in (Authenticity.SUSPECT, Authenticity.UNCLEAR)
            or v.reshell is Reshell.SUSPECTED
            or v.photo_quality is PhotoQuality.UNUSABLE
            or v.confidence is Confidence.LOW
            or v.instructions_in_listing
        )
        kinds = set(f.mod_kinds)
        if v.reshell is Reshell.YES or v.mods:
            kinds.add(ModKind.HARDWARE)
        if v.firmware_modded:
            kinds.add(ModKind.FIRMWARE)
        return Classification(
            rejected=reason is not None,
            reject_reason=reason,
            junk=f.junk or v.works in (Works.NO, Works.UNTESTED),
            mod_kinds=tuple(k for k in ModKind if k in kinds),
            bundle=f.bundle or v.bundle,
            unclear=unclear,
            model_id=model.id if model else None,
        )

    def decide(self, deal: DealInput) -> DealDecision:
        kind_of = self.classify(deal.filter_result, deal.verdict, unconfirmed=deal.unconfirmed)
        total = total_price_jpy(deal.listing, self._deal)

        def done(outcome: Outcome, **more: object) -> DealDecision:
            fields = {"usual": None, "owner_max_jpy": None} | more
            return DealDecision.model_validate(
                {"outcome": outcome, "classification": kind_of, "total_jpy": total} | fields
            )

        if kind_of.rejected:
            return done(Outcome.REJECTED)
        if kind_of.model_id is None:
            return done(Outcome.UNKNOWN_MODEL)
        settings = self._store.global_settings()
        if (kind_of.junk and not settings.junk_on) or (kind_of.modded and not settings.modded_on):
            return done(Outcome.SWITCHED_OFF)
        spec = self._models[kind_of.model_id]
        price_model = self._price_model[spec.id]
        mine = self._store.model_settings(price_model)
        if mine.muted or self._store.model_settings(spec.id).muted:
            return done(Outcome.MUTED)
        kind = PriceKind.JUNK if kind_of.junk else PriceKind.NORMAL
        usual = self._store.get_usual(price_model, kind)
        middle = usual.median_jpy if usual else None
        limit = mine.max_junk_jpy if kind_of.junk else mine.max_normal_jpy
        reasons = []
        if middle is not None and is_below_usual(total, middle, self._deal):
            reasons.append(DealReason.BELOW_USUAL)
        if limit is not None and total <= limit:
            reasons.append(DealReason.BELOW_MAX)
        risks = [spec.flag] if spec.flag else []
        if deal.verdict is not None:
            v = deal.verdict
            risks += [*v.damage, *(f"missing: {p}" for p in v.missing_parts), *v.fake_signs]
            risks += [*v.mods, *(["custom firmware"] if v.firmware_modded else [])]
        outcome = Outcome.TOO_EXPENSIVE
        if reasons:
            outcome = Outcome.ALERT
        elif middle is None:
            outcome = Outcome.NOT_ENOUGH_DATA
        return done(
            outcome,
            usual=usual,
            owner_max_jpy=limit,
            reasons=tuple(reasons),
            percent_below=percent_below(total, middle) if middle else None,
            risks=tuple(risks),
        )

    def record_sold(self, samples: Sequence[SoldSample]) -> None:
        self._store.add_sold(samples)

    def refresh(self, model_id: str) -> tuple[UsualPrice, UsualPrice]:
        now = self._clock.now()
        since = now - timedelta(days=self._deal.sold_window_days)

        def work_out(kind: PriceKind) -> UsualPrice:
            totals = [s.total_jpy for s in self._store.sold_since(model_id, kind, since)]
            enough = len(totals) >= self._deal.min_sales
            price = UsualPrice(
                model_id=model_id,
                kind=kind,
                median_jpy=int(median(totals)) if enough else None,
                sample_count=len(totals),
                computed_at=now,
            )
            self._store.save_usual(price)
            return price

        return work_out(PriceKind.NORMAL), work_out(PriceKind.JUNK)
