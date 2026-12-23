"""The owner's typed or tapped values, turned into a changed WatchSpec. Pure; nothing is saved.

Everything here raises ValueError with a text that can be shown to the owner.
"""

import re
import unicodedata
from collections.abc import Callable, Mapping

from pydantic import ValidationError

from contracts.models import ItemCondition, ModelLimit, Priority, WatchSpec
from contracts.packs import Pack
from contracts.watches import HIGHEST_JPY, spec_from_words

GRADES = tuple(c for c in ItemCondition if c is not ItemCondition.UNKNOWN)  # best first
OFF = frozenset({"off", "any", "none", "all", "default", "clear"})
SWITCHES = {
    "junk": "allow_junk",
    "modded": "allow_modded",
    "bundles": "allow_bundles",
    "check": "allow_check_yourself",
}
_ALIASES = {
    "percent-of-usual": "percent",
    "%": "percent",
    "search": "words",
    "bundle": "bundles",
    "check-yourself": "check",
    "must-have": "must",
    "must-haves": "must",
    "seller": "stars",
    "model": "models",
    "conditions": "condition",
    "junk-max": "junkmax",
}
_AMOUNT = r"[¥\\]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(k|万)?\s*(?:yen|jpy|円)?"
_UNDER = r"(?:under|below|up to|at most|max|<=?)\s*"


def plain(text: str) -> str:
    """Lower case, and ordinary characters for the full-width ones of a Japanese keyboard."""
    return unicodedata.normalize("NFKC", text).strip().lower()


def rebuilt(spec: WatchSpec, **update: object) -> WatchSpec:
    """model_copy would skip the checks."""
    try:
        return WatchSpec.model_validate({**spec.model_dump(), **update})
    except ValidationError as e:
        raise ValueError(explain(e)) from None


def explain(error: ValueError) -> str:
    if not isinstance(error, ValidationError):
        return str(error)
    return "; ".join(
        " ".join([*(str(x) for x in e["loc"][:1]), e["msg"].removeprefix("Value error, ")])
        for e in error.errors()
    )


def _to_yen(match: re.Match[str], group: int = 1) -> int:
    number = float(match[group].replace(",", ""))
    amount = int(number * {"k": 1000, "万": 10_000}.get(match[group + 1] or "", 1))
    if not 0 < amount <= HIGHEST_JPY:
        raise ValueError(f"a price must be from ¥1 to ¥{HIGHEST_JPY:,}")
    return amount


def yen_or_off(value: str) -> int | None:
    text = plain(value)
    if text in OFF:
        return None
    match = re.fullmatch(f"(?:{_UNDER})?{_AMOUNT}", text)
    if match is None:
        raise ValueError("send a price such as 12000, or off")
    return _to_yen(match)


def _price(spec: WatchSpec, value: str) -> WatchSpec:
    """ "15000" or "under 15000": nothing dearer is looked at, and all at or under it alerts.
    "3000-15000", "from 3000": only the range."""
    text = plain(value)
    if text in OFF:
        together = spec.max_total_jpy is not None and spec.max_total_jpy == spec.price_max_jpy
        always = None if together else spec.max_total_jpy
        return rebuilt(spec, price_min_jpy=None, price_max_jpy=None, max_total_jpy=always)
    if found := re.fullmatch(f"(?:from )?{_AMOUNT}\\s*(?:-|~|to)\\s*{_AMOUNT}", text):
        low, high = _to_yen(found), _to_yen(found, 3)
        return rebuilt(spec, price_min_jpy=low, price_max_jpy=high)
    if found := re.fullmatch(f"(?:from|over|above)\\s*{_AMOUNT}", text):
        return rebuilt(spec, price_min_jpy=_to_yen(found))
    if found := re.fullmatch(f"(?:{_UNDER})?{_AMOUNT}", text):
        high = _to_yen(found)
        return rebuilt(spec, price_max_jpy=high, max_total_jpy=high)
    raise ValueError("send a price such as 15000, a range such as 3000-15000, or off")


def items(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x.strip() for x in re.split(r"[,、，\n]", value) if x.strip()))


