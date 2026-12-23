"""PricingEngine. The rules are written out in contracts/interfaces.py."""

from collections.abc import Mapping, Sequence
from datetime import timedelta

from contracts.config import Config
from contracts.interfaces import Clock, PricingEngine, Store
from contracts.models import (
    Classification,
    DealDecision,
    DealInput,
    DealReason,
    FilterResult,
    JudgeVerdict,
    ModKind,
    Outcome,
    PriceKind,
    SoldSample,
    UsualPrice,
    Works,
)
from contracts.packs import Pack, PackModel
from contracts.rules import is_below_usual, percent_below, total_price_jpy
from dealfinder.pricing import reading


def create_pricing(
    store: Store, packs: Mapping[str, Pack], config: Config, clock: Clock
) -> PricingEngine:
    return Engine(store, packs, config, clock)


def median_jpy(totals: Sequence[int]) -> int:
    """Whole yen; with an even count the mean of the middle two, rounded down. No floats."""
    ordered = sorted(totals)
    upper = len(ordered) // 2
    lower = (len(ordered) - 1) // 2
    return (ordered[lower] + ordered[upper]) // 2


class Engine:
    def __init__(
        self, store: Store, packs: Mapping[str, Pack], config: Config, clock: Clock
    ) -> None:
        self._store = store
        self._deal = config.deal
        self._clock = clock
        self._models = {m.id: m for p in packs.values() for m in p.models}
        self._price_model = {m.id: p.price_model(m.id) for p in packs.values() for m in p.models}

    def classify(
        self, filter_result: FilterResult, verdict: JudgeVerdict | None, *, unconfirmed: bool
    ) -> Classification:
        f, v = filter_result, verdict
        named = self._find(v.model_id) if v else None
        model = named or self._find(f.model_id)
        reason = reading.reject_reason(f, v)
        # Marks are only ever added to: what the filter found, the verdict cannot take away.
        kinds = set(f.mod_kinds) | reading.mod_kinds(v)
        return Classification(
            rejected=reason is not None,
            reject_reason=reason,
            junk=f.junk or (v is not None and v.works in (Works.NO, Works.UNTESTED)),
            mod_kinds=tuple(k for k in ModKind if k in kinds),
            unclear=bool(
                unconfirmed
                or (v is not None and named is None)
                or (model is not None and model.check_yourself)
                or reading.doubts(v)
            ),
            bundle=f.bundle or (v is not None and v.bundle),
            model_id=model.id if model else None,
        )

    def decide(self, deal: DealInput) -> DealDecision:
        unit = self.classify(deal.filter_result, deal.verdict, unconfirmed=deal.unconfirmed)
        total = total_price_jpy(deal.listing, self._deal)
        model = self._find(unit.model_id)

        def stopped(outcome: Outcome) -> DealDecision:
            return DealDecision(
                outcome=outcome,
                classification=unit,
                total_jpy=total,
                usual=None,
                owner_max_jpy=None,
            )

        if unit.rejected:
            return stopped(Outcome.REJECTED)
        if model is None:
            return stopped(Outcome.UNKNOWN_MODEL)
        switches = self._store.global_settings()
        if (unit.junk and not switches.junk_on) or (unit.modded and not switches.modded_on):
            return stopped(Outcome.SWITCHED_OFF)
        price_model = self._price_model[model.id]
        if any(self._store.model_settings(m).muted for m in {model.id, price_model}):
            return stopped(Outcome.MUTED)

        settings = self._store.model_settings(price_model)
        kind = PriceKind.JUNK if unit.junk else PriceKind.NORMAL
        owner_max = settings.max_junk_jpy if unit.junk else settings.max_normal_jpy
        usual = self._store.get_usual(price_model, kind)
        median = usual.median_jpy if usual else None

        reasons = []
        if median is not None and is_below_usual(total, median, self._deal):
            reasons.append(DealReason.BELOW_USUAL)
        if owner_max is not None and total <= owner_max:
            reasons.append(DealReason.BELOW_MAX)
        if reasons:
            outcome = Outcome.ALERT
        else:
            outcome = Outcome.NOT_ENOUGH_DATA if median is None else Outcome.TOO_EXPENSIVE
        return DealDecision(
            outcome=outcome,
            classification=unit,
            total_jpy=total,
            usual=usual,
            owner_max_jpy=owner_max,
            reasons=tuple(reasons),
            percent_below=percent_below(total, median) if median else None,  # a median of 0: None
            risks=reading.risks(model, unit, deal.verdict, unconfirmed=deal.unconfirmed),
        )

    def record_sold(self, samples: Sequence[SoldSample]) -> None:
        self._store.add_sold(samples)

    def refresh(self, model_id: str) -> tuple[UsualPrice, UsualPrice]:
        """ValueError for an unknown model, or a variant priced like its base model."""
        if self._price_model.get(model_id) != model_id:
            raise ValueError(f"{model_id} has no usual price of its own")
        return self._work_out(model_id, PriceKind.NORMAL), self._work_out(model_id, PriceKind.JUNK)

    def _work_out(self, model_id: str, kind: PriceKind) -> UsualPrice:
        now = self._clock.now()
        since = now - timedelta(days=self._deal.sold_window_days)
        totals = [s.total_jpy for s in self._store.sold_since(model_id, kind, since)]
        price = UsualPrice(
            model_id=model_id,
            kind=kind,
            median_jpy=median_jpy(totals) if len(totals) >= self._deal.min_sales else None,
            sample_count=len(totals),
            computed_at=now,
        )
        self._store.save_usual(price)
        return price

    def _find(self, model_id: str | None) -> PackModel | None:
        return None if model_id is None else self._models.get(model_id)
