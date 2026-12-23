"""How a watch looks on the phone: card, list, differences, cost of a change."""

from contracts.config import DealConfig, PaceConfig
from contracts.interfaces import PriceStore
from contracts.models import (
    GlobalSettings,
    ModelLimit,
    PollPlan,
    PriceKind,
    Watch,
    WatchSpec,
    WatchState,
)
from contracts.rules import Demand, poll_plan
from contracts.watches import Targets, searches_of, wanted
from dealfinder.telegram.edit import GRADES
from dealfinder.telegram.text import untrusted, yen

MAX_LINES = 8


def own(text: str, limit: int = 300) -> str:
    """The owner's or a pack's text on one line. He may have pasted it, so nothing in it can be
    tapped."""
    return untrusted(text, limit)


def title(watch: Watch) -> str:
    return f"<b>{own(watch.spec.name)}</b> ({watch.watch_id})"


def on_off(value: bool) -> str:
    return "on" if value else "off"


def conditions(spec: WatchSpec) -> str:
    chosen = spec.conditions
    if not chosen or set(chosen) >= set(GRADES):
        return "any"
    names = [g.value.replace("_", " ") for g in GRADES if g in chosen]
    if len(names) > 1 and set(chosen) == set(GRADES[: len(names)]):
        return f"{names[-1]} or better"
    return ", ".join(names)


def price_range(spec: WatchSpec) -> str:
    low, high = spec.price_min_jpy, spec.price_max_jpy
    if low is not None and high is not None:
        return f"{yen(low)} to {yen(high)}"
    if high is not None:
        return f"up to {yen(high)}"
    return "any" if low is None else f"from {yen(low)}"


def facts(
    spec: WatchSpec, targets: Targets, default_percent: int, *, full: bool = False
) -> dict[str, str]:
    """Every setting, as HTML. Long lists are shortened unless `full`, so never compare these."""
    most = 10_000 if full else MAX_LINES
    pack = targets.packs.get(spec.pack_id or "")
    names = {m.id: own(m.name, 60) for m in pack.models} if pack else {}

    def models(ids: tuple[str, ...]) -> str:
        shown = [names.get(i, i) for i in ids[:most]]
        return ", ".join(shown) + (f" and {len(ids) - most} more" if ids[most:] else "")

    def always(amount: int | None) -> str:
        return "off" if amount is None else f"at or under {yen(amount)} with shipping"

    limits = []
    for x in spec.model_limits:
        prices = [] if x.max_total_jpy is None else [yen(x.max_total_jpy)]
        prices += [] if x.max_junk_total_jpy is None else [f"junk {yen(x.max_junk_total_jpy)}"]
        limits.append(f"{names.get(x.model_id, x.model_id)} {', '.join(prices)}")
    if left := limits[most:]:
        limits[most:] = [f"and {len(left)} more"]
    percent = spec.percent_of_usual
    found = {
        "Name": own(spec.name),
        "Search": own(" / ".join(spec.phrases)) or "the pack's own words",
        "Pack": own(pack.name) if pack else (spec.pack_id or "none"),
        "Not in title": own(", ".join(spec.exclude), 10_000 if full else 600) or "nothing excluded",
        "Item price": price_range(spec),
        "Always alert": always(spec.max_total_jpy),
        "Always alert, junk": always(spec.max_junk_total_jpy),
        "Max by model": "; ".join(limits) or "none",
        "Deal line": f"{percent}% of usual"
        if percent
        else f"{default_percent}% of usual (default)",
        "Condition": conditions(spec),
        "Seller": f"{spec.min_seller_stars:g} stars or more" if spec.min_seller_stars else "any",
        "Must have": own("; ".join(spec.must_have), 500) or "nothing",
        "Models": f"only {models(spec.models)}" if spec.models else "all",
        "Muted": models(spec.muted_models) or "none",
        "Junk": on_off(spec.allow_junk),
        "Modded": on_off(spec.allow_modded),
        "Bundles": on_off(spec.allow_bundles),
        "Unsure ones": on_off(spec.allow_check_yourself),
        "Priority": spec.priority.value,
    }
    if pack is None:
        for only_with_pack in ("Pack", "Max by model", "Models", "Muted"):
            del found[only_with_pack]
    return found


