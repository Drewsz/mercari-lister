"""The one door to Mercari: every request of the pipeline goes through Traffic.ask, one at a time.
It checks pause and block before each request, and records a block the moment it happens."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date

from contracts.errors import (
    RequestBudgetExhausted,
    SourceBlocked,
    SourceChanged,
    SourceUnavailable,
)
from contracts.interfaces import Clock, ListingSource, SettingsStore
from contracts.rules import jst_day

ASK_SECONDS = 120.0  # real time; a hung browser must not hang the whole app
OUTAGE_AFTER = 3  # failures in a row
_log = logging.getLogger(__name__)


class Halted(Exception):
    """No Mercari request may be made now. Unfinished work stays where it is."""


class Traffic:
    def __init__(self, source: ListingSource, store: SettingsStore, clock: Clock) -> None:
        self.source = source
        self._store = store
        self._clock = clock
        self._exhausted_on: date | None = None
        self._failures = 0
        self.problem = "no search has worked yet"

    @property
    def exhausted(self) -> bool:
        return self._exhausted_on == jst_day(self._clock.now())

    @property
    def is_open(self) -> bool:
        settings = self._store.global_settings()
        return not (settings.paused or settings.blocked_reason is not None or self.exhausted)

    @property
    def outage(self) -> bool:
        """Several requests in a row failed: only searches are tried until one works."""
        return self._failures >= OUTAGE_AFTER

    async def ask[A, T](self, call: Callable[[A], Awaitable[T]], argument: A) -> T:
        """Raises Halted, SourceUnavailable, SourceChanged, or ValueError from the source."""
        if not self.is_open:
            raise Halted
        try:
            async with asyncio.timeout(ASK_SECONDS):
                answer = await call(argument)
        except SourceBlocked as e:
            self._block(str(e)[:200] or "Mercari refused a request")
            raise Halted from e
        except RequestBudgetExhausted as e:
            self._exhausted_on = jst_day(self._clock.now())
            self.problem = "the daily request cap is used up; it starts again at 00:00 JST"
            _log.warning("daily Mercari request cap reached")
            raise Halted from e
        except (SourceUnavailable, TimeoutError) as e:
            self._failures += 1
            self.problem = "Mercari could not be reached"
            raise SourceUnavailable("no answer") from e
        except SourceChanged:
            self._failures = 0
            self.problem = "Mercari's pages could not be read"
            raise
        self._failures = 0
        return answer

    def _block(self, reason: str) -> None:
        settings = self._store.global_settings()
        self._store.save_global_settings(settings.model_copy(update={"blocked_reason": reason}))
        self.problem = "Mercari blocked the app"
        _log.error("Mercari blocked the app; all requests stopped")
