"""One listing in, one checked verdict out."""

import logging
from collections.abc import Sequence

from pydantic import ValidationError

from contracts.config import AIConfig
from contracts.errors import AIBadResponse
from contracts.interfaces import Clock, PaidAI
from contracts.models import (
    AIRequest,
    FilterResult,
    JudgeResult,
    JudgeVerdict,
    ListingDetail,
    Photo,
    ReadStage,
)
from contracts.packs import Pack
from contracts.verdict import VERDICT_JSON_SCHEMA
from contracts.wiring import Packs

from . import prompt

log = logging.getLogger(__name__)

MAX_PHRASES = 8
MAX_PHRASE_CHARS = 160
PHRASE_FIELDS = ("damage", "missing_parts", "fake_signs", "mods", "reasons")


class ClaudeJudge:
    def __init__(self, paid_ai: PaidAI, packs: Packs, ai: AIConfig, clock: Clock) -> None:
        self._paid_ai = paid_ai
        self._packs = packs
        self._reads = {ReadStage.FIRST: ai.first_read, ReadStage.SECOND: ai.second_read}
        self._clock = clock

    async def judge(
        self,
        listing: ListingDetail,
        filter_result: FilterResult,
        photos: Sequence[Photo],
        stage: ReadStage,
    ) -> JudgeResult:
        pack = self._packs.get(filter_result.pack_id)
        if pack is None:
            raise ValueError(f"no pack {filter_result.pack_id}")
        read = self._reads[stage]
        shown = tuple(photos[: read.max_photos])
        response = await self._paid_ai.complete(
            AIRequest(
                purpose=f"{stage.value}_read",
                ai_model=read.model,
                system=prompt.SYSTEM,
                trusted_text=prompt.reference_notes(
                    pack, listing, filter_result, stage, len(shown)
                ),
                untrusted_text=prompt.seller_text(listing),
                photos=shown,
                json_schema=VERDICT_JSON_SCHEMA,
                max_output_tokens=read.max_output_tokens,
                listing_id=listing.listing_id,
            )
        )
        verdict, wrong = _verdict(response.data, pack)
        if verdict is None:
            raise AIBadResponse(f"the answer breaks the schema: {wrong}")
        log.info("judged %s, %s, prompt %s", listing.listing_id, stage, prompt.PROMPT_VERSION)
        return JudgeResult(
            listing_id=listing.listing_id,
            stage=stage,
            verdict=verdict,
            ai_model=response.ai_model,
            judged_at=self._clock.now(),
            cost_micro_usd=response.cost_micro_usd,
        )


def _verdict(data: dict[str, object], pack: Pack) -> tuple[JudgeVerdict | None, str]:
    # Haiku 5.5 may change the capitals of enum values. All ours, and all model ids, are lower case.
    lowered = {k: v.strip().lower() if isinstance(v, str) else v for k, v in data.items()}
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
    if verdict.model_id is not None and pack.model(verdict.model_id) is None:
        changes["model_id"] = None
    return verdict.model_copy(update=changes), ""