_LISTS = {
    "phrases": "Search",
    "exclude": "Not in title",
    "must_have": "Must have",
    "models": "Only these models",
    "muted_models": "Muted",
    "conditions": "Condition",
}
# The other fields of WatchSpec, and what facts() calls them.
_SINGLE = {
    "name": "Name",
    "pack_id": "Pack",
    "price_min_jpy": "Item price",
    "price_max_jpy": "Item price",
    "max_total_jpy": "Always alert",
    "max_junk_total_jpy": "Always alert, junk",
    "percent_of_usual": "Deal line",
    "min_seller_stars": "Seller",
    "allow_junk": "Junk",
    "allow_modded": "Modded",
    "allow_bundles": "Bundles",
    "allow_check_yourself": "Unsure ones",
    "priority": "Priority",
}


def differences(
    old: WatchSpec, new: WatchSpec, targets: Targets, default_percent: int
) -> list[str]:
    """What Confirm would save. It compares the settings themselves, and all of them, so that no
    change can hide behind a shortened text or a forgotten field."""
    before = facts(old, targets, default_percent, full=True)
    after = facts(new, targets, default_percent, full=True)
    names = {m.id: m.name for p in targets.packs.values() for m in p.models}
    lines: list[str] = []
    for name in WatchSpec.model_fields:
        was, now = getattr(old, name), getattr(new, name)
        if was == now:
            continue
        if name == "conditions":
            lines.append(f"Condition: {conditions(old)} → <b>{conditions(new)}</b>")
        elif name in _LISTS:
            label = _LISTS[name]

            def item(value: str) -> str:
                return own(names.get(value, value))

            lines += [f"{label}: added <b>{item(x)}</b>" for x in now if x not in was]
            lines += [f"{label}: removed <b>{item(x)}</b>" for x in was if x not in now]
            if set(was) == set(now):
                lines.append(f"{label}: new order <b>{' / '.join(item(x) for x in now)}</b>")
            elif not now and name != "muted_models":
                empty = {"phrases": "the pack's own words", "models": "all models"}
                lines.append(f"{label}: now <b>{empty.get(name, 'nothing')}</b>")
        elif name == "model_limits":
            lines += _limit_changes(was, now, names)
        else:
            label = _SINGLE.get(name, name)
            a, b = before.get(label, own(str(was))), after.get(label, own(str(now)))
            lines.append(f"{label}: {a} → <b>{b}</b>")
    return list(dict.fromkeys(lines))  # both ends of the price range give the same line


def _limit_changes(
    was: tuple[ModelLimit, ...], now: tuple[ModelLimit, ...], names: dict[str, str]
) -> list[str]:
    def price(amount: int | None) -> str:
        return "off" if amount is None else yen(amount)

    old, new = {x.model_id: x for x in was}, {x.model_id: x for x in now}
    lines = []
    for model_id in dict.fromkeys((*old, *new)):
        nothing = ModelLimit(model_id=model_id)
        a, b = old.get(model_id, nothing), new.get(model_id, nothing)
        for label, x, y in (
            ("Max", a.max_total_jpy, b.max_total_jpy),
            ("Junk max", a.max_junk_total_jpy, b.max_junk_total_jpy),
        ):
            if x != y:
                name = own(names.get(model_id, model_id))
                lines.append(f"{label}, {name}: {price(x)} → <b>{price(y)}</b>")
    return lines or ["Max by model: new order"]


def settings_lines(
    spec: WatchSpec,
    targets: Targets,
    switches: GlobalSettings,
    default_percent: int,
    *,
    full: bool = False,
) -> list[str]:
    """All settings; the four switches share a line, and what is unused is left out."""
    found = facts(spec, targets, default_percent, full=full)
    del found["Name"]
    toggles = [f"{k.lower()} {found.pop(k)}" for k in ("Junk", "Modded", "Bundles", "Unsure ones")]
    for unused in ("Always alert, junk", "Max by model", "Muted"):
        if found.get(unused) in ("off", "none"):
            del found[unused]
    lines = [f"{k}: <b>{v}</b>" for k, v in found.items()]
    lines.append(f"Accepts: <b>{', '.join(toggles)}</b>")
    for name, allowed, everywhere in (
        ("Junk", spec.allow_junk, switches.junk_on),
        ("Modded", spec.allow_modded, switches.modded_on),
    ):
        if allowed and not everywhere:
            lines.append(f"{name} is off for all watches: /settings")
    return lines


def every(minutes: int, night: int) -> str:
    return f"every {minutes} min" + (f" ({night} at night)" if night != minutes else "")


def plan_of(demands: list[Demand], pace: PaceConfig, switches: GlobalSettings) -> PollPlan:
    return poll_plan(demands, pace, switches.poll_minutes)


