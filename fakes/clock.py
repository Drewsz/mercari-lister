"""A clock that moves only when told to, or when something sleeps on it."""

import asyncio
import heapq
import itertools
from datetime import UTC, datetime, timedelta

START = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)  # 21:00 JST; the fixtures' observed_at


class FakeClock:
    """`auto=True` (default): sleep() returns at once and moves the time forward. For one task.
    `auto=False`: sleepers wait until the test calls `await advance(seconds)`. For several tasks."""

    def __init__(self, start: datetime = START, *, auto: bool = True) -> None:
        self._now = start
        self._mono = 0.0
        self._auto = auto
        self._order = itertools.count()
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self.slept: list[float] = []  # every sleep asked for

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if self._auto or seconds <= 0:
            self._move(max(0.0, seconds))
            await _yield()
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self._mono + seconds, next(self._order), waiter))
        await waiter

    async def advance(self, seconds: float) -> None:
        """Move forward, waking sleepers in order and letting them run."""
        end = self._mono + seconds
        await _settle()
        while self._sleepers and self._sleepers[0][0] <= end:
            due, _, waiter = heapq.heappop(self._sleepers)
            self._move(due - self._mono)
            if not waiter.done():
                waiter.set_result(None)
            await _settle()
        self._move(end - self._mono)

    def jump(self, delta: timedelta) -> None:
        """The Mac slept: wall time moves, monotonic time does not, nobody wakes."""
        self._now += delta

    def _move(self, seconds: float) -> None:
        self._mono += seconds
        self._now += timedelta(seconds=seconds)


async def _yield() -> None:
    await asyncio.wait([asyncio.ensure_future(_nothing())])


async def _nothing() -> None:
    return None


async def _settle() -> None:
    for _ in range(10):
        await _yield()
