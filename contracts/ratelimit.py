"""The one Mercari rate limiter. Real, not a stub: F1 needs it before the pipeline exists.

Only source_mercari calls `acquire`. State is a small JSON file behind a file lock, so the app and
F1's capture script share one limit and one daily count even when both run. A block is kept in a
second file beside it, so that a block met by one process stops all of them.
"""

import fcntl
import json
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from contracts.errors import RequestBudgetExhausted, SourceBlocked
from contracts.interfaces import Clock
from contracts.models import RequestCount
from contracts.rules import jst_day

MIN_SECONDS = 5.0


class MercariRateLimiter:
    def __init__(
        self, state_path: Path, clock: Clock, *, seconds_per_request: float, max_per_day: int
    ) -> None:
        if seconds_per_request < MIN_SECONDS:
            raise ValueError(f"the limit is 1 request per {MIN_SECONDS:g} s or slower")
        self._path = state_path
        self._clock = clock
        self._gap = timedelta(seconds=seconds_per_request)
        self._max_per_day = max_per_day
        self._block_path = state_path.with_name(state_path.name + ".blocked")
        state_path.parent.mkdir(parents=True, exist_ok=True)

    async def acquire(self) -> None:
        self._refuse_if_blocked()
        slot = self._book_slot()
        while (wait := (slot - self._clock.now()).total_seconds()) > 0:
            await self._clock.sleep(wait)
        self._refuse_if_blocked()  # another process may have met a block meanwhile

    def block(self, reason: str) -> None:
        self._block_path.write_text(reason or "blocked", encoding="utf-8")

    def blocked_reason(self) -> str | None:
        # exists() first: a block file that cannot be read must still stop everything.
        if not self._block_path.exists():
            return None
        with suppress(OSError, ValueError):
            return self._block_path.read_text(encoding="utf-8") or "blocked"
        return "blocked"

    def clear_block(self) -> None:
        self._block_path.unlink(missing_ok=True)

    def _refuse_if_blocked(self) -> None:
        if (reason := self.blocked_reason()) is not None:
            raise SourceBlocked(reason)

    def requests_today(self) -> RequestCount:
        with self._path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            f.seek(0)
            _, day, count = self._parse(f.read())
        today = jst_day(self._clock.now())
        return RequestCount(day=today, count=count if day == today.isoformat() else 0)

    def _book_slot(self) -> datetime:
        with self._path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            last, day, count = self._parse(f.read())
            now = self._clock.now()
            today = jst_day(now).isoformat()
            if day != today:
                count = 0
            if count >= self._max_per_day:
                if last is None:  # damaged file: write it down, so that tomorrow starts afresh
                    self._write(f, now, today, count)
                raise RequestBudgetExhausted(f"{count} Mercari requests today, the daily cap")
            slot = now if last is None else max(now, last + self._gap)
            if slot - now > timedelta(hours=1):  # the system clock was moved back
                slot = now + self._gap
            self._write(f, slot, today, count + 1)
        return slot

    @staticmethod
    def _write(f: TextIO, slot: datetime, day: str, count: int) -> None:
        f.truncate(0)
        json.dump({"last_slot": slot.isoformat(), "day": day, "count": count}, f)
        f.flush()

    def _parse(self, text: str) -> tuple[datetime | None, str, int]:
        with suppress(ValueError, KeyError, TypeError):
            data = json.loads(text)
            last = datetime.fromisoformat(data["last_slot"]).astimezone(UTC)
            return last, str(data["day"]), int(data["count"])
        if not text:
            return None, "", 0
        # Damaged: the real count is unknown, so treat today's requests as used up.
        return None, jst_day(self._clock.now()).isoformat(), self._max_per_day
