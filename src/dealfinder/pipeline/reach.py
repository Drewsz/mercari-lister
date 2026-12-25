"""Price first: which listings are too dear to be worth a page of their own."""

from collections.abc import Callable

from contracts.matching import extras_in, lot_size
from contracts.models import FilterResult, PriceKind
from contracts.packs import Target
from contracts.rules import EXTRA_PERCENT, JUNK_PERCENT, owner_max_jpy
from contracts.watches import wanted

MARGIN_PERCENT = 70  # out of reach: even at this part of its price it would not alert


def surely_junk(found: FilterResult) -> bool:
    """Junk by its text for certain. A mark that rests on "no returns" words alone may be cleared
    by the second read, so such a listing is within reach at the price of a working unit."""
    return found.junk and not found.as_is


def reach_price(
    target: Target, title: str, price_jpy: int, usual: Callable[[str, PriceKind], int | None]
) -> int:
    """The price to hold against what one bare unit may cost: of a lot the price per unit, and
    less what the extras named in the title would add. Only by the title, so only for deciding
    whether to open the listing; the judge says what is really there."""
    shares = (usual(extra_id, PriceKind.NORMAL) for extra_id in extras_in(target, title))
    added = sum(share * EXTRA_PERCENT // 100 for share in shares if share is not None)
    return max(0, price_jpy - added) // lot_size(title)


def price_models(target: Target, model_id: str | None) -> set[str]:
    """Whose prices apply to a listing: those of the model its title names, else of any wanted."""
    named = target.model(model_id or "")
    if named:
        return {target.price_model(named.id)}
    models = {m.id: target.price_model(m.id) for m in target.models}
    return {price for i, price in models.items() if wanted(target.rules, i, price)}


def deal_price(
    target: Target,
    model_id: str | None,
    *,
    junk: bool,
    usual: Callable[[str, PriceKind], int | None],
    max_percent: int,
) -> int | None:
    """At this price it would alert by its title alone. The title has to name the model: most of
    the cheap ones that do not are games and accessories."""
    if target.model(model_id or "") is None:
        return None
    percent = target.rules.percent_of_usual or max_percent
    lines = []
    for model in price_models(target, model_id):
        limit = owner_max_jpy(target.rules, model, junk=junk)
        middle = usual(model, PriceKind.JUNK if junk else PriceKind.NORMAL)
        if junk and middle is None and (normal := usual(model, PriceKind.NORMAL)) is not None:
            middle = normal * JUNK_PERCENT // 100
        lines += [limit] if limit is not None else []
        lines += [middle * percent // 100] if middle is not None else []
    return max(lines, default=None)


def alert_price(
    target: Target,
    model_id: str | None,
    *,
    junk: bool,
    usual: Callable[[str, PriceKind], int | None],
    expected: Callable[[str], bool],
    max_percent: int,
) -> int | None:
    """A listing dearer than this cannot alert, whichever wanted model it turns out to be. None =
    no price that could make it alert is known yet. `junk`: marked as such, which no verdict
    clears; one without the mark may still turn out to be junk. `expected`: the usual price may
    still come today."""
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
    return max(lines) // 100 if lines else None
