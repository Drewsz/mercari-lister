"""Reads a listing with Claude, under hard spending caps."""

from pydantic import SecretStr

from contracts.config import AIConfig, StorageConfig
from contracts.interfaces import Clock, Judge, PaidAI, SpendLedger
from contracts.models import SpendScope
from contracts.wiring import Packs

from .client import ClaudeClient
from .judge import ClaudeJudge
from .ledger import SqliteLedger
from .prompt import PROMPT_VERSION

__all__ = ["PROMPT_VERSION", "create_judge", "create_ledger", "create_paid_ai"]


def create_ledger(storage: StorageConfig, ai: AIConfig, clock: Clock) -> SpendLedger:
    return SqliteLedger(storage.ledger_path, ai, clock)


def create_paid_ai(
    api_key: SecretStr, ledger: SpendLedger, scope: SpendScope, ai: AIConfig, clock: Clock
) -> PaidAI:
    return ClaudeClient(api_key, ledger, scope, ai, clock)


def create_judge(paid_ai: PaidAI, packs: Packs, ai: AIConfig, clock: Clock) -> Judge:
    return ClaudeJudge(paid_ai, packs, ai, clock)
