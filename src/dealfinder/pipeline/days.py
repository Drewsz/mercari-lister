"""What each day brought, counted as it happens: for /status and for the notice in the morning."""

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from typing import Literal

from contracts.interfaces import Clock
from contracts.models import DayReport, NearMiss, Stop, WatchDay
from contracts.rules import JST, jst_day
from contracts.watches import Targets
from dealfinder.pipeline.state import Counts, Day, Memory

NEAREST = 3
WORTH_TELLING = timedelta(minutes=20)  # a shorter stop costs little
KEEP_STOPS = timedelta(days=2)
MORNING = 8  # JST
MAX_TEXT = 890
Fate = Literal["not_wanted", "too_dear", "no_price", "alerts"]


class Days:
    def __init__(self, memory: Memory, targets: Targets, clock: Clock) -> None:
        self._memory = memory
        self._saved = memory.saved
        self._targets = targets
        self._clock = clock

    def today(self) -> Day:
        today, saved = jst_day(self._clock.now()), self._saved
        if saved.today is None or saved.today.day != today:
            before = today - timedelta(days=1)
            if saved.today is not None:  # else the app is new: yesterday it was not there
                same = saved.today.day == before
                saved.yesterday = saved.today if same else Day(day=before)
            saved.today = Day(day=today)
        return saved.today

    # The caller saves, together with what it did.
    def opened(self, watch_id: str) -> None:
        self._counts(watch_id).opened += 1

    def openings(self, watch_id: str) -> int:
        found = self.today().watches.get(watch_id)
        return found.opened if found else 0

    def idled(self) -> None:
        """One request was made because nothing else was to do."""
        self.today().idle += 1

    def count(self, watch_id: str, fate: Fate) -> None:
        counts = self._counts(watch_id)
        setattr(counts, fate, getattr(counts, fate) + 1)

    def _counts(self, watch_id: str) -> Counts:
        return self.today().watches.setdefault(watch_id, Counts())

    def miss(self, miss: NearMiss) -> None:
        day = self.today()
        found = sorted([*day.nearest, miss], key=lambda m: m.total_jpy / max(m.alert_at_jpy, 1))
        by_listing = {m.url: m for m in reversed(found)}
        day.nearest = [m for m in found if by_listing[m.url] is m][:NEAREST]

    def alerted(self, watch_id: str, url: str) -> None:
        self.count(watch_id, "alerts")
        self.today().nearest = [m for m in self.today().nearest if m.url != url]

    # stops
    def follow(self, cause: str | None, since: datetime | None = None) -> None:
        """What keeps the searches from running now, if anything."""
        now, stop = self._clock.now(), self._saved.stop
        if (stop.reason if stop else None) == cause:
            return
        self._saved.stop = Stop(start=since or now, end=None, reason=cause) if cause else None
        if stop:
            self.stopped(stop.start, now, stop.reason)
        self._memory.save()

    def stopped(self, start: datetime, end: datetime, reason: str) -> None:
        kept = [s for s in self._saved.stops if s.end and s.end > end - KEEP_STOPS]
        if end - start >= WORTH_TELLING:
            kept.append(Stop(start=start, end=end, reason=reason))
        self._saved.stops = kept
        self._memory.save()

    # reports
    def report(self, day: Day | None = None) -> DayReport:
        now, today = self._clock.now(), self.today()
        day = day or today
        waiting: dict[str, int] = {}
        if day is today:
            for c in self._saved.queue.values():
                waiting[c.watch_id] = waiting.get(c.watch_id, 0) + 1
        stops = list(self._saved.stops)
        if (stop := self._saved.stop) and now - stop.start >= WORTH_TELLING:
            stops.append(stop)
        return DayReport(
            day=day.day,
            watches=tuple(
                WatchDay(
                    watch_id=i,
                    name=self._name(i),
                    waiting=waiting.get(i, 0),
                    **day.watches.get(i, Counts()).model_dump(),
                )
                for i in sorted(day.watches.keys() | waiting.keys())
            ),
            nearest=tuple(day.nearest),
            stops=tuple(s for s in stops if jst_day(s.start) <= day.day <= jst_day(s.end or now)),
        )

    def _name(self, watch_id: str) -> str:
        watch = self._targets.watch(watch_id)
        return watch.spec.name if watch else watch_id

    def morning(self) -> str | None:
        """The text of the morning notice, once a day."""
        now, today, saved = self._clock.now(), self.today(), self._saved
        if now.astimezone(JST).hour < MORNING or saved.morning_told == today.day:
            return None
        if saved.yesterday is None or saved.yesterday.day != today.day - timedelta(days=1):
            return None
        saved.morning_told = today.day  # the caller saves, with the notice
        return morning_text(self.report(saved.yesterday), self.report())