def state_line(watch: Watch, targets: Targets, plan: PollPlan) -> str:
    if problem := targets.problems().get(watch.watch_id):
        return f"NOT WORKING: {own(problem)}"
    if watch.state is not WatchState.ACTIVE:
        return watch.state.value.upper()
    mine = plan.pace_of(watch.watch_id)
    if mine is None:
        return "Active"
    slowed = ", slowed to stay within limits" if watch.watch_id in plan.slowed else ""
    return f"Active, checked {every(mine.day_minutes, mine.night_minutes)}{slowed}"


def usual_lines(watch: Watch, targets: Targets, prices: PriceStore) -> list[str]:
    target = targets.get(watch.watch_id)
    if target is None:
        return []
    lines, unknown = [], 0
    for model in target.models:
        if target.price_model(model.id) != model.id or not wanted(
            target.rules, model.id, target.price_model(model.id)
        ):
            continue
        parts = []
        for kind, label in ((PriceKind.NORMAL, ""), (PriceKind.JUNK, "junk ")):
            usual = prices.get_usual(model.id, kind)
            if usual is not None and usual.median_jpy is not None:
                parts.append(f"{label}{yen(usual.median_jpy)} ({usual.sample_count} sales)")
        if parts:
            name = f"{own(model.name, 60)}: " if target.pack_id else ""
            lines.append(f"Usual price: {name}{', '.join(parts)}")
        else:
            unknown += 1
    if left := len(lines) - MAX_LINES:
        lines[MAX_LINES:] = [f"and {left} more"] if left > 0 else []
    if not lines:
        spec = watch.spec
        if spec.max_total_jpy is None and spec.max_junk_total_jpy is None and not spec.model_limits:
            lines.append(
                "<b>No alerts yet:</b> not enough sales for a usual price, and no always-alert "
                "price is set"
            )
        else:
            lines.append("Usual price: not enough sales yet, so only the always-alert price counts")
    elif unknown:
        lines.append(f"Not enough sales yet for {unknown} other model{'s' * (unknown > 1)}")
    return lines


def card(
    watch: Watch,
    targets: Targets,
    prices: PriceStore,
    switches: GlobalSettings,
    pace: PaceConfig,
    deal: DealConfig,
) -> str:
    plan = plan_of(targets.demands(), pace, switches)
    return "\n".join(
        [
            title(watch),
            state_line(watch, targets, plan),
            "",
            *settings_lines(watch.spec, targets, switches, deal.max_percent_of_usual),
            "",
            *usual_lines(watch, targets, prices),
        ]
    )


def list_block(watch: Watch, targets: Targets, plan: PollPlan) -> str:
    spec = watch.spec
    parts = []
    if spec.price_min_jpy is not None or spec.price_max_jpy is not None:
        parts.append(price_range(spec))
    if spec.max_total_jpy is not None and spec.max_total_jpy != spec.price_max_jpy:
        parts.append(f"always at {yen(spec.max_total_jpy)}")
    if spec.percent_of_usual:
        parts.append(f"{spec.percent_of_usual}% of usual")
    if spec.conditions:
        parts.append(conditions(spec))
    if spec.must_have:
        parts.append(own("; ".join(spec.must_have), 80))
    line = state_line(watch, targets, plan)
    mine = plan.pace_of(watch.watch_id)
    if line.startswith("Active") and mine:
        line = f"every {mine.day_minutes} min" + (
            ", slowed" if watch.watch_id in plan.slowed else ""
        )
    return f"{title(watch)}\n    {', '.join([line, *parts])}"


def cost_lines(
    watch_id: str | None,
    after: list[Demand],
    targets: Targets,
    switches: GlobalSettings,
    pace: PaceConfig,
) -> list[str]:
    """What a change does to the polls of all watches."""
    before = targets.demands()
    old, new = plan_of(before, pace, switches), plan_of(after, pace, switches)
    lines = []
    if mine := new.pace_of(watch_id or "new"):
        lines.append(f"Will be checked {every(mine.day_minutes, mine.night_minutes)}.")
    used = f"{searches_of(before)} → {searches_of(after)}"
    lines.append(f"Searches in use: {used} of {pace.max_active_searches}.")
    others = 0
    for was in old.paces:
        now = new.pace_of(was.watch_id)
        if was.watch_id == watch_id or now is None or now.day_minutes == was.day_minutes:
            continue
        others += 1
        watch = targets.watch(was.watch_id)
        name = own(watch.spec.name, 40) if watch else was.watch_id
        word = "Slower" if now.day_minutes > was.day_minutes else "Faster"
        if others <= MAX_LINES:
            lines.append(f"{word}: {name}, {was.day_minutes} → {now.day_minutes} min")
    if not others:
        lines.append("The other watches keep their pace.")
    elif others > MAX_LINES:
        lines.append(f"and {others - MAX_LINES} more watches")
    return lines
