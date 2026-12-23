"""Rotating logs that cannot hold keys or listing text, whatever a package logs.

Three guards: known keys and anything shaped like one are masked; an exception is logged as its
type and code locations, because a message (pydantic's above all) may quote its input; non-ASCII
text is masked, because our own messages are English and listings are Japanese.
"""

import logging
import re
import sqlite3
import sys
import threading
import traceback
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path

from contracts.errors import ConfigError, PackError

MAX_BYTES = 5_000_000
BACKUPS = 5
MAX_MESSAGE = 1000
# These libraries log request URLs (Telegram's holds the bot token) or request bodies.
QUIET = ("httpx", "httpcore", "anthropic", "playwright", "PIL", "asyncio")
_KEY_SHAPES = re.compile(r"sk-ant-[\w-]+|\d{6,12}(?::|%3A)[\w-]{30,}", re.IGNORECASE)
_NON_ASCII = re.compile(r"[^\x00-\x7f]+")
_SAFE_MESSAGES = (ConfigError, PackError, OSError, sqlite3.Error)


def _describe(error: BaseException) -> str:
    name = type(error).__name__
    return f"{name}: {error}" if isinstance(error, _SAFE_MESSAGES) else name


class SafeFormatter(logging.Formatter):
    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S%z")
        self._secrets = [s for s in secrets if s]

    def format(self, record: logging.LogRecord) -> str:
        args = record.args
        if isinstance(args, tuple):
            args = tuple(_describe(a) if isinstance(a, BaseException) else a for a in args)
        msg = _describe(record.msg) if isinstance(record.msg, BaseException) else record.msg
        # A copy, so that no cached traceback of another handler is reused.
        clean = logging.LogRecord(
            record.name, record.levelno, record.pathname, record.lineno, msg, args, None
        )
        clean.created, clean.msecs = record.created, record.msecs
        text = self._mask(super().format(clean).replace("\r", " ").replace("\n", " "))
        # Cut after masking: half a key would no longer be recognised.
        text = text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE] + "..."
        if record.exc_info and record.exc_info[1]:
            text += "\n" + self._mask(_trace(record.exc_info[1]))
        return text

    def _mask(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[key]")
        return _NON_ASCII.sub("[text]", _KEY_SHAPES.sub("[key]", text))


def _trace(error: BaseException) -> str:
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = "".join(traceback.format_tb(current.__traceback__))
        parts.append(f"{frames}{_describe(current)}")
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return "\ncaused by:\n".join(parts)


def log_to_stderr(secrets: Iterable[str]) -> None:
    _install(logging.StreamHandler(sys.stderr), secrets, replace=True)
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.captureWarnings(True)
    log = logging.getLogger("dealfinder")
    # Python would print these to stderr in full.
    threading.excepthook = lambda a: log.error("a thread failed", exc_info=a.exc_value)
    sys.unraisablehook = lambda a: log.error("error in clean-up", exc_info=a.exc_value)


def log_to_file(log_dir: Path, secrets: Iterable[str], *, keep_stderr: bool) -> None:
    handler = RotatingFileHandler(
        log_dir / "dealfinder.log", maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8"
    )
    _install(handler, secrets, replace=not keep_stderr)


def _install(handler: logging.Handler, secrets: Iterable[str], *, replace: bool) -> None:
    handler.setFormatter(SafeFormatter(secrets))
    root = logging.getLogger()
    if replace:
        root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
