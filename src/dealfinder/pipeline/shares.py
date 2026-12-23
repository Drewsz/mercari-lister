"""How many listings and second reads each watch had today, against its share."""

from collections import Counter
from datetime import datetime, timedelta

from contracts.config import PaceConfig
from contracts.interfaces import Clock
from contracts.rules import jst_day, may_spend, share_of
from dealfinder.pipeline.schedule import Schedule
from dealfinder.pipeline.state import Memory

COLLECT_BROAD = timedelta(hours=1)


class Shares:
    def __init__(self, schedule: Schedule, memory: Memory, pace: PaceConfig, clock: Clock) -> None:
        self._schedule = schedule
        self._memory = memory
        self._pace = pace
        self._clock = clock

    def may_open(self, watch_id: str) -> bool:
        """A new listing. The watch's backlog does not count against its share, or it would keep
        new deals closed; the day's total holds all the same."""
        now, saved, per_day = self._today(), self._memory.saved, self._pace.openings_per_day
        if saved.opened.total() >= per_day:
            return False
        share = share_of(watch_id, self._schedule.targets.demands(), per_day)
        used = saved.opened[watch_id] - saved.opened_backlog[watch_id]
        return may_spend(now, used, saved.opened.total(), share, per_day)

    def may_open_backlog(self, watch_id: str) -> bool:
        """At most half of the watch's own share, and only while the day so far has left openings
        over: what is kept for the hours to come is for new listings. A quarter more is kept back,
        because most listings come in the evening."""
        now, per_day = self._today(), self._pace.openings_per_day
        saved, demands = self._memory.saved, self._schedule.targets.demands()
        if saved.opened_backlog[watch_id] >= share_of(watch_id, demands, per_day) // 2:
            return False
        return may_spend(now, 0, saved.opened.total(), 0, per_day * 3 // 4)

    def count_opening(self, watch_id: str, *, backlog: bool) -> None:
        self._today()
        self._memory.saved.opened[watch_id] += 1
        self._memory.saved.opened_backlog[watch_id] += backlog
        self._memory.save()

    def take_second_read(self, watch_id: str) -> bool:
        """True, and counted, if the watch may have one more."""
        now, saved = self._today(), self._memory.saved
        per_day, demands = self._pace.second_reads_per_day, self._schedule.targets.demands()
        share, used = share_of(watch_id, demands, per_day), saved.second_reads
        if not may_spend(now, used[watch_id], used.total(), share, per_day):
            return False
        saved.second_reads[watch_id] += 1
        self._memory.save()
        return True

    def note_too_broad(self, watch_id: str) -> None:
        """For the day's notice, unless that has gone out."""
        now, saved = self._today(), self._memory.saved
        if saved.broad_day != jst_day(now) and watch_id not in saved.broad:
            saved.broad.append(watch_id)
            saved.broad_since = saved.broad_since or now

    def take_too_broad(self) -> list[str]:
        """The watches to tell the owner about now; empty = nothing to tell. Once per JST day, and
        a while after the first, so that one notice can name them all."""
        now, saved = self._today(), self._memory.saved
        if not saved.broad_since or now - saved.broad_since < COLLECT_BROAD:
            return []
        found = [i for i in saved.broad if self._schedule.targets.is_active(i)]
        saved.broad, saved.broad_since = [], None
        if found:
            saved.broad_day = jst_day(now)
        self._memory.save()
        return found

    def _today(self) -> datetime:
        now, saved = self._clock.now(), self._memory.saved
        if saved.shares_day != jst_day(now):
            saved.shares_day = jst_day(now)
            saved.opened, saved.second_reads = Counter(), Counter()
            saved.opened_backlog = Counter()
        return now
