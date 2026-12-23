"""Telegram alerts, buttons and commands for one owner."""

from pydantic import SecretStr

from contracts.config import PaceConfig, TelegramConfig
from contracts.interfaces import Clock, Store, TelegramBot
from contracts.wiring import Packs
from dealfinder.telegram.bot import Bot
from dealfinder.telegram.transport import Api

__all__ = ["create_telegram"]


def create_telegram(
    token: SecretStr,
    telegram: TelegramConfig,
    store: Store,
    packs: Packs,
    pace: PaceConfig,
    clock: Clock,
) -> TelegramBot:
    return Bot(Api(token), telegram, store, packs, pace, clock)