def morning_text(yesterday: DayReport, night: DayReport) -> str:
    """Totals, then the nearest misses and the stops, and as many watches as still fit."""
    head = [_totals("Yesterday", yesterday.watches), _totals("Since midnight", night.watches)]
    tail = []
    misses = sorted(
        {m.url: m for m in (*yesterday.nearest, *night.nearest)}.values(),
        key=lambda m: m.total_jpy / max(m.alert_at_jpy, 1),
    )
    if misses:
        tail.append("Closest misses:")
    tail += [
        f"{_short(m.model_name, 30)}: {m.total_jpy:,} yen, alerts at {m.alert_at_jpy:,}. {m.url}"
        for m in misses[:NEAREST]
    ]
    stops = [*yesterday.stops, *(s for s in night.stops if s not in yesterday.stops)]
    if stops:
        tail.append("No searches:")
        tail += [_stop(s, night.day) for s in stops[-3:]]
        if len(stops) > 3:
            tail.append(f"and {len(stops) - 3} shorter or earlier stops")
    else:
        tail.append("The searches ran without a stop.")
    left = MAX_TEXT - len("\n".join([*head, *tail]))
    lines = []
    for w in sorted(yesterday.watches, key=lambda w: (-w.alerts, -w.opened)):
        line = f"{_short(w.name, 40)}: {_figures(w)}"
        if not w.opened and not w.alerts:
            continue
        if len(line) + 1 > left:
            break
        left -= len(line) + 1
        lines.append(line)
    text = [*head, *lines, *tail]
    while len("\n".join(text)) > MAX_TEXT:  # whole lines, so that no link is cut
        text.pop()
    return "\n".join(text)


def _totals(when: str, watches: Sequence[WatchDay]) -> str:
    names = ("opened", "alerts", "not_wanted", "too_dear", "no_price")
    total = WatchDay(
        watch_id="all", name="", **{n: sum(getattr(w, n) for w in watches) for n in names}
    )
    return f"{when}: {_figures(total)}."


def _figures(w: WatchDay) -> str:
    alerts = f"{w.alerts or 'no'} alert{'' if w.alerts == 1 else 's'}"
    rest = w.opened - w.alerts - w.not_wanted - w.too_dear - w.no_price
    why = [
        f"{n} {what}"
        for n, what in (
            (w.not_wanted, "not wanted"),
            (w.too_dear, "too dear"),
            (w.no_price, "without a known price"),
            (rest, "sold or seen before"),
        )
        if n > 0
    ]
    return ", ".join([f"{w.opened} opened", alerts, *why])


def _stop(stop: Stop, today: date) -> str:
    begun = jst_day(stop.start)
    end = _at(stop.end, begun) if stop.end else "now"
    return f"{_at(stop.start, today)} to {end}: {_short(stop.reason, 90)}"


def _at(at: datetime, day: date) -> str:
    """With the date only if it is another day."""
    return at.astimezone(JST).strftime("%H:%M" if jst_day(at) == day else "%-d %b %H:%M")


def _short(text: str, length: int) -> str:
    return text if len(text) <= length else text[: length - 3] + "..."
