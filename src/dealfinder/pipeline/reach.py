"""Price first: which listings are too dear to be worth a page of their own."""

from collections.abc import Callable

from contracts.models import PriceKind
from contracts.packs import Target
from contracts.rules import JUNK_PERCENT, owner_max_jpy
from contracts.watches import wanted

MARGIN_PERCENT = 70  # a listing this much above the alert line may still fall below it soon


def price_models(target: Target, model_id: str | None) -> set[str]:
    """Whose prices apply to a listing: those of the model its title names, else of any wanted."""
    named = target.model(model_id or "")
    if named:
        return {target.price_model(named.id)}
    models = {m.id: target.price_model(m.id) for m in target.models}
    return {price for i, price in models.items() if wanted(target.rules, i, price)}


def cheap_enough(
    target: Target,
    model_id: str | None,
    price_jpy: int | None,
    *,
    junk: bool,
    usual: Callable[[str, PriceKind], int | None],
    max_percent: int,
) -> bool:
    """By its title and price alone it would alert. The title has to name the model: most of the
    cheap ones that do not are games and accessories."""
    if price_jpy is None or target.model(model_id or "") is None:
        return False
    percent = target.rules.percent_of_usual or max_percent
    for model in price_models(target, model_id):
        limit = owner_max_jpy(target.rules, model, junk=junk)
        middle = usual(model, PriceKind.JUNK if junk else PriceKind.NORMAL)
        if junk and middle is None and (normal := usual(model, PriceKind.NORMAL)) is not None:
            middle = normal * JUNK_PERCENT // 100
        if limit is not None and price_jpy <= limit:
            return True
        if middle is not None and price_jpy * 100 <= middle * percent:
            return True
    return False


def highest_price(
    target: Target,
    model_id: str | None,
    *,
    junk: bool,
    usual: Callable[[str, PriceKind], int | None],
    expected: Callable[[str], bool],
    max_percent: int,
) -> int | None:
    """A listing dearer than this is out of reach. None = nothing is, because no price that could
    make it alert is known yet. `junk`: marked as such, which no verdict clears; one without the
    mark may still turn out to be junk. `expected`: the usual price may still come today."""
    percent = target.rules.percent_of_usual or max_percent
    lines = []  # the prices at or below which it would alert, times 100
    for model in price_models(target, model_id):
        found = []
        for kind in (PriceKind.JUNK,) if junk else PriceKind:
            limit = owner_max_jpy(target.rules, model, junk=kind is PriceKind.JUNK)
            middle = usual(model, kind)
            found += [limit * 100] if limit is not None else []
            found += [middle * percent] if middle is not None else []
        if junk and not found and (middle := usual(model, PriceKind.NORMAL)) is not None:
            found = [middle * percent]  # junk is worth no more than one that works
        if not found and expected(model):
            return None
        lines += found
    return max(lines) // MARGIN_PERCENT if lines else None
