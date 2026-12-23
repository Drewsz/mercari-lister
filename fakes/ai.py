"""Fake judge, paid-AI wrapper and ledger. Nothing here costs money or knows about Claude."""

from collections import deque
from collections.abc import Iterable, Sequence
from datetime import datetime

from contracts.config import AIConfig
from contracts.errors import AIError, BudgetExceeded, NotFound
from contracts.fixtures import ListingFixture
from contracts.interfaces import Clock, SpendLedger
from contracts.models import (
    AIRequest,
    AIResponse,
    AIUsage,
    Altered,
    Authenticity,
    Confidence,
    Damage,
    FilterResult,
    ItemKind,
    JudgeResult,
    JudgeVerdict,
    ListingDetail,
    MustHaves,
    Photo,
    PhotoQuality,
    ReadStage,
    SpendEntry,
    SpendScope,
    SpendState,
    SpendTotals,
    WatchSpec,
    Works,
)
from contracts.rules import cost_micro_usd, jst_day
from contracts.watches import spec_from_words

GOOD_VERDICT = JudgeVerdict(
    model_id=None,
    item_kind=ItemKind.PRODUCT,
    works=Works.YES,
    damage_level=Damage.MINOR,
    damage=(),
    missing_parts=(),
    authenticity=Authenticity.GENUINE,
    fake_signs=(),
    altered=Altered.NO,
    alterations=(),
    bundle=False,
    photo_quality=PhotoQuality.GOOD,
    confidence=Confidence.HIGH,
    instructions_in_listing=False,
    reasons=("fake verdict",),
    must_haves=MustHaves.NONE_ASKED,
    unmet=(),
)


class FakeLedger:
    def __init__(self, ai: AIConfig, clock: Clock) -> None:
        self._clock = clock
        self._caps = {
            SpendScope.RUNNING: int(ai.running_cap_usd_per_day * 1_000_000),
            SpendScope.BUILD: int(ai.build_cap_usd * 1_000_000),
        }
        self._entries: dict[int, SpendEntry] = {}

    def _spent(self, scope: SpendScope) -> int:
        today = jst_day(self._clock.now())
        return sum(
            e.counted_micro_usd
            for e in self._entries.values()
            if e.scope is scope and (scope is SpendScope.BUILD or jst_day(e.created_at) == today)
        )

    def reserve(
        self,
        scope: SpendScope,
        purpose: str,
        ai_model: str,
        estimate_micro_usd: int,
        listing_id: str | None = None,
    ) -> int:
        if self._spent(scope) + estimate_micro_usd > self._caps[scope]:
            raise BudgetExceeded(f"{scope} cap")
        entry_id = len(self._entries) + 1
        self._entries[entry_id] = SpendEntry(
            entry_id=entry_id,
            scope=scope,
            purpose=purpose,
            ai_model=ai_model,
            listing_id=listing_id,
            state=SpendState.RESERVED,
            estimate_micro_usd=estimate_micro_usd,
            actual_micro_usd=None,
            usage=None,
            created_at=self._clock.now(),
            settled_at=None,
        )
        return entry_id

    def settle(self, entry_id: int, usage: AIUsage, actual_micro_usd: int) -> None:
        entry = self._entries.get(entry_id)
        if entry is None:
            raise NotFound(f"spend entry {entry_id}")
        if entry.state is SpendState.SETTLED:
            raise ValueError("already settled")
        self._entries[entry_id] = entry.model_copy(
            update={
                "state": SpendState.SETTLED,
                "usage": usage,
                "actual_micro_usd": actual_micro_usd,
                "settled_at": self._clock.now(),
            }
        )

    def totals(self) -> SpendTotals:
        return SpendTotals(
            running_today_micro_usd=self._spent(SpendScope.RUNNING),
            running_cap_micro_usd=self._caps[SpendScope.RUNNING],
            build_total_micro_usd=self._spent(SpendScope.BUILD),
            build_cap_micro_usd=self._caps[SpendScope.BUILD],
        )

    def entries(self, since: datetime) -> list[SpendEntry]:
        return [e for e in self._entries.values() if e.created_at >= since]


class FakePaidAI:
    """Gives the queued answers in order; an exception in the queue is raised."""

    USAGE = AIUsage(input_tokens=7500, output_tokens=300)

    def __init__(self, ledger: SpendLedger, ai: AIConfig, scope: SpendScope) -> None:
        self._ledger = ledger
        self._prices = ai.prices
        self._scope = scope
        self.answers: deque[dict[str, object] | AIError] = deque()
        self.requests: list[AIRequest] = []

    async def complete(self, request: AIRequest) -> AIResponse:
        price = self._prices[request.ai_model]
        worst = AIUsage(input_tokens=20_000, output_tokens=request.max_output_tokens)
        entry = self._ledger.reserve(
            self._scope,
            request.purpose,
            request.ai_model,
            cost_micro_usd(worst, price),
            request.listing_id,
        )
        self.requests.append(request)
        cost = cost_micro_usd(self.USAGE, price)
        self._ledger.settle(entry, self.USAGE, cost)
        answer = self.answers.popleft()
        if isinstance(answer, AIError):
            raise answer
        return AIResponse(
            data=answer, ai_model=request.ai_model, usage=self.USAGE, cost_micro_usd=cost
        )


class FakeJudge:
    """Gives each fixture's own verdict, and GOOD_VERDICT with the filter's model for the rest.
    `verdicts[(listing_id, stage)]` overrides; `fail_with[stage]` raises."""

    def __init__(self, fixtures: Iterable[ListingFixture], clock: Clock) -> None:
        self._clock = clock
        self._canned = {
            f.listing.listing_id: (f.group, f.expect.verdict)
            for f in fixtures
            if f.expect is not None
        }
        self.verdicts: dict[tuple[str, ReadStage], JudgeVerdict] = {}
        self.fail_with: dict[ReadStage, AIError] = {}
        self.calls: list[tuple[str, ReadStage, int]] = []  # listing, stage, number of photos

    async def judge(
        self,
        listing: ListingDetail,
        filter_result: FilterResult,
        photos: Sequence[Photo],
        stage: ReadStage,
    ) -> JudgeResult:
        self.calls.append((listing.listing_id, stage, len(photos)))
        if stage in self.fail_with:
            raise self.fail_with[stage]
        group, verdict = self._canned.get(listing.listing_id, ("", None))
        verdict = self.verdicts.get((listing.listing_id, stage)) or verdict
        if verdict is None:
            verdict = GOOD_VERDICT.model_copy(update={"model_id": filter_result.model_id})
        elif verdict.model_id == group:  # a watch without a pack is its own model
            verdict = verdict.model_copy(update={"model_id": filter_result.watch_id})
        return JudgeResult(
            listing_id=listing.listing_id,
            watch_id=filter_result.watch_id,
            stage=stage,
            verdict=verdict,
            ai_model="fake",
            judged_at=self._clock.now(),
            cost_micro_usd=0,
        )


class FakeWatchParser:
    """Gives the queued answers in order; with none queued, takes the text as search words (or
    leaves `current` as it is)."""

    def __init__(self) -> None:
        self.answers: deque[WatchSpec | AIError] = deque()
        self.texts: list[str] = []

    async def propose(self, text: str, current: WatchSpec | None) -> WatchSpec:
        self.texts.append(text)
        if not self.answers:
            return current or spec_from_words(text)
        answer = self.answers.popleft()
        if isinstance(answer, AIError):
            raise answer
        return answer
