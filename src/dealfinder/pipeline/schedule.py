"""When each search of each active watch is due. Everything is worked out from the watches as they
are now, so an edit by the owner needs no restart."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from math import ceil

from contracts.config import PaceConfig
from contracts.interfaces import Store
from contracts.models import PollPlan, Priority, WatchSpec, WatchState
from contracts.packs import PackSearch
from contracts.rules import JST, late_after, no_poll_limit, poll_interval, poll_plan
from contracts.watches import Targets


class Changed(Exception):
    """The owner changed or stopped the watch while it was being worked on: put the work down.
    What is still wanted is in the queue and is done again under the new rules."""


@dataclass(frozen=True)
class DueSearch:
    key: str  # watch_id:keywords
    watch_id: str
    search: PackSearch
    due_at: datetime


class Schedule:
    def __init__(self, targets: Targets, store: Store, pace: PaceConfig) -> None:
        self.targets = targets
        self._store = store
        self._pace = pace
        self._plan: PollPlan | None = None
        self._plan_for: tuple[int, int | None] | None = None

    def plan(self) -> PollPlan:
        minutes = self._store.global_settings().poll_minutes
        now_for = (self._store.watches_revision(), minutes)
        if self._plan is None or now_for != self._plan_for:
            self._plan = poll_plan(self.targets.demands(), self._pace, minutes)
            self._plan_for = now_for
        return self._plan

    def interval(self, watch_id: str, at: datetime) -> timedelta:
        pace = self.plan().pace_of(watch_id)
        if pace is None:  # not active any more
            return timedelta(minutes=self._pace.day_poll_minutes)
        return poll_interval(at, self._pace, pace)

    def shortest(self, at: datetime) -> timedelta:
        paces = self.plan().paces
        fallback = timedelta(minutes=self._pace.day_poll_minutes)
        return min((poll_interval(at, self._pace, p) for p in paces), default=fallback)

    def silence_limit(self, since: datetime, now: datetime) -> timedelta:
        """So long without a good poll is worth telling. The slower pace counts at 02:00/06:00."""
        return no_poll_limit(max(self.shortest(since), self.shortest(now)))

    def late_after(self, watch_id: str, at: datetime) -> timedelta:
        return late_after(self.interval(watch_id, at), self._pace)

    def searches(self) -> dict[str, tuple[str, PackSearch]]:
        """Key -> watch and search, of all active watches."""
        return {
            f"{t.watch_id}:{s.keywords}": (t.watch_id, s)
            for t in self.targets.active()
            for s in t.searches
        }

    def due(
        self, now: datetime, started: Mapping[str, datetime], retries: Mapping[str, datetime]
    ) -> list[DueSearch]:
        """The longest overdue first. One that never ran is due now."""
        found = []
        for key, (watch_id, search) in self.searches().items():
            due_at = self.next_at(watch_id, now, started.get(key), retries.get(key))
            if due_at <= now:
                found.append(DueSearch(key, watch_id, search, due_at))
        return sorted(found, key=lambda d: d.due_at)

    def next_at(
        self, watch_id: str, now: datetime, started: datetime | None, retry: datetime | None
    ) -> datetime:
        """By the pace of the present hour, so 02:00 and 06:00 JST count at once."""
        if started is None or started > now:  # never, or the system clock was moved back
            return now
        regular = started + self.interval(watch_id, now)
        return min(regular, retry) if retry else regular

    def pages_due(self, now: datetime, until: datetime, started: Mapping[str, datetime]) -> int:
        """How many search pages fall due before `until`, at the pace of each hour on the way."""
        local = now.astimezone(JST).replace(minute=0, second=0, microsecond=0)
        changes = (self._pace.night_start_hour_jst, self._pace.night_end_hour_jst)
        hours = [local + timedelta(hours=h) for h in range(1, 25)]
        times = [now, *(h for h in hours if h.hour in changes and h < until), until]
        spans = list(pairwise(times))
        pages = 0
        for key, (watch_id, _) in self.searches().items():
            last = started.get(key)
            for start, end in spans:
                every = self.interval(watch_id, start)
                due = start if last is None or last > now else max(start, last + every)
                if due < end:
                    count = ceil((end - due) / every)
                    last, pages = due + (count - 1) * every, pages + count
        return pages

    # A piece of work takes a stamp at its start and checks it after each wait.
    def stamp(self, watch_id: str) -> WatchSpec:
        """Without what cannot change the work: the name, the priority and the mutes, which every
        decision looks up afresh."""
        watch = self.targets.watch(watch_id)
        if watch is None or not self.targets.is_active(watch_id):
            raise Changed
        same = {"name": "", "priority": Priority.NORMAL, "muted_models": ()}
        return watch.spec.model_copy(update=same)

    def check(self, watch_id: str, stamp: WatchSpec) -> None:
        if self.stamp(watch_id) != stamp:
            raise Changed

    def stopped(self, watch_id: str) -> bool:
        """Paused or deleted by the owner. A watch whose pack is missing is not stopped."""
        watch = self.targets.watch(watch_id)
        return watch is None or watch.state is not WatchState.ACTIVE
