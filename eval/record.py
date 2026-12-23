"""Recorded Claude answers, so that a report can be repeated without paying again.

`RecordedAI` stands between the judge package and the real PaidAI. The key is listing, model,
prompt version (system prompt, schema, output limit, effort) and a digest of everything else that
was sent (notes, listing text, photos), so a changed prompt, pack or watch can never be answered
with an old result, and nobody has to remember to raise a version number.

Spend is counted by the real PaidAI, which reserves and settles in the ledger with scope BUILD.
This file adds a limit per run, and `KeepForHeldout`, which stops tuning before it eats into the
money for the held-out run.
"""

import hashlib
import json
import os
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from contracts.config import AIConfig
from contracts.errors import AIBadResponse, AIUnavailable, BudgetExceeded
from contracts.interfaces import Clock, PaidAI, SpendLedger
from contracts.models import (
    AIRequest,
    AIResponse,
    AIUsage,
    Model,
    SpendEntry,
    SpendScope,
    SpendTotals,
    UtcDatetime,
)
from contracts.rules import cost_micro_usd

TOKENS_PER_PHOTO = 1500  # the plan's assumption
OUTPUT_TOKENS = 500  # likewise
HELDOUT_MICRO_USD = 17_000_000  # of the build budget, for the held-out run
ENOUGH_TO_MEASURE = 20  # from here on, the mean of recorded costs replaces the assumptions


class NotRecorded(AIUnavailable):
    """This answer would have to be paid for, and this run may not pay."""


class Record(Model):
    listing_id: str
    ai_model: str
    prompt_version: str
    request_digest: str
    at: UtcDatetime
    response: AIResponse | None  # None: billed, but unusable

    @property
    def key(self) -> tuple[str, ...]:
        return (self.listing_id, self.ai_model, self.prompt_version, self.request_digest)


def _digest(*parts: str | bytes) -> str:
    h = hashlib.sha256()
    for part in parts:
        data = part.encode() if isinstance(part, str) else part
        h.update(len(data).to_bytes(8, "big") + data)
    return h.hexdigest()


def request_key(r: AIRequest) -> tuple[str, str, str, str]:
    schema = json.dumps(r.json_schema, sort_keys=True)
    version = _digest(r.system, schema, str(r.max_output_tokens), r.effort)[:12]
    rest = _digest(r.trusted_text, r.untrusted_text, *(p.content for p in r.photos))
    return (r.listing_id or "", r.ai_model, version, rest)


class RecordedAI:
    """A PaidAI. With `inner` None it only replays, and notes in `missing` what it lacks."""

    def __init__(
        self,
        path: Path,
        ai: AIConfig,
        clock: Clock,
        inner: PaidAI | None = None,
        limit_micro_usd: int = 0,
        *,
        retry_failed: bool = False,
    ) -> None:
        self._path = path
        self._ai = ai
        self._clock = clock
        self._inner = inner
        self._limit = limit_micro_usd
        self._retry_failed = retry_failed
        self._records = {r.key: r for r in _load(path)}
        self.spent_micro_usd = 0  # this run; a call under way or failed counts at its estimate
        self.missing: dict[tuple[str, ...], AIRequest] = {}
        self.versions: set[str] = set()  # prompt versions met in this run

    async def complete(self, request: AIRequest) -> AIResponse:
        key = request_key(request)
        self.versions.add(f"{request.ai_model}/{key[2]}")
        known = self._records.get(key)
        if known and (known.response or not self._retry_failed):
            if known.response is None:
                raise AIBadResponse("recorded: the answer was unusable")
            return known.response
        if self._inner is None:
            self.missing[key] = request
            raise NotRecorded("not judged yet")
        estimate = self.estimate(request)
        if self.spent_micro_usd + estimate > self._limit:
            raise BudgetExceeded("the limit for this run is reached")
        self.spent_micro_usd += estimate
        try:
            response = await self._inner.complete(request)
        except AIBadResponse:
            self._save(key, None)
            raise
        except BudgetExceeded:
            self.spent_micro_usd -= estimate  # nothing was sent
            raise
        self.spent_micro_usd += response.cost_micro_usd - estimate
        self._save(key, response)
        return response

    def estimate(self, r: AIRequest) -> int:
        costs = [
            x.response.cost_micro_usd
            for x in self._records.values()
            if x.response and x.ai_model == r.ai_model
        ]
        if len(costs) >= ENOUGH_TO_MEASURE:
            return sum(costs) // len(costs)
        text = r.system + r.trusted_text + r.untrusted_text + json.dumps(r.json_schema)
        latin = sum(c.isascii() for c in text)
        tokens = latin // 3 + (len(text) - latin) + TOKENS_PER_PHOTO * len(r.photos)
        usage = AIUsage(input_tokens=tokens, output_tokens=OUTPUT_TOKENS)
        return cost_micro_usd(usage, self._ai.prices[r.ai_model])

    def estimate_all(self, requests: Iterable[AIRequest]) -> int:
        return sum(self.estimate(r) for r in requests)

    def _save(self, key: tuple[str, str, str, str], response: AIResponse | None) -> None:
        listing_id, ai_model, version, rest = key
        record = Record(
            listing_id=listing_id,
            ai_model=ai_model,
            prompt_version=version,
            request_digest=rest,
            at=self._clock.now(),
            response=response,
        )
        self._records[key] = record
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as file:
            file.write(record.model_dump_json() + "\n")
            file.flush()
            os.fsync(file.fileno())


def recorded_cost(path: Path) -> int:
    return sum(r.response.cost_micro_usd for r in _load(path) if r.response)


class KeepForHeldout:
    """The ledger for tuning runs: refuses a reservation, worst case included, that would leave
    less than `keep` of the build budget."""

    def __init__(self, ledger: SpendLedger, keep_micro_usd: int) -> None:
        self._ledger = ledger
        self._keep = keep_micro_usd

    def left(self) -> int:
        t = self._ledger.totals()
        return max(0, t.build_cap_micro_usd - t.build_total_micro_usd - self._keep)

    def reserve(
        self,
        scope: SpendScope,
        purpose: str,
        ai_model: str,
        estimate_micro_usd: int,
        listing_id: str | None = None,
    ) -> int:
        if estimate_micro_usd > self.left():
            raise BudgetExceeded("the rest of the build budget is kept for the held-out run")
        return self._ledger.reserve(scope, purpose, ai_model, estimate_micro_usd, listing_id)

    def settle(self, entry_id: int, usage: AIUsage, actual_micro_usd: int) -> None:
        self._ledger.settle(entry_id, usage, actual_micro_usd)

    def totals(self) -> SpendTotals:
        return self._ledger.totals()

    def entries(self, since: datetime) -> list[SpendEntry]:
        return self._ledger.entries(since)


def _load(path: Path) -> list[Record]:
    if not path.is_file():
        return []
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):  # a crash while writing: drop the torn last line
        data = data[: data.rfind(b"\n") + 1]
        path.write_bytes(data)
    return [Record.model_validate_json(line) for line in data.splitlines() if line.strip()]
