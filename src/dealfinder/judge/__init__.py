"""Reads a listing with Claude, under hard spending caps."""

from pydantic import SecretStr

from contracts.config import AIConfig, StorageConfig
from contracts.interfaces import Clock, Judge, PaidAI, SpendLedger, WatchParser
from contracts.models import SpendScope
from contracts.watches import Targets
from contracts.wiring import Packs

from .client import ClaudeClient
from .judge import ClaudeJudge
from .ledger import SqliteLedger
from .prompt import PROMPT_VERSION
from .watch_parser import ClaudeWatchParser

__all__ = [
    "PROMPT_VERSION",
    "create_judge",
    "create_ledger",
    "create_paid_ai",
    "create_watch_parser",
]


def create_ledger(storage: StorageConfig, ai: AIConfig, clock: Clock) -> SpendLedger:
    return SqliteLedger(storage.ledger_path, ai, clock)


def create_paid_ai(
    api_key: SecretStr,
    storage: StorageConfig,
    ledger: SpendLedger,
    scope: SpendScope,
    ai: AIConfig,
    clock: Clock,
) -> PaidAI:
    return ClaudeClient(api_key, storage, ledger, scope, ai, clock)


def create_judge(paid_ai: PaidAI, targets: Targets, ai: AIConfig, clock: Clock) -> Judge:
    return ClaudeJudge(paid_ai, targets, ai, clock)


def create_watch_parser(paid_ai: PaidAI, packs: Packs, ai: AIConfig) -> WatchParser:
    return ClaudeWatchParser(paid_ai, packs, ai)
