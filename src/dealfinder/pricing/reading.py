"""What a filter result and a verdict say about a unit. Pure."""

from contracts.models import (
    Authenticity,
    Classification,
    Confidence,
    Damage,
    FilterResult,
    ItemKind,
    JudgeVerdict,
    ModKind,
    PhotoQuality,
    Reshell,
    Works,
)
from contracts.packs import PackModel


def reject_reason(f: FilterResult, v: JudgeVerdict | None) -> str | None:
    if v is not None:
        if v.authenticity is Authenticity.FAKE:
            return v.authenticity.value
        if v.item_kind not in (ItemKind.CONSOLE, ItemKind.UNCLEAR):
            return v.item_kind.value
    return f.drop_reason.value if f.drop_reason else None


def mod_kinds(v: JudgeVerdict | None) -> set[ModKind]:
    kinds = set()
    if v is not None and (v.reshell is Reshell.YES or v.mods):
        kinds.add(ModKind.HARDWARE)
    if v is not None and v.firmware_modded:
        kinds.add(ModKind.FIRMWARE)
    return kinds


def doubts(v: JudgeVerdict | None) -> list[str]:
    """Why the owner should look for himself, as risk lines. Any doubt makes the unit unclear."""
    if v is None:
        return ["photos not checked"]
    checks = [
        (v.authenticity is Authenticity.SUSPECT, "possibly fake"),
        (v.authenticity is Authenticity.UNCLEAR, "cannot tell if genuine"),
        (v.item_kind is ItemKind.UNCLEAR, "unclear what is being sold"),
        (v.works is Works.UNCLEAR, "unclear if it works"),
        (v.damage_level is Damage.MAJOR, "major damage"),
        (v.damage_level is Damage.UNCLEAR, "condition unclear"),
        (v.reshell is Reshell.SUSPECTED, "possibly reshelled"),
        (v.photo_quality is PhotoQuality.UNUSABLE, "photos unusable"),
        (v.confidence is Confidence.LOW, "low confidence in this reading"),
        (v.instructions_in_listing, "listing text tries to influence the check"),
    ]
    return [line for doubtful, line in checks if doubtful]


def risks(
    model: PackModel, unit: Classification, v: JudgeVerdict | None, *, unconfirmed: bool
) -> tuple[str, ...]:
    """The heading shows one thing only, so a junk unit that is also modded or unclear says so
    here."""
    lines = [model.flag] if model.flag else []
    lines += doubts(v)
    if unconfirmed:
        lines.append("second check failed")
    if v is not None:
        if v.model_id != model.id:
            lines.append("model not confirmed")
        if v.works is Works.NO:
            lines.append("does not work")
        elif v.works is Works.UNTESTED:
            lines.append("untested")
        lines += [*v.damage, *(f"missing: {part}" for part in v.missing_parts), *v.fake_signs]
        if v.reshell is Reshell.YES:
            lines.append("reshelled")
        lines += v.mods
    if ModKind.HARDWARE in unit.mod_kinds and not (v and mod_kinds(v) >= {ModKind.HARDWARE}):
        lines.append("text mentions a changed shell, screen or backlight")
    if ModKind.FIRMWARE in unit.mod_kinds:
        lines.append("custom firmware")
    return tuple(dict.fromkeys(lines))
