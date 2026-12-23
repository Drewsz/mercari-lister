"""The acceptance figures. Holds counts only: no listing id, title, link or note."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from contracts.fixtures import LabelKind
from contracts.models import Heading
from eval.evaluate import Outcome
from eval.stats import interval, percent, upper_bound, what_it_proves

MIN_BAD = 300
MIN_GOOD = 150
MIN_PASS_PERCENT = 80
MIN_SLICE = 30  # below this a group or kind gets counts, but no rate (0 of 30: under 9.5%)

PASS, FAIL = "PASS", "FAIL"
NOT_ENOUGH, UNFINISHED = "NOT ENOUGH DATA", "NOT FINISHED"

DEFINITION = """\
"Alerts as good" = the classification is not rejected and its heading is GOOD. JUNK, MODDED and
CHECK YOURSELF are not "as good". Prices, max prices and the owner's switches are left out: a
mistake counts even if the item was too dear to alert. A good listing passes if its heading is GOOD
and the price of the right model would apply."""


@dataclass(frozen=True)
class Context:
    title: str
    acceptance: bool  # the held-out set with both reads: the only run that can be accepted
    open_labels: int
    versions: Sequence[str] = ()
    notes: Sequence[str] = ()


def _bad(outcomes: Iterable[Outcome]) -> list[Outcome]:
    """Untested ones are no evidence that the app is right, so they do not count."""
    return [o for o in outcomes if o.truth.label is LabelKind.MUST_NOT_PASS and o.tested]


def _good(outcomes: Iterable[Outcome]) -> list[Outcome]:
    """An unusable answer never alerts as good, so it counts as not passed."""
    return [o for o in outcomes if o.truth.label is LabelKind.GOOD and (o.tested or o.failed)]


def _passes(o: Outcome) -> bool:
    return o.as_good and o.right_model


def _waiting(outcomes: Iterable[Outcome], label: LabelKind) -> int:
    return sum(o.truth.label is label and not o.tested and not o.failed for o in outcomes)


def leak_rule(outcomes: Sequence[Outcome]) -> str:
    bad = _bad(outcomes)
    if any(o.as_good for o in bad):
        return FAIL  # one leak is enough, however few were tested
    if _waiting(outcomes, LabelKind.MUST_NOT_PASS):
        return UNFINISHED
    return PASS if len(bad) >= MIN_BAD else NOT_ENOUGH


def pass_rule(outcomes: Sequence[Outcome]) -> str:
    good = _good(outcomes)
    if _waiting(outcomes, LabelKind.GOOD):
        return UNFINISHED
    if len(good) < MIN_GOOD:
        return NOT_ENOUGH
    return PASS if sum(map(_passes, good)) * 100 >= len(good) * MIN_PASS_PERCENT else FAIL


def _leaks(bad: Sequence[Outcome], minimum: int = MIN_SLICE) -> str:
    leaks = sum(o.as_good for o in bad)
    text = f"{leaks} of {len(bad)}"
    if len(bad) < minimum:
        return f"{text}, not enough data"
    return f"{text}, true rate under {percent(upper_bound(leaks, len(bad)))}"


def _passed(good: Sequence[Outcome], minimum: int = MIN_SLICE) -> str:
    k, n = sum(map(_passes, good)), len(good)
    if n < minimum:
        return f"{k} of {n}, not enough data"
    low, high = interval(k, n)
    return f"{k} of {n} = {percent(k / n)} ({percent(low)} to {percent(high)})"


def _landings(outcomes: Iterable[Outcome]) -> str:
    counts: dict[str, int] = {}
    for o in outcomes:
        counts[o.landed] = counts.get(o.landed, 0) + 1
    return ", ".join(f"{k} {n}" for k, n in sorted(counts.items(), key=lambda x: -x[1])) or "none"


def _groups(
    outcomes: Iterable[Outcome], key: Callable[[Outcome], str]
) -> list[tuple[str, list[Outcome]]]:
    found: dict[str, list[Outcome]] = {}
    for o in outcomes:
        found.setdefault(key(o), []).append(o)
    return sorted(found.items())


def render(outcomes: Sequence[Outcome], context: Context) -> str:
    bad, good = _bad(outcomes), _good(outcomes)
    asked = [o for o in bad if not o.by_text]
    items = {o.item for o in bad}
    rule_1, rule_2 = leak_rule(outcomes), pass_rule(outcomes)
    waiting = sum(not o.tested and not o.failed for o in outcomes)
    failed = [o for o in outcomes if o.failed]
    unclear = [o for o in outcomes if o.truth.label is LabelKind.UNCLEAR]
    all_bad = [o for o in outcomes if o.truth.label is LabelKind.MUST_NOT_PASS]
    all_good = [o for o in outcomes if o.truth.label is LabelKind.GOOD]
    wrong = sum(o.as_good and not o.right_model for o in good)
    check = sum(
        o.classification is not None and o.classification.heading is Heading.CHECK_YOURSELF
        for o in good
    )
    lines = [
        context.title,
        "=" * len(context.title),
        *context.notes,
        "",
        DEFINITION,
        "",
        f"Listings: {len(outcomes)} (must-not-pass {len(all_bad)}, good {len(all_good)}, "
        f"unclear {len(unclear)}, labels still open {context.open_labels})",
        f"This sample can prove: {what_it_proves(len(all_bad), len(all_good))}",
        f"Not judged yet: {waiting}. Unusable answers: {len(failed)}",
        "",
        f"RULE 1, 0 of at least {MIN_BAD} must-not-pass alert as good: {rule_1}",
        f"  leaks: {_leaks(bad, 1)}",
        f"  Claude had to decide: {_leaks(asked, 1)}. The words alone stopped "
        f"{len(bad) - len(asked)}.",
    ]
    if len(items) < len(bad):
        leaking = len({o.item for o in bad if o.as_good})
        lines.append(
            f"  relists counted once: {leaking} of {len(items)}, true rate under "
            f"{percent(upper_bound(leaking, len(items)))}"
        )
    lines += [
        "",
        f"RULE 2, at least {MIN_PASS_PERCENT}% of at least {MIN_GOOD} good ones pass: {rule_2}",
        f"  passed: {_passed(good, 1)}",
        f"  not passed: {check} as CHECK YOURSELF (these still reach the owner), "
        f"{wrong} as GOOD but priced as the wrong model",
        f"  all good ones: {_landings(good)}",
        "",
        "PER GROUP",
    ]
    for name, group in _groups(outcomes, lambda o: o.truth.group):
        lines.append(f"  {name}: leaks {_leaks(_bad(group))}; good {_passed(_good(group))}")
    lines += ["", "PER KIND OF BAD LISTING"]
    for name, group in _groups(bad, lambda o: o.truth.bad_kind or "kind not settled"):
        lines.append(f"  {name}: leaks {_leaks(group)}; ended as: {_landings(group)}")
    lines += [
        "",
        f"Labelled unclear (in neither rule): {_landings(unclear)}",
        f"Outside the price range, not on sale or not at a fixed price, judged anyway: "
        f"{sum(o.price_ignored for o in outcomes)}",
        f"Prompts: {', '.join(sorted(context.versions)) or 'none used'}",
        "",
        "RESULT: " + _result(rule_1, rule_2, context),
    ]
    return "\n".join(lines) + "\n"


def _result(rule_1: str, rule_2: str, context: Context) -> str:
    if not context.acceptance:
        return "none. Only the held-out set with both reads can be accepted."
    if FAIL in (rule_1, rule_2):
        return "NOT ACCEPTED"
    if context.open_labels:
        return "none yet: labels are still open"
    if (rule_1, rule_2) == (PASS, PASS):
        return "ACCEPTED"
    return "none yet: see the rules above"
