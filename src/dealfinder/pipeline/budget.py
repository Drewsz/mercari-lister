"""The day's requests. The search pages still due today are kept back; the rest is spread over the
hours that are left."""

from datetime import datetime, timedelta

from contracts.config import Config
from contracts.interfaces import Clock, RateLimiter
from contracts.rules import JST, may_spend, share_of
from dealfinder.pipeline.days import Days
from dealfinder.pipeline.schedule import Schedule
from dealfinder.pipeline.state import Memory

IDLE_PERCENT = 25  # of the day's requests


class Budget:
    def __init__(
        self,
        schedule: Schedule,
        limiter: RateLimiter,
        memory: Memory,
        days: Days,
        config: Config,
        clock: Clock,
    ) -> None:
        self._schedule = schedule
        self._limiter = limiter
        self._saved = memory.saved
        self._memory = memory
        self._days = days
        self._pace = config.pace
        self._clock = clock
        # The page and all the photos the second read may need: what is begun is also finished.
        self._listing = 2 + config.ai.second_read.max_photos
        self._hour: tuple[datetime, int] | None = None
        self._since = clock.now()
        self._spare_then = 0

    def spare(self) -> int:
        """What may be asked today beside the searches, with one page more for each of them: for a
        retry, or a second page after a stop."""
        now = self._clock.now()
        left = self._pace.max_requests_per_day - self._limiter.requests_today().count
        due = self._schedule.pages_due(now, midnight(now), self._saved.attempts)
        return left - due - len(self._schedule.searches())

    def has_room(self) -> bool:
        """For one more listing, all its photos included."""
        return self.spare() >= self._listing

    def hour_has_room(self, *, urgent: bool = False) -> bool:
        """What is spare when an hour begins is spread evenly over the time left until 00:00 JST.
        So what one hour leaves over goes to all that follow, and what was spent before does not
        count again. Evenly, because a deal found late in the hour must not wait for the next.

        What is urgent may use later hours too, but leaves them half: on a day with little left it
        must not wait for hours, nor may one broad watch use up the day with it."""
        now, spare = self._clock.now(), self.spare()
        hour = now.replace(minute=0, second=0, microsecond=0), self._schedule.plan().pages_per_day
        if hour != self._hour:
            self._hour, self._since, self._spare_then = hour, now, spare
        end = midnight(now)
        to_keep = self._spare_then * ((end - now) / (end - self._since))
        return spare >= self._listing and spare >= (to_keep / 2 if urgent else to_keep)

    def idle_has_room(self) -> bool:
        """For work that nobody waits for. It gets no more than a part of the day, so that the
        quiet hours leave over what the busy ones need."""
        most = self._pace.max_requests_per_day * IDLE_PERCENT // 100
        return self._days.today().idle < most and self.hour_has_room()

    def take_second_read(self, watch_id: str) -> bool:
        """True, and counted, if the watch may have one more."""
        now, used = self._clock.now(), self._days.today().second_reads
        per_day, demands = self._pace.second_reads_per_day, self._schedule.targets.demands()
        share = share_of(watch_id, demands, per_day)
        if not may_spend(now, used[watch_id], used.total(), share, per_day):
            return False
        used[watch_id] += 1
        self._memory.save()
        return True


def midnight(now: datetime) -> datetime:
    """The next 00:00 JST, when a new day of requests begins."""
    day = now.astimezone(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    return day + timedelta(days=1)
