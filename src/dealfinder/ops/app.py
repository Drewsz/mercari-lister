"""Joins the packages and runs them until a signal or a crash."""

import asyncio
import logging
import signal
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from contracts.config import Config, Secrets
from contracts.errors import DealfinderError, DeliveryUnknown, NotDelivered, NotifyError
from contracts.interfaces import Clock, ListingSource, Notifier, Store
from contracts.models import Notice, NoticeKind, SpendScope
from contracts.packs import Pack
from contracts.ratelimit import MercariRateLimiter
from contracts.watches import Targets, seed_watches
from dealfinder.ops.packages import Factories

STOP_SECONDS = 12.0  # launchd kills after ExitTimeOut, 30 s
CLOSE_SECONDS = 8.0
NOTICE_SECONDS = 8.0
NOTICE_RETRY_SECONDS = 60.0
KEY_NOTICE = "ops_key_notice_at"
CRASH_NOTICE = "ops_crash_notice_at"
_log = logging.getLogger(__name__)

NO_KEY_REASONS = {
    "login": "the AWS login has expired. Run `aws login` on the Mac, then restart the app",
    "network": "AWS could not be reached at start. Restart the app when the network works",
    "refused": "AWS refused to hand over the key, or the entry is not a Claude key. Check "
    "[claude_key] in config.local.toml and the AWS account, then restart the app",
    "history": "the AWS tool is set to keep a history (cli_history), which would write the key to "
    "a file. Turn that off in ~/.aws/config, then restart the app",
    "no_cli": "the AWS command line tool was not found. Install it, then restart the app",
}
UNKNOWN_REASON = "the app was started without a key"


class AppCrashed(DealfinderError):
    """A part that should run for ever stopped."""


