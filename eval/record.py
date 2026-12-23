"""Recorded Claude answers, so that a report can be repeated without paying again.

`RecordedAI` stands between the judge package and the real PaidAI. The key is listing, model,
prompt version (system prompt, schema, output limit) and a digest of everything else that was sent
(pack text, listing text, photos), so a changed prompt or pack can never be answered with an old
result, and nobody has to remember to raise a version number.

Spend is counted by the real PaidAI, which reserves and settles in the ledger with scope BUILD.
This file only adds a limit per run.
"""

import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path

from contracts.config import AIConfig
from contracts.errors import AIBadResponse, AIUnavailable, BudgetExceeded
from contracts.interfaces import Clock, PaidAI
from contracts.models import AIRequest, AIResponse, AIUsage, Model, UtcDatetime
from contracts.rules import cost_micro_usd

TOKENS_PER_PHOTO = 1500  # the plan's assumption
OUTPUT_TOKENS = 500  # likewise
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
    version = _digest(r.system, schema, str(r.max_output_tokens))[:12]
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


def _load(path: Path) -> list[Record]:
    if not path.is_file():
        return []
    data = path.read_bytes()
    if data and not data.endswith(b"\n"):  # a crash while writing: drop the torn last line
        data = data[: data.rfind(b"\n") + 1]
        path.write_bytes(data)
    return [Record.model_validate_json(line) for line in data.splitlines() if line.strip()]