def _listed(old: tuple[str, ...], value: str) -> tuple[str, ...]:
    """ "+x" adds, "-x" removes, "off" empties, anything else replaces."""
    value = value.strip()
    if plain(value) in OFF:
        return ()
    if value[:1] in "+＋":
        return tuple(dict.fromkeys((*old, *items(value[1:]))))
    if value[:1] in "-－":
        gone = {plain(x) for x in items(value[1:])}
        if not gone & {plain(x) for x in old}:
            raise ValueError("that is not in the list")
        return tuple(x for x in old if plain(x) not in gone)
    return items(value)


def _condition(value: str) -> tuple[ItemCondition, ...]:
    """ "good+" and "good or better" mean that grade and all above it."""
    text = plain(value)
    if text in OFF:
        return ()
    names = {g.value.replace("_", " "): g for g in GRADES}
    better = re.fullmatch(r"(.+?)\s*(?:\+|or better)", text)
    wanted = [better[1]] if better else list(items(text))
    try:
        grades = [names[w.replace("_", " ")] for w in wanted]
    except KeyError:
        raise ValueError(f"the conditions are {', '.join(names)}; or any") from None
    if better:
        return GRADES[: GRADES.index(grades[0]) + 1]
    return tuple(g for g in GRADES if g in grades)


def _number(value: str, what: str) -> float:
    try:
        return float(plain(value).rstrip("%+ "))
    except ValueError:
        raise ValueError(f"send {what}, or off") from None


def _percent(spec: WatchSpec, value: str) -> WatchSpec:
    if plain(value) in OFF:
        return rebuilt(spec, percent_of_usual=None)
    number = _number(value, "a percentage from 1 to 100")
    if not 1 <= number <= 100:
        raise ValueError("send a percentage from 1 to 100, or off")
    return rebuilt(spec, percent_of_usual=int(number))


def _stars(spec: WatchSpec, value: str) -> WatchSpec:
    if plain(value) in OFF:
        return rebuilt(spec, min_seller_stars=None)
    number = _number(value, "stars from 1 to 5")
    if not 1 <= number <= 5:
        raise ValueError("send stars from 1 to 5, or off")
    return rebuilt(spec, min_seller_stars=number)


def _priority(spec: WatchSpec, value: str) -> WatchSpec:
    if plain(value) not in list(Priority):
        raise ValueError("the priority is high, normal or low")
    return rebuilt(spec, priority=plain(value))


def _words(spec: WatchSpec, value: str) -> WatchSpec:
    phrases = _listed(spec.phrases, value)
    if len(phrases) > 3:
        raise ValueError("at most 3 search phrases")
    return rebuilt(spec, phrases=phrases)


def _exclude(spec: WatchSpec, value: str) -> WatchSpec:
    words = _listed(spec.exclude, value)
    if len(words) > 20:
        raise ValueError("at most 20 words to exclude")
    return rebuilt(spec, exclude=words)


def _must(spec: WatchSpec, value: str) -> WatchSpec:
    lines = _listed(spec.must_have, value)
    if len(lines) > 5:
        raise ValueError("at most 5 must-haves")
    return rebuilt(spec, must_have=lines)


_FIELDS: dict[str, Callable[[WatchSpec, str], WatchSpec]] = {
    "name": lambda spec, v: rebuilt(spec, name=" ".join(v.split())),
    "price": _price,
    "max": lambda spec, v: rebuilt(spec, max_total_jpy=yen_or_off(v)),
    "junkmax": lambda spec, v: rebuilt(spec, max_junk_total_jpy=yen_or_off(v)),
    "percent": _percent,
    "words": _words,
    "exclude": _exclude,
    "must": _must,
    "condition": lambda spec, v: rebuilt(spec, conditions=_condition(v)),
    "stars": _stars,
    "priority": _priority,
}
FIELD_NAMES = (*_FIELDS, *SWITCHES, "models", "pack")


