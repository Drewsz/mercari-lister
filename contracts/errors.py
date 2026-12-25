"""Every exception that crosses a package boundary. Packages raise these, never library errors."""


class DealfinderError(Exception):
    """Base class."""


# --- source_mercari ---------------------------------------------------------------------------


class SourceError(DealfinderError):
    """Base class for anything ListingSource raises."""


class SourceBlocked(SourceError):
    """A block, CAPTCHA, login wall, 403 or 429. NEVER retried automatically, not even after a
    restart: the pipeline stops all Mercari traffic, saves GlobalSettings.blocked_reason and tells
    the owner. Only the owner clears it (/pause off)."""


class ListingRefused(SourceError):
    """Mercari refused the data of one listing (403) and the page shows no sign of a block. The
    owner allowed (2026-12-24) to go on after it, but only so: this listing is never asked for
    again, nothing at all for 15 minutes, then one search. A second one within the hour is a block.
    The pipeline sees to that; any other caller treats it as SourceBlocked."""


class SourceUnavailable(SourceError):
    """Timeout, 5xx or no connection. The source does not retry; the next poll does. When it is
    not clear whether this is a block, raise SourceBlocked instead."""


class SourceUnreadable(SourceUnavailable):
    """Three pages in a row could not be read, without any sign of a refusal. The source then lets
    one search through every 15 minutes and refuses all else unasked. One readable page ends it;
    after four more unreadable ones it raises SourceBlocked."""


class SourceChanged(SourceError):
    """The page loaded but could not be parsed. Skip it; if every poll fails this way, the
    no-poll warning fires."""


class RequestBudgetExhausted(SourceError):
    """The daily Mercari request cap is used up. No requests until the next JST day."""


# --- judge ------------------------------------------------------------------------------------


class AIError(DealfinderError):
    """Base class for anything PaidAI or Judge raises."""


class BudgetExceeded(AIError):
    """The reservation would pass a cap. Nothing was sent, nothing was billed."""


class AIUnavailable(AIError):
    """No key, key refused, or 429/5xx/timeout after the wrapper's own back-off."""


class AIBadResponse(AIError):
    """Refusal, truncation or output that breaks the schema. It WAS billed and is in the ledger."""


# --- telegram ---------------------------------------------------------------------------------


class NotifyError(DealfinderError):
    """Base class for anything Notifier raises."""


class NotDelivered(NotifyError):
    """Telegram certainly did not accept the message. Safe to send again later."""


class DeliveryUnknown(NotifyError):
    """The connection broke after sending. Do NOT send again: it may have arrived."""


# --- store, config, packs ---------------------------------------------------------------------


class StoreError(DealfinderError):
    """The database failed: disk full, locked, damaged."""


class NotFound(DealfinderError):
    """An id that should exist does not."""


class StaleWatch(DealfinderError):
    """The watch was changed in the meantime. Show it again and let the owner repeat the edit."""


class ConfigError(DealfinderError):
    """Config missing, invalid, or still holding placeholders."""


class PackError(DealfinderError):
    """A pack, case, fixture or label file breaks its format. The message names file and field."""
