"""PricingEngine. The rules are written out in contracts/interfaces.py."""

from collections.abc import Sequence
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
    Outcome,
    PriceKind,
    SoldSample,
    UsualPrice,
    Works,
)
from contracts.packs import ProductModel, Target
from contracts.rules import (
    JUNK_PERCENT,
    excluded_by,
    is_below_usual,
    owner_max_jpy,
    percent_below,
    total_price_jpy,
)
from contracts.watches import Targets, wanted
from dealfinder.pricing import reading


def create_pricing(store: Store, targets: Targets, config: Config, clock: Clock) -> PricingEngine:
    return Engine(store, targets, config, clock)


def median_jpy(totals: Sequence[int]) -> int:
    """Whole yen; with an even count the mean of the middle two, rounded down. No floats."""
    ordered = sorted(totals)
    upper = len(ordered) // 2
    lower = (len(ordered) - 1) // 2
    return (ordered[lower] + ordered[upper]) // 2


class Engine:
    def __init__(self, store: Store, targets: Targets, config: Config, clock: Clock) -> None:
        self._store = store
        self._targets = targets  # asked on every call: the owner edits watches at any time
        self._deal = config.deal
        self._clock = clock

    def classify(
        self, filter_result: FilterResult, verdict: JudgeVerdict | None, *, unconfirmed: bool
    ) -> Classification:
        target = self._targets[filter_result.watch_id]
        return _classify(target, filter_result, verdict, unconfirmed=unconfirmed)

    def decide(self, deal: DealInput) -> DealDecision:
        target = self._targets[deal.filter_result.watch_id]
        rules = target.rules
        unit = _classify(target, deal.filter_result, deal.verdict, unconfirmed=deal.unconfirmed)
        total = total_price_jpy(deal.listing, self._deal)
        model = target.model(unit.model_id or "")
        guessed = None
        if model is None and deal.verdict is not None and not unit.rejected:
            model = guessed = self._cheapest(target, junk=unit.junk)
            if model:
                unit = unit.model_copy(update={"model_id": model.id, "unclear": True})

        def stopped(outcome: Outcome, why: str | None = None) -> DealDecision:
            return DealDecision(
                outcome=outcome,
                classification=unit,
                total_jpy=total,
                usual=None,
                owner_max_jpy=None,
                excluded_by=why,
            )

        if unit.rejected:
            return stopped(Outcome.REJECTED)
        if model is None:
            return stopped(Outcome.UNKNOWN_MODEL)
        if why := excluded_by(unit, deal.verdict, rules, self._store.global_settings()):
            return stopped(Outcome.SWITCHED_OFF, why)
        price_model = target.price_model(model.id)
        if model.id in rules.muted_models or price_model in rules.muted_models:
            return stopped(Outcome.MUTED)

        kind = PriceKind.JUNK if unit.junk else PriceKind.NORMAL
        owner_max = owner_max_jpy(rules, price_model, junk=unit.junk)
        usual = self._store.get_usual(price_model, kind)
        median = usual.median_jpy if usual else None
        by_working = unit.junk and median is None
        if by_working and (normal := self._store.get_usual(price_model, PriceKind.NORMAL)):
            usual, median = normal, normal.median_jpy
        by_working = by_working and median is not None
        worth = median * JUNK_PERCENT // 100 if by_working and median is not None else median

        reasons = []
        if worth is not None and is_below_usual(total, worth, self._deal, rules.percent_of_usual):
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
            worth_jpy=worth,
            owner_max_jpy=owner_max,
            reasons=tuple(reasons),
            percent_below=percent_below(total, worth) if worth else None,  # worth nothing: None
            risks=(
                *(
                    (f"model not stated, compared with the cheapest: {model.name}",)
                    if guessed
                    else ()
                ),
                *(("too few junk sales, compared with working ones",) if by_working else ()),
                *reading.risks(target, model, deal),
            ),
        )

    def _cheapest(self, target: Target, *, junk: bool) -> ProductModel | None:
        """The base model with the lowest usual price: whichever it is, it is worth that much.
        Without any usual price, one that has a max price."""
        rules = target.rules
        models = [
            m
            for m in target.models
            if m.variant_of is None and wanted(rules, m.id) and m.id not in rules.muted_models
        ]
        for kind in (PriceKind.JUNK, PriceKind.NORMAL) if junk else (PriceKind.NORMAL,):
            priced = [
                (usual.median_jpy, m)
                for m in models
                if (usual := self._store.get_usual(m.id, kind)) and usual.median_jpy is not None
            ]
            if priced:
                return min(priced, key=lambda x: x[0])[1]
        limited = (m for m in models if owner_max_jpy(rules, m.id, junk=junk) is not None)
        return next(limited, None)

    def record_sold(self, samples: Sequence[SoldSample]) -> None:
        self._store.add_sold(samples)

    def refresh(self, model_id: str) -> tuple[UsualPrice, UsualPrice]:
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


def _not_shown_to_work(v: JudgeVerdict) -> bool:
    """Without a part it needs, and with no word on whether it works, it was not tested."""
    silent = v.works is Works.UNCLEAR and bool(v.missing_parts)
    return silent or v.works in (Works.NO, Works.UNTESTED)


def _classify(
    target: Target, f: FilterResult, v: JudgeVerdict | None, *, unconfirmed: bool
) -> Classification:
    named = target.model(v.model_id or "") if v else None
    model = named or target.model(f.model_id or "")
    reason = reading.reject_reason(f, v)
    return Classification(
        rejected=reason is not None,
        reject_reason=reason,
        # Marks are only ever added to: what the filter found, the verdict cannot take away.
        junk=f.junk or (v is not None and _not_shown_to_work(v)),
        mods=tuple(dict.fromkeys((*f.mods, *reading.alterations(v)))),
        bundle=f.bundle or (v is not None and v.bundle),
        unclear=bool(
            unconfirmed
            or named is None
            or (model is not None and model.check_yourself)
            or reading.doubts(target, f, v)
        ),
        model_id=model.id if model else None,
    )
