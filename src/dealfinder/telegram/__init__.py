"""Telegram for one owner: alerts, and everything about his watches."""

from pydantic import SecretStr

from contracts.config import DealConfig, PaceConfig, TelegramConfig
from contracts.interfaces import Clock, Store, TelegramBot, WatchParser
from contracts.watches import Targets
from dealfinder.telegram.bot import Bot
from dealfinder.telegram.transport import Api

__all__ = ["create_telegram"]


def create_telegram(
    token: SecretStr,
    telegram: TelegramConfig,
    store: Store,
    targets: Targets,
    watch_parser: WatchParser | None,
    pace: PaceConfig,
    deal: DealConfig,
    clock: Clock,
) -> TelegramBot:
    return Bot(Api(token), telegram, store, targets, watch_parser, pace, deal, clock)
