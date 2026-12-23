"""The one Mercari rate limiter. Real, not a stub: F1 needs it before the pipeline exists.

Only source_mercari calls `acquire`. State is a small JSON file behind a file lock, so the app and
F1's capture script share one limit and one daily count even when both run.
"""

import fcntl
import json
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from contracts.errors import RequestBudgetExhausted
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
        state_path.parent.mkdir(parents=True, exist_ok=True)

    async def acquire(self) -> None:
        slot = self._book_slot()
        while (wait := (slot - self._clock.now()).total_seconds()) > 0:
            await self._clock.sleep(wait)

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
                raise RequestBudgetExhausted(f"{count} Mercari requests today, the daily cap")
            slot = now if last is None else max(now, last + self._gap)
            if slot - now > timedelta(hours=1):  # the system clock was moved back
                slot = now + self._gap
            f.seek(0)
            f.truncate()
            json.dump({"last_slot": slot.isoformat(), "day": today, "count": count + 1}, f)
            f.flush()
        return slot

    @staticmethod
    def _parse(text: str) -> tuple[datetime | None, str, int]:
        with suppress(ValueError, KeyError, TypeError):
            data = json.loads(text)
            last = datetime.fromisoformat(data["last_slot"]).astimezone(UTC)
            return last, str(data["day"]), int(data["count"])
        return None, "", 0
