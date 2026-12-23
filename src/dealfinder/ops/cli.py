"""Command line entry point. The start script and launchd rely on the exit codes:

0   stopped on purpose; launchd leaves it stopped
1   crashed; launchd starts it again
75  another copy is running; launchd tries again later
78  the owner must fix something. Under launchd this becomes 0, or it would retry for ever
"""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import SecretBytes, SecretStr

from contracts.clock import SystemClock
from contracts.config import (
    ENV_CONFIG_PATH,
    Config,
    Secrets,
    load_config,
)
from contracts.errors import ConfigError, PackError
from contracts.packs import Pack, load_packs
from dealfinder.ops.app import serve
from dealfinder.ops.files import AlreadyRunning, load_salt, prepare_folders, single_instance
from dealfinder.ops.keys import take_keys
from dealfinder.ops.logs import log_to_file, log_to_stderr
from dealfinder.ops.packages import real_factories

ENV_SUPERVISED = "DEALFINDER_SUPERVISED"  # set in the launchd plist
ENV_NO_KEY_REASON = "DEALFINDER_NO_KEY_REASON"  # set by the start script
EXIT_CRASH, EXIT_BUSY, EXIT_CONFIG = 1, 75, 78
_log = logging.getLogger("dealfinder")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dealfinder")
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="check config and packs, then print where the start script finds the keys",
    )
    parser.add_argument(
        "--places",
        action="store_true",
        help="only print those places; works while the app runs (for scripts/eval.sh)",
    )
    args = parser.parse_args(argv)
    os.umask(0o077)
    supervised = os.environ.get(ENV_SUPERVISED) == "1"
    log_to_stderr([])
    try:
        token, api_key = take_keys()  # first of all, before any child process
        log_to_stderr([token, api_key])
        config_path = Path(os.environ.get(ENV_CONFIG_PATH) or "config.local.toml")
        config = load_config(config_path)
        if args.places:
            sys.stdout.write(_key_places(config))
            return 0
        packs = load_packs(config.storage.packs_dir)
        if not packs:
            _log.warning("no packs in %s: watches work without them", config.storage.packs_dir)
        prepare_folders(config.storage, config_path.parent)
        # Beside the ledger, so that all checkouts share it: they share one bot.
        with single_instance(config.storage.ledger_path.parent / "dealfinder.lock"):
            if args.preflight:
                sys.stdout.write(_key_places(config))
                return 0
            _run(config, packs, token, api_key, supervised=supervised)
        return 0
    except AlreadyRunning as e:
        _log.error("%s", str(e))
        return EXIT_BUSY
    except (ConfigError, PackError) as e:
        _log.error("cannot start: %s", e)
        return 0 if supervised and not (args.preflight or args.places) else EXIT_CONFIG
    except Exception:
        _log.critical("crashed", exc_info=True)
        return EXIT_CRASH


def _run(
    config: Config, packs: dict[str, Pack], token: str, api_key: str, *, supervised: bool
) -> None:
    if not token:
        raise ConfigError("no Telegram token; start the app with scripts/start.sh")
    log_to_file(config.storage.log_dir, [token, api_key], keep_stderr=not supervised)
    secrets = Secrets(
        telegram_bot_token=SecretStr(token),
        anthropic_api_key=SecretStr(api_key) if api_key else None,
        seller_salt=SecretBytes(load_salt(config.storage.seller_salt_path)),
    )
    reason = os.environ.get(ENV_NO_KEY_REASON, "")
    asyncio.run(serve(config, secrets, packs, real_factories(), SystemClock(), reason))


def _key_places(config: Config) -> str:
    """Lines for the scripts: names of entries and the ledger's path, never a key."""
    places = (
        config.telegram.keychain_account,
        config.telegram.keychain_service,
        config.claude_key.aws_region,
        config.claude_key.secret_id,
        str(config.storage.ledger_path.resolve()),
    )
    if any(not p or not p.isprintable() or p.startswith("-") for p in places):
        raise ConfigError("an empty or malformed value in [telegram], [claude_key] or ledger_path")
    return "".join(f"{p}\n" for p in places)
