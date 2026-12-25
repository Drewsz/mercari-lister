"""One listing in, one checked verdict out."""

from collections.abc import Sequence

from pydantic import ValidationError

from contracts.config import AIConfig
from contracts.errors import AIBadResponse
from contracts.interfaces import Clock, PaidAI
from contracts.models import (
    AIRequest,
    FilterResult,
    ItemKind,
    JudgeResult,
    JudgeVerdict,
    ListingDetail,
    MustHaves,
    Photo,
    ReadStage,
)
from contracts.packs import Target
from contracts.verdict import VERDICT_JSON_SCHEMA
from contracts.watches import Targets

from . import prompt

MAX_PHRASES = 8
MAX_PHRASE_CHARS = 160
MAX_UNITS = 99
PHRASE_FIELDS = ("damage", "missing_parts", "fake_signs", "alterations", "unmet", "reasons")


class ClaudeJudge:
    def __init__(self, paid_ai: PaidAI, targets: Targets, ai: AIConfig, clock: Clock) -> None:
        self._paid_ai = paid_ai
        self._targets = targets
        self._reads = {ReadStage.FIRST: ai.first_read, ReadStage.SECOND: ai.second_read}
        self._clock = clock

    async def judge(
        self,
        listing: ListingDetail,
        filter_result: FilterResult,
        photos: Sequence[Photo],
        stage: ReadStage,
    ) -> JudgeResult:
        target = self._targets[filter_result.watch_id]
        read = self._reads[stage]
        shown = tuple(photos[: read.max_photos])
        response = await self._paid_ai.complete(
            AIRequest(
                purpose=f"{stage.value}_read",
                ai_model=read.model,
                system=prompt.SYSTEM,
                trusted_text=prompt.reference_notes(
                    target, listing, filter_result, stage, len(shown)
                ),
                untrusted_text=prompt.seller_text(listing),
                photos=shown,
                json_schema=VERDICT_JSON_SCHEMA,
                max_output_tokens=read.max_output_tokens,
                effort=read.effort,
                listing_id=listing.listing_id,
            )
        )
        verdict, wrong = _verdict(response.data, target)
        if verdict is None:
            raise AIBadResponse(f"the answer breaks the schema: {wrong}")
        return JudgeResult(
            listing_id=listing.listing_id,
            watch_id=target.watch_id,
            must_have=target.rules.must_have,
            prompt_version=prompt.PROMPT_VERSION,
            stage=stage,
            verdict=verdict,
            ai_model=response.ai_model,
            judged_at=self._clock.now(),
            cost_micro_usd=response.cost_micro_usd,
        )


def _verdict(data: dict[str, object], target: Target) -> tuple[JudgeVerdict | None, str]:
    # Haiku 5.5 may change the capitals of enum values. All ours, and all model ids, are lower case.
    lowered = {k: v.strip().lower() if isinstance(v, str) else v for k, v in data.items()}
    units = lowered.get("units")
    if isinstance(units, int) and not isinstance(units, bool):  # the schema cannot bound it
        lowered["units"] = min(max(units, 1), MAX_UNITS)
    try:
        verdict = JudgeVerdict.model_validate(lowered)
    except ValidationError as e:  # its text quotes the answer, so keep only our field names
        fields = {str(x["loc"][0]) for x in e.errors() if x["loc"]}
        known = sorted(fields & set(JudgeVerdict.model_fields))
        return None, ", ".join(known) or "unknown field"
    changes: dict[str, object] = {
        name: tuple(p[:MAX_PHRASE_CHARS] for p in getattr(verdict, name)[:MAX_PHRASES])
        for name in PHRASE_FIELDS
    }
    if verdict.model_id is not None and target.model(verdict.model_id) is None:
        changes["model_id"] = None
    # Only extras the target knows, and only beside a product: alone they are accessories.
    ours = {e.id for e in target.extras} if verdict.item_kind is ItemKind.PRODUCT else set()
    named = (e.strip().lower() for e in verdict.extras)
    changes["extras"] = tuple(dict.fromkeys(e for e in named if e in ours))
    if not target.rules.must_have:
        changes |= {"must_haves": MustHaves.NONE_ASKED, "unmet": ()}
    elif verdict.must_haves is MustHaves.MET and verdict.unmet:  # contradicts itself
        changes["must_haves"] = MustHaves.UNCLEAR
    return verdict.model_copy(update=changes), ""
