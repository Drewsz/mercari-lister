"""Fake Telegram bot, and a fake pipeline for the bot's /status."""

import asyncio
from datetime import date

from contracts.errors import NotifyError
from contracts.interfaces import Clock, StatusProvider
from contracts.models import (
    Alert,
    DayReport,
    HealthStatus,
    Notice,
    Photo,
    PollPlan,
    RunState,
    SpendTotals,
    WatchPace,
)


class FakeTelegram:
    """Records what would be sent. `fail_with` makes sending raise."""

    def __init__(self) -> None:
        self.alerts: list[tuple[Alert, Photo | None]] = []
        self.silent: list[bool] = []  # one for each alert
        self.notices: list[Notice] = []
        self.fail_with: NotifyError | None = None

    async def send_alert(self, alert: Alert, photo: Photo | None, *, silent: bool = False) -> int:
        if self.fail_with is not None:
            raise self.fail_with
        self.alerts.append((alert, photo))
        self.silent.append(silent)
        return len(self.alerts)

    async def send_notice(self, notice: Notice) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.notices.append(notice)

    async def run(self, status: StatusProvider) -> None:
        await asyncio.Event().wait()


class FakePipeline:
    """Does nothing until cancelled; `health` is what status() returns, change it freely."""

    def __init__(self, clock: Clock) -> None:
        now = clock.now()
        self.health = HealthStatus(
            now=now,
            started_at=now,
            state=RunState.RUNNING,
            last_successful_poll_at=now,
            requests_today=120,
            requests_cap=7000,
            text_only_reason=None,
            spend=SpendTotals(
                running_today_micro_usd=450_000,
                running_cap_micro_usd=2_000_000,
                build_total_micro_usd=0,
                build_cap_micro_usd=20_000_000,
            ),
            reread_count=12,
            late_alerts_24h=0,
            undelivered_alerts=0,
            unknown_delivery_alerts=0,
            active_watches=1,
            poll_plan=PollPlan(
                paces=(WatchPace(watch_id="w1", searches=1, day_minutes=15, night_minutes=30),),
                pages_per_day=88,
                slowed=(),
            ),
            today=DayReport(day=date(2026, 7, 27)),
        )

    def status(self) -> HealthStatus:
        return self.health

    async def run(self) -> None:
        await asyncio.Event().wait()
