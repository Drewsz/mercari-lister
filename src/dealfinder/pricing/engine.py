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
    EXTRA_PERCENT,
    JUNK_PERCENT,
    excluded_by,
    is_below_usual,
    owner_max_jpy,
    percent_below,
    total_price_jpy,
    unit_total_jpy,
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


def counted(samples: Sequence[SoldSample], min_sales: int) -> list[SoldSample]:
    """The samples a usual price is made of. Those read before titles were kept (title None)
    cannot be checked and held accessories; they count only until enough others are there."""
    checked = [s for s in samples if s.title is not None]
    return checked if len(checked) >= min_sales else list(samples)


class Engine:
    def __init__(self, store: Store, targets: Targets, config: Config, clock: Clock) -> None:
        self._store = store
        self._targets = targets  # asked on every call: the owner edits watches at any time
        self._deal = config.deal
        self._clock = clock

    def classify(
        self,
        filter_result: FilterResult,
        verdict: JudgeVerdict | None,
        *,
        unconfirmed: bool,
        second_read: bool = False,
    ) -> Classification:
        target = self._targets[filter_result.watch_id]
        return _classify(
            target, filter_result, verdict, unconfirmed=unconfirmed, second_read=second_read
        )

    def decide(self, deal: DealInput) -> DealDecision:
        target = self._targets[deal.filter_result.watch_id]
        rules = target.rules
        unit = _classify(
            target,
            deal.filter_result,
            deal.verdict,
            unconfirmed=deal.unconfirmed,
            second_read=deal.second_read,
        )
        total = total_price_jpy(deal.listing, self._deal)
        units = deal.verdict.units if deal.verdict else 1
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
        one = median * JUNK_PERCENT // 100 if by_working and median is not None else median
        extras_jpy, extra_lines = self._extras(target, deal.verdict)
        # Extras alone prove no deal: without a price for the unit there is no worth.
        worth = None if one is None else one * units + extras_jpy

        reasons = []
        if worth is not None and is_below_usual(total, worth, self._deal, rules.percent_of_usual):
            reasons.append(DealReason.BELOW_USUAL)
        # The owner's max is for one unit.
        if owner_max is not None and unit_total_jpy(total, units) <= owner_max:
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
            units=units,
            unit_worth_jpy=one,
            extras_jpy=extras_jpy if worth is not None else 0,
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
                *reading.lot_risks(units, total, junk=unit.junk),
                *extra_lines,
                *reading.risks(target, model, deal),
            ),
        )

    def _extras(self, target: Target, verdict: JudgeVerdict | None) -> tuple[int, list[str]]:
        """What the extras that count add to the worth, and a line for each."""
        added, lines = 0, []
        for extra_id in dict.fromkeys(verdict.extras if verdict else ()):
            extra = target.addon(extra_id)
            if extra is None:
                continue
            usual = self._store.get_usual(extra.id, PriceKind.NORMAL)
            if usual is None or usual.median_jpy is None:
                lines.append(f"with {extra.name}: its price is not known, not counted")
                continue
            share = usual.median_jpy * EXTRA_PERCENT // 100
            added += share
            lines.append(
                f"with {extra.name}: ¥{share:,} added, {EXTRA_PERCENT}% of its usual"
                f" ¥{usual.median_jpy:,}"
            )
        return added, lines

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
        samples = counted(self._store.sold_since(model_id, kind, since), self._deal.min_sales)
        totals = [s.total_jpy for s in samples]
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
    target: Target,
    f: FilterResult,
    v: JudgeVerdict | None,
    *,
    unconfirmed: bool,
    second_read: bool = False,
) -> Classification:
    named = target.model(v.model_id or "") if v else None
    model = named or target.model(f.model_id or "")
    reason = reading.reject_reason(f, v)
    sold_as_is = second_read and not unconfirmed and reading.only_sold_as_is(f, v)
    return Classification(
        rejected=reason is not None,
        reject_reason=reason,
        # Marks are only ever added to: what the filter found, the verdict cannot take away. The
        # one exception is a junk mark that rests on "no returns" words alone.
        junk=(f.junk and not sold_as_is) or (v is not None and _not_shown_to_work(v)),
        mods=tuple(dict.fromkeys((*f.mods, *reading.alterations(v)))),
        # A lot is a bundle too: the owner's switch for bundles covers it.
        bundle=f.bundle or (v is not None and (v.bundle or v.units > 1)),
        unclear=bool(
            unconfirmed
            or named is None
            or (model is not None and model.check_yourself)
            or reading.doubts(target, f, v)
        ),
        model_id=model.id if model else None,
    )
