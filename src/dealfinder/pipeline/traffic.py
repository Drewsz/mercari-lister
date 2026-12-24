"""The one door to Mercari: every request of the pipeline goes through Traffic.ask, one at a time.
It checks pause and block before each request, and records a block the moment it happens."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime

from contracts.errors import (
    RequestBudgetExhausted,
    SourceBlocked,
    SourceChanged,
    SourceError,
    SourceUnavailable,
    SourceUnreadable,
)
from contracts.interfaces import Clock, ListingSource, RateLimiter, SettingsStore
from contracts.models import SearchQuery
from contracts.rules import jst_day
from dealfinder.pipeline.budget import Budget
from dealfinder.pipeline.state import Memory

ASK_SECONDS = 120.0  # real time; a hung browser must not hang the whole app
OUTAGE_AFTER = 3  # failures in a row
MAX_REFUSED = 200
_log = logging.getLogger(__name__)


def reason(e: Exception) -> str:
    """For the log. Only our own errors are quoted: another's message may hold listing text."""
    name = type(e).__name__
    return f"{name}: {e}" if isinstance(e, SourceError) else name


class Halted(Exception):
    """No Mercari request may be made now. Unfinished work stays where it is."""


class Traffic:
    def __init__(
        self,
        source: ListingSource,
        limiter: RateLimiter,
        store: SettingsStore,
        memory: Memory,
        budget: Budget,
        clock: Clock,
    ) -> None:
        self.source = source
        self._limiter = limiter
        self._store = store
        self._memory = memory
        self._budget = budget
        self._clock = clock
        self._exhausted_on: date | None = None
        self._failures = 0
        self.failing_since: datetime | None = None
        # The store said "blocked" when we last looked, before a restart included.
        self._blocked = memory.saved.block_told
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

    async def ask[A, T](
        self, call: Callable[[A], Awaitable[T]], argument: A, *, due_search: bool = False
    ) -> T:
        """Raises Halted, SourceUnavailable, SourceChanged, or ValueError from the source. Only a
        due search may use what is kept back for the searches."""
        self.follow_block()
        if not self.is_open or not (due_search or self._budget.spare() > 0):
            raise Halted
        try:
            async with asyncio.timeout(ASK_SECONDS):
                answer = await call(argument)
        except SourceBlocked as e:
            if isinstance(argument, str) and "://" not in argument:
                refused = self._memory.saved.refused
                refused.append(argument)
                del refused[:-MAX_REFUSED]
                self._memory.save()
            self._block(f"{str(e)[:120] or 'refused'}, asking for {_what(argument)}")
            raise Halted from e
        except RequestBudgetExhausted as e:
            self._exhausted_on = jst_day(self._clock.now())
            self.problem = "the daily request cap is used up; it starts again at 00:00 JST"
            _log.warning("daily Mercari request cap reached")
            raise Halted from e
        except SourceUnreadable:
            self._failures = max(self._failures + 1, OUTAGE_AFTER)
            self.failing_since = self.failing_since or self._clock.now()
            self.problem = "Mercari's pages could not be read; one test search every 15 minutes"
            raise
        except (SourceUnavailable, TimeoutError) as e:
            self._failures += 1
            self.failing_since = self.failing_since or self._clock.now()
            self.problem = "Mercari could not be reached"
            raise SourceUnavailable("no answer") from e
        except SourceChanged:
            self._failures, self.failing_since = 0, None
            self.problem = "Mercari's pages could not be read"
            raise
        except Exception:
            self.problem = "an unexpected error"
            raise
        self._failures, self.failing_since = 0, None
        return answer

    def follow_block(self) -> None:
        """Lift the block if the owner has cleared it in the store. Take over one that another
        process met: they all share the limiter."""
        if self._store.global_settings().blocked_reason is not None:
            self._blocked = True
        elif self._blocked:
            self.source.clear_block()
            self._blocked = False
        elif (reason := self._limiter.blocked_reason()) is not None:
            self._block(reason[:200] or "Mercari refused a request")

    def _block(self, reason: str) -> None:
        settings = self._store.global_settings()
        self._store.save_global_settings(settings.model_copy(update={"blocked_reason": reason}))
        self._blocked = True  # only once it is saved, so that a failed save cannot lift the block
        self.problem = "Mercari blocked the app"
        _log.error("Mercari blocked the app; all requests stopped: %s", reason)


def _what(argument: object) -> str:
    if isinstance(argument, SearchQuery):
        return "a search page"
    text = str(argument)
    return "a photo" if "://" in text else f"the page of listing {text[:20]}"
