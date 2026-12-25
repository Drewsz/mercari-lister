"""ListingSource on top of the browser and the parser."""

import asyncio
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from pydantic import SecretBytes

from contracts.errors import (
    ListingRefused,
    SourceBlocked,
    SourceChanged,
    SourceUnavailable,
    SourceUnreadable,
)
from contracts.interfaces import Clock, RateLimiter
from contracts.models import (
    Comment,
    ItemCondition,
    ListingDetail,
    ListingStatus,
    ListingSummary,
    Photo,
    SaleFormat,
    SearchPage,
    SearchQuery,
    SellerRating,
    Shipping,
)
from contracts.privacy import hash_seller_id
from dealfinder.source_mercari import parse
from dealfinder.source_mercari.browser import PHOTO_HOSTS, LoadedPhoto, PageLoader, is_refusal
from dealfinder.source_mercari.unread import Unread

_CONDITIONS = {
    "新品、未使用": ItemCondition.NEW,
    "未使用に近い": ItemCondition.LIKE_NEW,
    "目立った傷や汚れなし": ItemCondition.GOOD,
    "やや傷や汚れあり": ItemCondition.FAIR,
    "傷や汚れあり": ItemCondition.POOR,
    "全体的に状態が悪い": ItemCondition.BAD,
}
_STATUS = {ListingStatus.ON_SALE: parse.ON_SALE, ListingStatus.SOLD: parse.SOLD}
_MAX_UNREADABLE = 3  # pages in a row: from here on only a test search now and then
_TEST_EVERY = timedelta(minutes=15)
_MAX_TESTS = 4  # unreadable ones, so an hour at least: more likely a block we do not recognise
_REMEMBERED = 120  # listings per search, about one page
_MAX_SEARCHES = 100  # the owner changes the watches at any time, so old searches must go


