"""Fake Mercari: serves listings held in memory."""

import hashlib
import io
import unicodedata
from collections.abc import Iterable

from PIL import Image

from contracts.errors import RequestBudgetExhausted, SourceBlocked, SourceError
from contracts.fixtures import ListingFixture, to_summary
from contracts.interfaces import Clock, RateLimiter
from contracts.models import (
    ListingDetail,
    Photo,
    RequestCount,
    SaleFormat,
    SearchPage,
    SearchQuery,
)
from contracts.rules import jst_day


class FakeRateLimiter:
    """Counts, never waits. Test the real waiting with contracts.ratelimit and a FakeClock."""

    def __init__(self, clock: Clock, max_per_day: int = 7000) -> None:
        self._clock = clock
        self._max = max_per_day
        self.count = 0
        self._blocked: str | None = None

    async def acquire(self) -> None:
        if self._blocked is not None:
            raise SourceBlocked(self._blocked)
        if self.count >= self._max:
            raise RequestBudgetExhausted("fake cap")
        self.count += 1

    def requests_today(self) -> RequestCount:
        return RequestCount(day=jst_day(self._clock.now()), count=self.count)

    def block(self, reason: str) -> None:
        self._blocked = reason or "blocked"

    def blocked_reason(self) -> str | None:
        return self._blocked

    def clear_block(self) -> None:
        self._blocked = None


def draw(url: str) -> bytes:
    """A small PNG that depends only on the URL: blocks of grey, so photo hashes differ."""
    seed = hashlib.sha256(url.encode()).digest() * 3
    tiny = Image.frombytes("L", (9, 8), seed[:72])
    out = io.BytesIO()
    tiny.resize((288, 256), Image.Resampling.NEAREST).save(out, "PNG")
    return out.getvalue()


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


class FakeSource:
    """Search matches titles that contain every word of the keywords; "*" matches all.

    Change the market with put / change / remove. `fail_with` makes every call raise it; after a
    SourceBlocked every call raises until clear_block, even with `fail_with` unset."""

    PAGE_SIZE = 30

    def __init__(
        self, fixtures: Iterable[ListingFixture], limiter: RateLimiter, clock: Clock
    ) -> None:
        self._listings = {f.listing.listing_id: f.listing for f in fixtures}
        self._limiter = limiter
        self._clock = clock
        self.fail_with: SourceError | None = None
        self.calls: list[tuple[str, str]] = []  # ("search" | "detail" | "photo", argument)
        self.closed = False
        self._blocked = False

    def put(self, listing: ListingDetail) -> None:
        self._listings[listing.listing_id] = listing

    def change(self, listing_id: str, **update: object) -> None:
        """e.g. change(id, price_jpy=4000) or change(id, status=ListingStatus.SOLD)."""
        self.put(self._listings[listing_id].model_copy(update=update))

    def remove(self, listing_id: str) -> None:
        del self._listings[listing_id]

    async def _request(self, kind: str, argument: str) -> None:
        if self._blocked:
            raise SourceBlocked("blocked earlier")
        await self._limiter.acquire()
        self.calls.append((kind, argument))
        if self.fail_with is not None:
            self._blocked = isinstance(self.fail_with, SourceBlocked)
            raise self.fail_with

    async def search(self, query: SearchQuery) -> SearchPage:
        await self._request("search", query.keywords)
        words = [] if query.keywords == "*" else _fold(query.keywords).split()
        low = query.price_min_jpy or 0
        high = query.price_max_jpy if query.price_max_jpy is not None else 10**9
        found = [
            x
            for x in self._listings.values()
            if x.status is query.status
            and x.sale_format is SaleFormat.FIXED_PRICE
            and low <= x.price_jpy <= high
            and all(w in _fold(x.title) for w in words)
        ]
        found.sort(key=lambda x: x.listed_at or x.observed_at, reverse=True)
        start = (query.page - 1) * self.PAGE_SIZE
        now = self._clock.now()
        return SearchPage(
            query=query,
            fetched_at=now,
            listings=tuple(
                to_summary(x).model_copy(update={"observed_at": now})
                for x in found[start : start + self.PAGE_SIZE]
            ),
            has_more=len(found) > start + self.PAGE_SIZE,
        )

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        await self._request("detail", listing_id)
        listing = self._listings.get(listing_id)
        return listing and listing.model_copy(update={"observed_at": self._clock.now()})

    async def fetch_photo(self, url: str) -> Photo | None:
        known = {u for x in self._listings.values() for u in (*x.photo_urls, x.thumbnail_url)}
        if url not in known:
            raise ValueError("photo url does not come from a listing")
        await self._request("photo", url)
        return Photo(url=url, media_type="image/png", content=draw(url))

    def clear_block(self) -> None:
        self._blocked = False
        self._limiter.clear_block()

    async def close(self) -> None:
        self.closed = True
