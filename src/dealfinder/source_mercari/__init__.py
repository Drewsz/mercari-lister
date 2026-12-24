"""The only code that reaches Mercari. See browser.py for what one "request" really costs."""

from pathlib import Path

from pydantic import SecretBytes

from contracts.interfaces import Clock, ListingSource, RateLimiter
from dealfinder.source_mercari.browser import Browser
from dealfinder.source_mercari.source import MercariSource
from dealfinder.source_mercari.unread import Unread


def create_source(
    limiter: RateLimiter, clock: Clock, seller_salt: SecretBytes, unread_dir: Path | None = None
) -> ListingSource:
    """`unread_dir`: a folder of its own for the last few answers that could not be read."""
    return MercariSource(Browser(), limiter, clock, seller_salt, Unread(unread_dir, clock))