class MercariSource:
    """Results leave out auctions and Shops products.

    To spare Mercari, a repeated first-page search is not scrolled when the last listing visible
    without scrolling was already there last time: everything new is above it. The rest of the page
    is then given from memory, with the `observed_at` of the time it was really read. The memory
    is lost on restart, which only means one full read."""

    def __init__(
        self,
        loader: PageLoader,
        limiter: RateLimiter,
        clock: Clock,
        seller_salt: SecretBytes,
        unread: Unread | None = None,
    ) -> None:
        self._loader = loader
        self._limiter = limiter
        self._clock = clock
        self._salt = seller_salt
        self._lock = asyncio.Lock()  # one page at a time
        self._blocked: str | None = None  # beside the limiter's, in case that cannot be written
        self._unreadable = 0
        self._test_at: datetime | None = None  # while pages are unreadable: the next test search
        loader.on_block = self._record_block
        self._unread = unread or Unread(None, clock)
        self._unread.expire()
        self._html = ""  # of the last page, as far as it was read
        self._shown: tuple[str, int | None] = ("", None)  # its address path and status
        self._last: dict[SearchQuery, tuple[ListingSummary, ...]] = {}

    async def search(self, query: SearchQuery) -> SearchPage:
        self._unread.expire()
        self._refuse_if_unreadable(is_search=True)
        with self._count_unreadable():
            return await self._search(query)

    async def _search(self, query: SearchQuery) -> SearchPage:
        status = _STATUS[query.status]
        url = parse.search_url(
            query.keywords,
            status=status,
            price_min=query.price_min_jpy,
            price_max=query.price_max_jpy,
            page=query.page,
        )
        before = self._last.get(query, ())
        known = {x.listing_id for x in before}

        def complete(result: parse.SearchResult) -> bool:
            return result.unloaded == 0 or result.last_tile_id in known

        html = await self._page(
            url, parse.SEARCH_READY, lambda h: not complete(parse.parse_search(h, status))
        )
        if html is None:
            raise SourceChanged("search page: not found")
        result = parse.parse_search(html, status)
        if not complete(result):
            raise SourceChanged("search page: some listings never loaded")
        now = self._clock.now()
        listings = tuple(
            ListingSummary(
                listing_id=t.listing_id,
                url=parse.item_url(t.listing_id),
                title=t.title,
                price_jpy=t.price_jpy,
                status=query.status,
                sale_format=SaleFormat.FIXED_PRICE,  # the parser leaves the others out
                thumbnail_url=t.thumbnail_url if _is_photo_url(t.thumbnail_url) else None,
                observed_at=now,
            )
            for t in result.tiles
        )
        if result.unloaded:
            fresh = {x.listing_id for x in listings}
            listings += tuple(x for x in before if x.listing_id not in fresh)
            listings = listings[:_REMEMBERED]
        self._unreadable = 0
        if query.page == 1:
            self._last.pop(query, None)
            self._last[query] = listings
            if len(self._last) > _MAX_SEARCHES:
                del self._last[next(iter(self._last))]
        return SearchPage(query=query, fetched_at=now, listings=listings, has_more=result.has_more)

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        self._refuse_if_unreadable()
        with self._count_unreadable():
            return await self._fetch_detail(listing_id)

    async def _fetch_detail(self, listing_id: str) -> ListingDetail | None:
        if not re.fullmatch(r"m\d{1,30}", listing_id):
            raise ValueError("not the id of an ordinary Mercari listing")
        url = parse.item_url(listing_id)
        html = await self._page(url, parse.ITEM_READY, lambda _: False)
        item = None if html is None else parse.parse_item(html, listing_id, self._hash)
        if item is None:
            return None
        if not all(_is_photo_url(u) for u in item.photo_urls):
            raise SourceChanged("item page: a photo is on an unknown server")
        self._unreadable = 0
        now = self._clock.now()
        return ListingDetail(
            listing_id=listing_id,
            url=url,
            title=item.title,
            price_jpy=item.price_jpy,
            status=ListingStatus.SOLD if item.sold else ListingStatus.ON_SALE,
            sale_format=SaleFormat.AUCTION if item.auction else SaleFormat.FIXED_PRICE,
            shipping=_shipping(item.shipping),
            condition=_CONDITIONS.get(item.condition, ItemCondition.UNKNOWN),
            thumbnail_url=item.photo_urls[0],
            seller_hash=item.seller_hash,
            seller_rating=_rating(item.stars_and_reviews),
            # The page only says "4分前", and it is not proven that an edit leaves that alone.
            listed_at=now - item.age if item.age is not None and not item.sold else None,
            observed_at=now,
            description=item.description,
            photo_urls=item.photo_urls,
            comments=tuple(Comment(by_seller=s, text=t) for s, t in item.comments),
            comments_unread=item.comments_unread,
        )

    async def fetch_photo(self, url: str) -> Photo | None:
        if not _is_photo_url(url):
            raise ValueError("not an address on Mercari's photo servers")
        self._refuse_if_unreadable()
        async with self._lock:
            await self._before_request()
            with self._blocks_are_final():
                photo = await self._loader.open_photo(url)
                self._check_status(photo.status, url)
                if photo.status == 200 and _is_web_page(photo):
                    raise SourceBlocked("a web page instead of a photo")
        if photo.status in (404, 410):
            return None
        media_type = _image_type(photo.content)
        if media_type is None:
            # Not counted as an unknown page: listings may simply have photos of another kind.
            said = re.sub(r"[^a-z0-9/+.-]", "", photo.media_type)[:40] or "no type"
            self._unread.keep_photo(photo.content, said)
            name = "AVIF, " if _is_avif(photo.content) else ""
            raise SourceChanged(
                f"photo: not an image we can use ({name}{said}, {len(photo.content)} bytes)"
            )
        self._unreadable = 0
        return Photo(url=url, media_type=media_type, content=photo.content)

    def clear_block(self) -> None:
        self._blocked = None
        self._unreadable = 0
        self._limiter.clear_block()

    async def close(self) -> None:
        async with self._lock:
            await self._loader.close()

    async def _page(self, url: str, ready: str, needs_scroll: Callable[[str], bool]) -> str | None:
        """The page's HTML; None for 404 or 410."""

        def look(html: str) -> bool:
            self._html = html
            return needs_scroll(html)

        async with self._lock:
            self._html = ""
            self._shown = (urlsplit(url).path, 200)  # a page with another status is not scrolled
            await self._before_request()
            with self._blocks_are_final():
                try:
                    page = await self._loader.open_page(url, ready, look)
                except ListingRefused as e:
                    path, status = self._shown
                    self._unread.keep_page(self._html, path=path, status=status, reason=str(e))
                    raise
                self._check_status(page.status, url)
                self._html = page.html
                self._shown = (self._shown[0], page.status)
        return None if page.status in (404, 410) else page.html

    async def _before_request(self) -> None:
        if self._blocked is not None:
            raise SourceBlocked(self._blocked)
        await self._limiter.acquire()  # raises SourceBlocked if any process met a block

    def _record_block(self, reason: str) -> None:
        """At once and for every process. The first reason is kept."""
        if self._blocked is None:
            self._blocked = reason
            with suppress(OSError):  # this process is stopped in any case
                self._limiter.block(reason)

    @contextmanager
    def _blocks_are_final(self) -> Iterator[None]:
        """However the call ended, a block seen during it wins."""
        try:
            yield
        except SourceBlocked as e:
            self._record_block(str(e))
            raise
        finally:
            if self._blocked is not None:
                raise SourceBlocked(self._blocked)

    def _refuse_if_unreadable(self, *, is_search: bool = False) -> None:
        if self._blocked is not None or self._unreadable < _MAX_UNREADABLE:
            return
        now = self._clock.now()
        if not is_search or (self._test_at is not None and now < self._test_at):
            raise SourceUnreadable("waiting for the next test search")
        self._test_at = now + _TEST_EVERY  # also if this one gets no answer

    @contextmanager
    def _count_unreadable(self) -> Iterator[None]:
        try:
            yield
        except SourceChanged as e:
            path, status = self._shown
            self._unread.keep_page(self._html, path=path, status=status, reason=str(e))
            self._unreadable += 1
            if self._unreadable < _MAX_UNREADABLE:
                raise
            if self._unreadable < _MAX_UNREADABLE + _MAX_TESTS:
                self._test_at = self._clock.now() + _TEST_EVERY
                raise SourceUnreadable(f"{self._unreadable} unknown pages in a row: {e}") from e
            self._record_block(f"{self._unreadable} unknown pages in a row, the last: {e}")
            raise SourceBlocked(self._blocked) from None

    @staticmethod
    def _check_status(status: int, url: str) -> None:
        if is_refusal(status, url):
            raise SourceBlocked(f"HTTP {status}")
        if status >= 500:
            raise SourceUnavailable(f"HTTP {status}")
        if status not in (200, 404, 410):
            raise SourceBlocked(f"unexpected HTTP {status}")  # unclear counts as a block

    def _hash(self, seller_id: str) -> str:
        return hash_seller_id(seller_id, self._salt.get_secret_value())


def _rating(found: tuple[float, int] | None) -> SellerRating | None:
    return None if found is None else SellerRating(stars=found[0], reviews=found[1])


def _shipping(text: str) -> Shipping:
    if "送料込み" in text:
        return Shipping.SELLER_PAYS
    return Shipping.BUYER_PAYS if "着払い" in text else Shipping.UNKNOWN


def _is_web_page(photo: LoadedPhoto) -> bool:
    start = photo.content[:1000].lstrip().lower()
    return "html" in photo.media_type or b"<html" in start or start.startswith(b"<!doctype")


def _is_avif(content: bytes) -> bool:
    return content[4:12] in (b"ftypavif", b"ftypavis")


def _image_type(content: bytes) -> str | None:
    """By the first bytes: the server's own word for the type is not always a usual one."""
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def _is_photo_url(url: str | None) -> bool:
    if url is None:
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc in PHOTO_HOSTS
