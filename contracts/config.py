"""Config format. Real values live in the gitignored `config.local.toml`; the template is
contracts/config.example.toml. Secrets never go in config: they arrive through a pipe
(dealfinder.ops.keys), or in the environment of a container."""

import tomllib
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

from pydantic import Field, SecretBytes, SecretStr, ValidationError

from contracts.errors import ConfigError
from contracts.models import Effort, Model

PLACEHOLDER = "REPLACE_ME"


class TelegramConfig(Model):
    owner_chat_id: int  # the only chat ever written to or answered; 0 = placeholder
    keychain_account: str
    keychain_service: str


class ClaudeKeyConfig(Model):
    """Where the start script finds the Claude key. Swap keys by changing `secret_id`."""

    aws_region: str
    secret_id: str


class StorageConfig(Model):
    """Relative paths are resolved against the folder of the config file; ~ is expanded."""

    db_path: Path
    ledger_path: Path  # one file for all checkouts, so the build cap is really shared
    limiter_state_path: Path  # one file for all processes that reach Mercari
    seller_salt_path: Path
    log_dir: Path
    packs_dir: Path
    retention_days: int = Field(default=30, gt=0, le=30)


class PaceConfig(Model):
    """How much is asked of Mercari. One "request" means one page or photo opened by us and is
    what the limits count; loading one page makes the browser fetch many files behind it (about
    86 with images blocked), so the real load is far higher than these numbers.

    Telegram can slow the poll down but not beyond these values."""

    day_poll_minutes: int = Field(default=15, ge=5)
    night_poll_minutes: int = Field(default=30, ge=5)
    night_start_hour_jst: int = Field(default=2, ge=0, le=23)
    night_end_hour_jst: int = Field(default=6, ge=0, le=24)
    seconds_per_request: float = Field(default=5.0, ge=5.0)
    max_requests_per_day: int = Field(default=7000, gt=0, le=17280)
    # Shares of max_requests_per_day.
    max_active_searches: int = Field(default=40, ge=1)
    search_pages_per_day: int = Field(default=3000, ge=1)  # above it watches slow down
    openings_per_day: int = Field(default=600, ge=1)  # new listings opened, ~5 requests each
    second_reads_per_day: int = Field(default=40, ge=1)  # the expensive AI read
    late_margin_minutes: int = Field(default=15, ge=1)  # late = older than one poll plus this
    catch_up_max_pages: int = Field(default=5, ge=1)
    reread_hours: int = Field(default=6, ge=1)
    reread_max_listings: int = Field(default=200, ge=0, le=200)


class DealConfig(Model):
    max_percent_of_usual: int = Field(default=70, gt=0, le=100)
    buyer_pays_shipping_jpy: int = Field(default=1000, ge=0)
    min_sales: int = Field(default=8, ge=1)
    sold_window_days: int = Field(default=60, gt=0)
    realert_drop_percent: int = Field(default=10, gt=0, lt=100)


class AIPrice(Model):
    input_usd_per_mtok: Decimal = Field(gt=0)
    output_usd_per_mtok: Decimal = Field(gt=0)


class ReadConfig(Model):
    model: str
    max_photos: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    effort: Effort = "medium"


class AIConfig(Model):
    running_cap_usd_per_day: Decimal = Field(default=Decimal(2), ge=0, le=2)
    build_cap_usd: Decimal = Field(default=Decimal(20), ge=0, le=20)
    max_parallel_calls: int = Field(default=2, ge=1, le=2)
    first_read: ReadConfig
    second_read: ReadConfig
    prices: dict[str, AIPrice]  # by model name; a model without a price cannot be called


class Config(Model):
    telegram: TelegramConfig
    claude_key: ClaudeKeyConfig
    storage: StorageConfig
    pace: PaceConfig
    deal: DealConfig
    ai: AIConfig

    def placeholders(self) -> list[str]:
        """Settings still to be filled in. Empty when the config is ready to run."""
        found = [
            f"{section}.{key}"
            for section, values in self.model_dump().items()
            for key, value in values.items()
            if value == PLACEHOLDER
        ]
        if self.telegram.owner_chat_id == 0:
            found.append("telegram.owner_chat_id")
        return found


class Secrets(Model):
    """Held in memory only. Printing it shows asterisks."""

    telegram_bot_token: SecretStr
    anthropic_api_key: SecretStr | None  # None = text filters only
    seller_salt: SecretBytes  # 32 random bytes, made once by ops, file mode 0600


ENV_TELEGRAM_TOKEN = "TELEGRAM_BOT_TOKEN"  # noqa: S105 - a variable name, not a token
ENV_ANTHROPIC_KEY = "ANTHROPIC_API_KEY"
ENV_CONFIG_PATH = "DEALFINDER_CONFIG"  # default: ./config.local.toml


def parse_config(data: Mapping[str, object], base_dir: Path) -> Config:
    try:
        config = Config.model_validate(data)
    except ValidationError as e:
        fields = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise ConfigError(f"invalid config: {fields}") from None  # never echo the values
    for read in (config.ai.first_read, config.ai.second_read):
        if read.model not in config.ai.prices:
            raise ConfigError(f"ai.prices has no entry for {read.model}")
    paths = {
        name: base_dir / value.expanduser()
        for name, value in config.storage
        if isinstance(value, Path)
    }
    return config.model_copy(update={"storage": config.storage.model_copy(update=paths)})


def load_config(path: Path, *, allow_placeholders: bool = False) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path} not found; copy contracts/config.example.toml") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    config = parse_config(data, path.resolve().parent)
    if not allow_placeholders and (missing := config.placeholders()):
        raise ConfigError(f"{path}: fill in {', '.join(missing)}")
    return config
