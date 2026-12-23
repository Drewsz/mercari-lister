"""The only code that reaches Mercari. See browser.py for what one "request" really costs."""

from pydantic import SecretBytes

from contracts.interfaces import Clock, ListingSource, RateLimiter
from dealfinder.source_mercari.browser import Browser
from dealfinder.source_mercari.source import MercariSource


def create_source(limiter: RateLimiter, clock: Clock, seller_salt: SecretBytes) -> ListingSource:
    return MercariSource(Browser(), limiter, clock, seller_salt)
