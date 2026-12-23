"""Alerts and notices to the owner. An alert is marked SENDING before the attempt and is tried
again only if Telegram certainly did not take it, so it is never sent twice."""

import asyncio
import logging
from collections import Counter
from collections.abc import Coroutine
from datetime import datetime, timedelta

from contracts.errors import DeliveryUnknown, NotDelivered, SourceError
from contracts.interfaces import Clock, Notifier, Store
from contracts.models import Alert, Notice, NoticeKind, Photo
from contracts.rules import is_late, is_quiet, jst_day
from dealfinder.pipeline.schedule import Schedule
from dealfinder.pipeline.state import Memory
from dealfinder.pipeline.traffic import Halted, Traffic

SEND_SECONDS = 60.0  # real time
RETRY = timedelta(seconds=60)
GIVE_UP_ROUND_AFTER = 3  # failures in one round: Telegram is down, wait for the next round
WITHOUT_PHOTO_AFTER = 3  # failures of one alert: perhaps the photo is what Telegram refuses
MAX_NOTICES = 20
_log = logging.getLogger(__name__)


class Sender:
    def __init__(
        self,
        notifier: Notifier,
        store: Store,
        traffic: Traffic,
        memory: Memory,
        schedule: Schedule,
        clock: Clock,
    ) -> None:
        self._notifier = notifier
        self._store = store
        self._traffic = traffic
        self._memory = memory
        self._schedule = schedule
        self._clock = clock
        self._failures: Counter[int] = Counter()
        self._photos: dict[int, Photo | None] = {}
        self._failed_at: datetime | None = None

    # notices
    def notice(self, kind: NoticeKind, text: str) -> None:
        """Queue one. The caller changes its own "told" flag first: this saves both at once."""
        saved = self._memory.saved
        saved.notices = [*saved.notices, Notice(kind=kind, text=text)][-MAX_NOTICES:]
        self._memory.save()

    def text_only(self, why: str) -> None:
        """At most once per JST day."""
        today = jst_day(self._clock.now())
        if self._memory.saved.text_only_day != today:
            self._memory.saved.text_only_day = today
            self.notice(NoticeKind.TEXT_ONLY, f"{why}. Listings are checked by text filters only.")

    def error(self, error: Exception) -> None:
        """At most once per JST day. Names the type only: a message may quote a listing."""
        today = jst_day(self._clock.now())
        if self._memory.saved.error_day != today:
            self._memory.saved.error_day = today
            name = type(error).__name__
            self.notice(NoticeKind.ERROR, f"Unexpected error: {name}. Details are in the log.")

    # sending
    def keep_photo(self, alert_id: int, photo: Photo | None) -> None:
        """Saves asking Mercari for it again."""
        if photo is not None:
            self._photos[alert_id] = photo

    async def deliver(self, *, alerts: bool) -> None:
        """Send all that waits. After a failure, nothing until RETRY has passed."""
        now = self._clock.now()
        if self._failed_at and timedelta(0) <= now - self._failed_at < RETRY:
            return
        self._failed_at = None
        for notice in list(self._memory.saved.notices):
            if not await _finish(self._send_notice(notice)):
                self._failed_at = self._clock.now()
                break
        if not alerts:
            return
        failed = 0
        # Those that failed least go first, so that one bad alert cannot hold up the others.
        waiting = sorted(self._store.pending_alerts(), key=lambda a: self._failures[a.alert_id])
        for alert in waiting:
            if self._schedule.stopped(alert.watch_id):
                continue
            photo = await self._photo(alert)
            if self._store.global_settings().paused:
                return
            if self._schedule.stopped(alert.watch_id):
                continue  # the next step cancels it
            if not await _finish(self._send_alert(alert, photo)):
                self._failed_at = self._clock.now()
                failed += 1
                if failed == GIVE_UP_ROUND_AFTER:
                    return

    def stopped(self) -> list[Alert]:
        """Alerts that wait, of watches that the owner paused or deleted."""
        waiting = self._store.pending_alerts()
        return [a for a in waiting if self._schedule.stopped(a.watch_id)]

    def cancel(self, alert: Alert) -> None:
        self._store.cancel_alert(alert.alert_id)
        self._photos.pop(alert.alert_id, None)
        self._failures.pop(alert.alert_id, None)

    async def _send_notice(self, notice: Notice) -> bool:
        try:
            async with asyncio.timeout(SEND_SECONDS):
                await self._notifier.send_notice(notice)
        except NotDelivered:
            return False
        except (DeliveryUnknown, TimeoutError):
            _log.warning("a %s notice may not have arrived", notice.kind)
        saved = self._memory.saved
        saved.notices = [n for n in saved.notices if n is not notice]
        self._memory.save()
        return True

    async def _photo(self, alert: Alert) -> Photo | None:
        if self._failures[alert.alert_id] >= WITHOUT_PHOTO_AFTER:
            return None
        if alert.alert_id not in self._photos and alert.photo_url:
            photo = None
            try:
                photo = await self._traffic.ask(self._traffic.source.fetch_photo, alert.photo_url)
            except (Halted, SourceError, ValueError):
                _log.info("alert %d goes without its photo", alert.alert_id)
            self._photos[alert.alert_id] = photo
        return self._photos.get(alert.alert_id)

    async def _send_alert(self, alert: Alert, photo: Photo | None) -> bool:
        """False if this round should slow down."""
        now = self._clock.now()
        late = is_late(alert.event_at, now, self._schedule.late_after(alert.watch_id, now))
        silent = is_quiet(now, self._store.global_settings())
        self._store.mark_sending(alert.alert_id, late=late)
        try:
            async with asyncio.timeout(SEND_SECONDS):
                message_id = await self._notifier.send_alert(
                    self._store.get_alert(alert.alert_id) or alert, photo, silent=silent
                )
        except NotDelivered:
            self._store.mark_pending(alert.alert_id)
            self._failures[alert.alert_id] += 1
            return False
        except Exception as e:
            # It may have arrived. It stays SENDING, is never sent again and shows in /status.
            _log.error("alert %d may not have arrived: %s", alert.alert_id, type(e).__name__)
            return False
        self._store.mark_sent(alert.alert_id, message_id, self._clock.now())
        self._photos.pop(alert.alert_id, None)
        self._failures.pop(alert.alert_id, None)
        return True


async def _finish[T](work: Coroutine[object, object, T]) -> T:
    """On cancellation let a send that is under way end first, then stop. A second cancellation
    breaks it off."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            task.cancel()
        else:
            if not task.cancelled() and (error := task.exception()):
                _log.error("sending failed while stopping: %s", type(error).__name__)
        raise
