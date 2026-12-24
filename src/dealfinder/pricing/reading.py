"""What a filter result and a verdict say about a unit. Pure."""

from contracts.models import (
    Altered,
    Authenticity,
    Confidence,
    Damage,
    DealInput,
    FilterResult,
    ItemKind,
    JudgeVerdict,
    MustHaves,
    PhotoQuality,
    Works,
)
from contracts.packs import ProductModel, Target


def reject_reason(f: FilterResult, v: JudgeVerdict | None) -> str | None:
    if v is not None:
        if v.authenticity is Authenticity.FAKE:
            return v.authenticity.value
        if v.item_kind not in (ItemKind.PRODUCT, ItemKind.UNCLEAR):
            return v.item_kind.value
    return f.drop_reason.value if f.drop_reason else None


def alterations(v: JudgeVerdict | None) -> tuple[str, ...]:
    if v is None:
        return ()
    return v.alterations or (("altered",) if v.altered is Altered.YES else ())


def doubts(target: Target, f: FilterResult, v: JudgeVerdict | None) -> list[str]:
    """Why the owner should look for himself, as risk lines. Any doubt makes the unit unclear."""
    if v is None:
        return ["photos not checked"]
    checks = [
        (v.authenticity is Authenticity.SUSPECT, "possibly fake"),
        (v.authenticity is Authenticity.UNCLEAR, "cannot tell if genuine"),
        (v.item_kind is ItemKind.UNCLEAR, "unclear what is being sold"),
        (
            v.works is Works.UNCLEAR
            or (v.works is Works.NOT_APPLICABLE and target.can_be_tested is True),
            "unclear if it works",
        ),
        (v.damage_level is Damage.MAJOR and v.works is not Works.NO, "major damage"),
        (v.damage_level is Damage.UNCLEAR, "condition unclear"),
        (v.altered is Altered.SUSPECTED, "possibly altered"),
        (v.photo_quality is PhotoQuality.UNUSABLE, "photos unusable"),
        (v.confidence is Confidence.LOW, "low confidence in this reading"),
        (
            v.must_haves is MustHaves.UNCLEAR
            or (v.must_haves is MustHaves.NONE_ASKED and bool(target.rules.must_have)),
            "must-haves not confirmed",
        ),
        (v.instructions_in_listing, "listing text tries to influence the check"),
        # Verdicts that contradict themselves
        (
            v.authenticity is Authenticity.GENUINE and bool(v.fake_signs),
            "judged genuine, yet signs of a fake are listed",
        ),
        (
            v.altered is Altered.NO and bool(v.alterations),
            "judged unaltered, yet alterations are listed",
        ),
        (
            v.damage_level is Damage.NONE and bool(v.damage),
            "judged undamaged, yet damage is listed",
        ),
    ]
    lines = [line for doubtful, line in checks if doubtful]
    return lines + _other_model(target, f, v)


def _other_model(target: Target, f: FilterResult, v: JudgeVerdict) -> list[str]:
    """The verdict's model sets the usual price, so a wrong one shows a false discount. Models
    that share a usual price do not differ."""
    text, judged = target.model(f.model_id or ""), target.model(v.model_id or "")
    if text is None or judged is None:
        return []
    if target.price_model(text.id) == target.price_model(judged.id):
        return []
    return [f"text says {text.name}, but judged to be {judged.name}"]


def risks(target: Target, model: ProductModel, deal: DealInput) -> tuple[str, ...]:
    """The heading shows one thing only, so a junk unit that is also modded or unclear says so
    here."""
    v = deal.verdict
    lines = [model.flag] if model.flag else []
    lines += doubts(target, deal.filter_result, v)
    if deal.unconfirmed:
        lines.append("second check failed")
    if v is not None:
        if v.model_id != model.id:
            lines.append("model not confirmed")
        if v.works is Works.NO:
            lines.append("does not work")
        elif v.works is Works.UNTESTED:
            lines.append("untested")
        # The description may say otherwise, so the owner should know where this comes from.
        lines += [
            f"in the comments: {reason.replace('(comment)', '').strip(' .;')}"
            for reason in v.reasons
            if "(comment)" in reason
        ]
        lines += [*v.damage, *(f"missing: {part}" for part in v.missing_parts), *v.fake_signs]
    lines += (f"not confirmed: {line}" for line in _unconfirmed(target, v))
    found = alterations(v)
    lines += found
    lines += (f"text mentions: {kind}" for kind in deal.filter_result.mods if kind not in found)
    return tuple(dict.fromkeys(lines))


def _unconfirmed(target: Target, v: JudgeVerdict | None) -> tuple[str, ...]:
    """Must-have lines nobody has seen met: those the verdict names, else all of them."""
    if v is not None and (v.unmet or v.must_haves is MustHaves.MET):
        return v.unmet
    return target.rules.must_have
