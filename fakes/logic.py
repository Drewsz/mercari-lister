"""Fake filter, dedup and pricing. Simple stand-ins that follow the documented rules."""

import hashlib
import io
from collections.abc import Mapping, Sequence
from datetime import timedelta
from statistics import median

from PIL import Image, UnidentifiedImageError

from contracts.config import Config
from contracts.interfaces import Clock, Store
from contracts.matching import classify_sold, filter_listing
from contracts.models import (
    Altered,
    Authenticity,
    Classification,
    Confidence,
    Damage,
    DealDecision,
    DealInput,
    DealReason,
    DedupResult,
    DedupStatus,
    FilterResult,
    ItemKind,
    JudgeVerdict,
    ListingDetail,
    ListingSummary,
    MustHaves,
    Outcome,
    Photo,
    PhotoQuality,
    PriceKind,
    SoldClass,
    SoldSample,
    UsualPrice,
    Works,
)
from contracts.packs import Target
from contracts.rules import (
    EXTRA_PERCENT,
    excluded_by,
    fell_enough,
    is_below_usual,
    owner_max_jpy,
    percent_below,
    total_price_jpy,
    unit_total_jpy,
)


class FakeFilter:
    """The shared matching rules and nothing else."""

    def __init__(self, targets: Mapping[str, Target]) -> None:
        self._targets = targets

    def check_summary(self, listing: ListingSummary, watch_id: str) -> FilterResult:
        return filter_listing(self._targets[watch_id], listing, title_only=True)

    def check_detail(self, listing: ListingDetail, watch_id: str) -> FilterResult:
        return filter_listing(self._targets[watch_id], listing)

    def classify_sold(self, listing: ListingSummary, watch_id: str) -> SoldClass | None:
        return classify_sold(self._targets[watch_id], listing)


class FakeDeduper:
    """Follows the relist rule; the photo hash is exact on pixels instead of perceptual."""

    def __init__(self, store: Store, config: Config) -> None:
        self._store = store
        self._deal = config.deal

    def is_seen(self, listing_id: str, watch_id: str) -> bool:
        return self._store.get_record(listing_id, watch_id) is not None

    def photo_hash(self, photo: Photo) -> str:
        try:
            with Image.open(io.BytesIO(photo.content)) as image:
                pixels = image.convert("L").resize((16, 16)).tobytes()
        except UnidentifiedImageError:
            raise ValueError("not an image") from None
        return hashlib.sha256(pixels).hexdigest()[:16]

    def check(
        self, listing: ListingDetail, watch_id: str, first_photo_hash: str | None, total_jpy: int
    ) -> DedupResult:
        if self.is_seen(listing.listing_id, watch_id):
            return DedupResult(status=DedupStatus.SEEN)
        alerted = [
            (r.alerted_total_jpy, r)
            for r in self._store.records_by_seller(listing.seller_hash)
            if r.alerted_total_jpy is not None
        ]
        same = [
            (total, r.listing_id)
            for total, r in alerted
            if r.listing_id == listing.listing_id
            or "".join(r.title.split()) == "".join(listing.title.split())
        ]
        if same:
            lowest, match = min(same)
            cheaper = fell_enough(total_jpy, lowest, self._deal)
            status = DedupStatus.RELIST_CHEAPER if cheaper else DedupStatus.RELIST
            return DedupResult(status=status, matched_listing_id=match)
        for _, r in alerted:
            if first_photo_hash is not None and r.first_photo_hash == first_photo_hash:
                return DedupResult(
                    status=DedupStatus.POSSIBLE_RELIST, matched_listing_id=r.listing_id
                )
        return DedupResult(status=DedupStatus.NEW)