def changed(spec: WatchSpec, field: str, value: str, packs: Mapping[str, Pack]) -> WatchSpec:
    """The spec with one field set. `field` and `value` as in /set."""
    field = plain(field)
    field = _ALIASES.get(field, field)
    if field in SWITCHES:
        if plain(value) not in ("on", "off"):
            raise ValueError(f"{field} is on or off")
        return rebuilt(spec, **{SWITCHES[field]: plain(value) == "on"})
    if field == "models":
        chosen = () if plain(value) in OFF else items(plain(value))
        known_models(spec, chosen, packs)
        return rebuilt(spec, models=chosen, muted_models=())
    if field == "pack":
        return _with_pack(spec, plain(value), packs)
    if field not in _FIELDS:
        raise ValueError(f"the settings are {', '.join(FIELD_NAMES)}")
    return _FIELDS[field](spec, value)


def known_models(spec: WatchSpec, ids: tuple[str, ...], packs: Mapping[str, Pack]) -> None:
    pack = packs.get(spec.pack_id or "")
    if pack is None:
        raise ValueError("models can only be chosen with a pack")
    if unknown := [i for i in ids if pack.model(i) is None]:
        raise ValueError(f"no model {', '.join(unknown)}; there are {_ids(pack)}")


def _ids(pack: Pack) -> str:
    return ", ".join(m.id for m in pack.models)


def _with_pack(spec: WatchSpec, pack_id: str, packs: Mapping[str, Pack]) -> WatchSpec:
    """Choices about models belong to the old pack, so they go."""
    new = None if pack_id in OFF else pack_id
    if new == spec.pack_id:
        return spec
    if new is not None and new not in packs:
        raise ValueError(f"no pack {new}; there are {', '.join(packs) or 'none'}")
    if new is None and not spec.phrases:
        raise ValueError("set search words first; without a pack they say what the product is")
    return rebuilt(spec, pack_id=new, models=(), muted_models=(), model_limits=())


def with_model(spec: WatchSpec, model_id: str, on: bool, packs: Mapping[str, Pack]) -> WatchSpec:
    """Switch one model on or off, whether the watch lists chosen models or only muted ones."""
    known_models(spec, (model_id,), packs)
    muted = tuple(m for m in spec.muted_models if m != model_id)
    models = tuple(m for m in spec.models if m != model_id)
    if on:
        pack = packs[spec.pack_id or ""]
        base = pack.model(pack.price_model(model_id))
        if base is not None and base.id != model_id and base.id in spec.muted_models:
            raise ValueError(f"it is off because {base.name} is off; switch that on first")
        return rebuilt(spec, muted_models=muted, models=(*models, model_id) if spec.models else ())
    if models:  # empty would mean "all"
        return rebuilt(spec, muted_models=muted, models=models)
    return rebuilt(spec, muted_models=(*muted, model_id))


def with_limit(
    spec: WatchSpec, model_id: str, amount: int | None, junk: bool, packs: Mapping[str, Pack]
) -> WatchSpec:
    """The max price of one model."""
    known_models(spec, (model_id,), packs)
    base = packs[spec.pack_id or ""].price_model(model_id)
    if base != model_id:
        raise ValueError(f"the max price of {base} applies to {model_id}; set that one")
    old = next((x for x in spec.model_limits if x.model_id == model_id), None)
    new = (old or ModelLimit(model_id=model_id)).model_copy(
        update={"max_junk_total_jpy" if junk else "max_total_jpy": amount}
    )
    kept = [x for x in spec.model_limits if x.model_id != model_id]
    if new.max_total_jpy is not None or new.max_junk_total_jpy is not None:
        kept.append(new)
    return rebuilt(spec, model_limits=kept)


def without_ai(text: str) -> WatchSpec:
    """The words are the search; only a closing "under 15000" is understood."""
    found = re.fullmatch(rf"(.*\S)[\s,]+(?:{_UNDER}){_AMOUNT}", text.strip(), re.IGNORECASE)
    try:
        spec = spec_from_words(" ".join((found[1] if found else text).split()))
    except ValidationError as e:
        raise ValueError(explain(e)) from None
    if found is None:
        return spec
    high = _to_yen(found, 2)
    return rebuilt(spec, price_max_jpy=high, max_total_jpy=high)