async def serve(
    config: Config,
    secrets: Secrets,
    packs: Mapping[str, Pack],
    factories: Factories,
    clock: Clock,
    no_key_reason: str,
) -> None:
    """Run until SIGTERM or SIGINT."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(_log_loop_error)
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await run_app(config, secrets, packs, factories, clock, no_key_reason, stop)


async def run_app(
    config: Config,
    secrets: Secrets,
    packs: Mapping[str, Pack],
    factories: Factories,
    clock: Clock,
    no_key_reason: str,
    stop: asyncio.Event,
) -> None:
    store = factories.store(config.storage, clock)
    source: ListingSource | None = None
    try:
        if seeded := seed_watches(store, packs):
            _log.info("first start: made %d watches, one for each pack", seeded)
        targets = Targets(packs, store)
        for watch_id, problem in targets.problems().items():
            _log.warning("watch %s cannot work: %s", watch_id, problem)
        limiter = MercariRateLimiter(
            config.storage.limiter_state_path,
            clock,
            seconds_per_request=config.pace.seconds_per_request,
            max_per_day=config.pace.max_requests_per_day,
        )
        if limiter.blocked_reason() is not None:
            # Not an error here: the pipeline stops, tells the owner and waits for /pause off.
            _log.warning("a Mercari block still stands")
        ledger = factories.ledger(config.storage, config.ai, clock)
        judge = watch_parser = None
        if secrets.anthropic_api_key is not None:
            paid_ai = factories.paid_ai(
                secrets.anthropic_api_key,
                config.storage,
                ledger,
                SpendScope.RUNNING,
                config.ai,
                clock,
            )
            judge = factories.judge(paid_ai, targets, config.ai, clock)
            watch_parser = factories.watch_parser(paid_ai, packs, config.ai)
        telegram = factories.telegram(
            secrets.telegram_bot_token,
            config.telegram,
            store,
            targets,
            watch_parser,
            config.pace,
            config.deal,
            clock,
        )
        source = factories.source(
            limiter, clock, secrets.seller_salt, config.storage.log_dir / "unread"
        )
        pipeline = factories.pipeline(
            source=source,
            limiter=limiter,
            listing_filter=factories.listing_filter(targets),
            deduper=factories.deduper(store, config),
            pricing=factories.pricing(store, targets, config, clock),
            judge=judge,
            ledger=ledger,
            notifier=telegram,
            store=store,
            targets=targets,
            config=config,
            clock=clock,
        )
        _log.info(
            "started: %d active watches, %d packs, Claude %s",
            len(targets.active()),
            len(packs),
            "on" if judge else "off",
        )
        workers = [
            asyncio.create_task(pipeline.run(), name="pipeline"),
            asyncio.create_task(telegram.run(pipeline), name="telegram"),
        ]
        helper = asyncio.create_task(
            _key_notice(telegram, store, clock, None if judge else no_key_reason), name="key notice"
        )
        try:
            await _until_stopped(workers, helper, stop)
        except AppCrashed as e:
            await _crash_notice(telegram, store, clock, str(e))
            raise
        _log.info("stopped")
    finally:
        if source is not None:
            try:
                await asyncio.wait_for(source.close(), CLOSE_SECONDS)
            except Exception:
                _log.warning("the browser did not close cleanly", exc_info=True)
        store.close()


async def _until_stopped(
    workers: list[asyncio.Task[None]], helper: asyncio.Task[None], stop: asyncio.Event
) -> None:
    stopping = asyncio.create_task(stop.wait())
    await asyncio.wait([*workers, stopping], return_when=asyncio.FIRST_COMPLETED)
    ended = next((t for t in workers if t.done()), None)
    everything: list[asyncio.Task[Any]] = [*workers, helper, stopping]
    for task in everything:
        task.cancel()
    done, stuck = await asyncio.wait(everything, timeout=STOP_SECONDS)
    for task in stuck:
        _log.error("%s did not stop in time", task.get_name())
    for task in done:
        if not task.cancelled() and (error := task.exception()) and task is not ended:
            _log.error("%s failed while stopping", task.get_name(), exc_info=error)
    if ended is not None:
        cause = None if ended.cancelled() else ended.exception()
        if cause is None and stop.is_set():
            return
        what = type(cause).__name__ if cause else "it ended by itself"
        raise AppCrashed(f"{ended.get_name()} ({what})") from cause


def _due(store: Store, clock: Clock, key: str, gap: timedelta) -> bool:
    last = store.get_state(key)
    return not last or clock.now() - datetime.fromisoformat(last) >= gap


async def _key_notice(telegram: Notifier, store: Store, clock: Clock, reason: str | None) -> None:
    """Tell the owner that Claude is off and how to fix it: once a day at most, however often the
    app restarts, and again after a start that had a key."""
    if reason is None:
        store.set_state(KEY_NOTICE, "")
        return
    if not _due(store, clock, KEY_NOTICE, timedelta(days=1)):
        return
    text = (
        f"Claude is off: {NO_KEY_REASONS.get(reason, UNKNOWN_REASON)}. "
        "Until then only the text filters run, alerts are marked 'check yourself', and watches are "
        "changed with buttons and commands, not sentences."
    )
    while True:
        try:
            await telegram.send_notice(Notice(kind=NoticeKind.TEXT_ONLY, text=text))
        except NotDelivered:
            await clock.sleep(NOTICE_RETRY_SECONDS)
            continue
        except DeliveryUnknown:
            pass
        store.set_state(KEY_NOTICE, clock.now().isoformat())
        return


async def _crash_notice(telegram: Notifier, store: Store, clock: Clock, what: str) -> None:
    """Best effort, once an hour at most. The text names the error type only."""
    if not _due(store, clock, CRASH_NOTICE, timedelta(hours=1)):
        return
    text = f"The app crashed: {what}. It will be restarted. Details are in its log."
    try:
        await asyncio.wait_for(
            telegram.send_notice(Notice(kind=NoticeKind.ERROR, text=text)), NOTICE_SECONDS
        )
        store.set_state(CRASH_NOTICE, clock.now().isoformat())
    except (NotifyError, TimeoutError):
        _log.warning("could not tell the owner about the crash")


def _log_loop_error(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """The default handler prints the repr of the exception, which may quote a listing."""
    _log.error("event loop: %s", context.get("message"), exc_info=context.get("exception"))