class FakePricing:
    """The deal rule as written in PricingEngine. Seed usual prices with `set_usual`."""

    def __init__(
        self, store: Store, targets: Mapping[str, Target], config: Config, clock: Clock
    ) -> None:
        self._store = store
        self._targets = targets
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
        self,
        filter_result: FilterResult,
        verdict: JudgeVerdict | None,
        *,
        unconfirmed: bool,
        second_read: bool = False,
    ) -> Classification:
        f, v = filter_result, verdict
        target = self._targets[f.watch_id]
        if v is None:
            model = target.model(f.model_id or "")
            return Classification(
                rejected=not f.passed,
                reject_reason=f.drop_reason,
                junk=f.junk,
                mods=f.mods,
                bundle=f.bundle,
                unclear=True,
                model_id=model.id if model else None,
            )
        reason: str | None = f.drop_reason
        if v.item_kind not in (ItemKind.PRODUCT, ItemKind.UNCLEAR):
            reason = v.item_kind
        elif v.authenticity is Authenticity.FAKE:
            reason = "fake"
        named = target.model(v.model_id or "")
        model = named or target.model(f.model_id or "")
        titled = target.model(f.model_id or "")
        differ = (
            named is not None
            and titled is not None
            and target.price_model(named.id) != target.price_model(titled.id)
        )
        unclear = (
            unconfirmed
            or differ
            or (v.damage_level is Damage.NONE and bool(v.damage))
            or (v.authenticity is Authenticity.GENUINE and bool(v.fake_signs))
            or (v.altered is Altered.NO and bool(v.alterations))
            or named is None
            or bool(model and model.check_yourself)
            or v.item_kind is ItemKind.UNCLEAR
            or v.works is Works.UNCLEAR
            or (v.works is Works.NOT_APPLICABLE and target.can_be_tested is True)
            or v.damage_level in (Damage.MAJOR, Damage.UNCLEAR)
            or v.authenticity in (Authenticity.SUSPECT, Authenticity.UNCLEAR)
            or v.altered is Altered.SUSPECTED
            or v.photo_quality is PhotoQuality.UNUSABLE
            or v.confidence is Confidence.LOW
            or v.instructions_in_listing
            or v.must_haves is MustHaves.UNCLEAR
            or (bool(target.rules.must_have) and v.must_haves is MustHaves.NONE_ASKED)
        )
        found = v.alterations or (("altered",) if v.altered is Altered.YES else ())
        sold_as_is = (
            f.as_is
            and second_read
            and not unconfirmed
            and v.item_kind is ItemKind.PRODUCT
            and v.works is Works.YES
            and v.damage_level in (Damage.NONE, Damage.MINOR)
            and not v.missing_parts
            and v.confidence is not Confidence.LOW
            and v.photo_quality is not PhotoQuality.UNUSABLE
            and not v.instructions_in_listing
        )
        return Classification(
            rejected=reason is not None,
            reject_reason=reason,
            junk=(f.junk and not sold_as_is) or v.works in (Works.NO, Works.UNTESTED),
            mods=tuple(dict.fromkeys((*f.mods, *found))),
            bundle=f.bundle or v.bundle or v.units > 1,
            unclear=unclear,
            model_id=model.id if model else None,
        )

    def decide(self, deal: DealInput) -> DealDecision:
        kind_of = self.classify(
            deal.filter_result,
            deal.verdict,
            unconfirmed=deal.unconfirmed,
            second_read=deal.second_read,
        )
        total = total_price_jpy(deal.listing, self._deal)
        units = deal.verdict.units if deal.verdict else 1

        def done(outcome: Outcome, **more: object) -> DealDecision:
            fields = {"usual": None, "owner_max_jpy": None} | more
            return DealDecision.model_validate(
                {"outcome": outcome, "classification": kind_of, "total_jpy": total} | fields
            )

        if kind_of.rejected:
            return done(Outcome.REJECTED)
        if kind_of.model_id is None:
            return done(Outcome.UNKNOWN_MODEL)
        target = self._targets[deal.filter_result.watch_id]
        rules = target.rules
        switches = self._store.global_settings()
        if why := excluded_by(kind_of, deal.verdict, rules, switches):
            return done(Outcome.SWITCHED_OFF, excluded_by=why)
        model = target.model(kind_of.model_id)
        assert model is not None  # noqa: S101 - classify only names models of this target
        price_model = target.price_model(model.id)
        if {model.id, price_model} & set(rules.muted_models):
            return done(Outcome.MUTED)
        kind = PriceKind.JUNK if kind_of.junk else PriceKind.NORMAL
        usual = self._store.get_usual(price_model, kind)
        middle = usual.median_jpy if usual else None
        limit = owner_max_jpy(rules, price_model, junk=kind_of.junk)
        reasons = []
        percent = rules.percent_of_usual
        one, added = middle, 0
        for extra_id in dict.fromkeys(deal.verdict.extras if deal.verdict else ()):
            its = self._store.get_usual(extra_id, PriceKind.NORMAL)
            if target.addon(extra_id) and its and its.median_jpy is not None:
                added += its.median_jpy * EXTRA_PERCENT // 100
        middle = None if one is None else one * units + added
        if middle is not None and is_below_usual(total, middle, self._deal, percent):
            reasons.append(DealReason.BELOW_USUAL)
        if limit is not None and unit_total_jpy(total, units) <= limit:
            reasons.append(DealReason.BELOW_MAX)
        risks = [model.flag] if model.flag else []
        if deal.filter_result.junk and not kind_of.junk:
            risks.append("seller sells it as junk (no returns); read as working")
        if deal.verdict is not None:
            v = deal.verdict
            risks += [*v.damage, *(f"missing: {p}" for p in v.missing_parts), *v.fake_signs]
            risks += v.alterations
            if v.must_haves is MustHaves.UNCLEAR:
                risks += [f"not confirmed: {x}" for x in v.unmet]
        outcome = Outcome.TOO_EXPENSIVE
        if reasons:
            outcome = Outcome.ALERT
        elif middle is None:
            outcome = Outcome.NOT_ENOUGH_DATA
        return done(
            outcome,
            usual=usual,
            worth_jpy=middle,
            units=units,
            unit_worth_jpy=one,
            extras_jpy=added if middle is not None else 0,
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
            samples = self._store.sold_since(model_id, kind, since)
            checked = [s for s in samples if s.title is not None]
            samples = checked if len(checked) >= self._deal.min_sales else samples
            totals = [s.total_jpy for s in samples]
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
