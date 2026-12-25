"""Opens public Mercari pages in an ordinary, unmodified Chromium.

No login, no disguise, no requests of our own to Mercari's internal API. If the plain browser is
refused, that is the answer: we stop.

What one page costs. The limiter counts one page or one photo that we open as one request, but the
page itself then loads much more, Mercari's internal API included. Answers from Mercari's servers,
measured on 2026-12-23:

    search page, nothing blocked, scrolled to the end      204, of which 118 images
    search page, images blocked, empty browser cache       106 to 110
    search page, images blocked, scripts already cached    39 to 41
    item page, images blocked, empty browser cache         101 to 119
    item page, images blocked, scripts already cached      32 to 45, usually about 41
    photo                                                  1

We block images on Mercari's own photo servers and nothing else. Ads and analytics do not load
Mercari's servers, and some of them bring in traffic-quality checks, so they are left alone, like
the anti-fraud script (Forter). Do not add either to BLOCKED_URLS.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from playwright.async_api import Browser as Chromium
from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    Response,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from contracts.errors import ListingRefused, SourceBlocked, SourceError, SourceUnavailable
from dealfinder.source_mercari import parse

PHOTO_HOSTS = ("static.mercdn.net", "assets.mercari-shops-static.com")
BLOCKED_URLS = [f"*://{host}/*" for host in PHOTO_HOSTS]
MERCARI_DOMAINS = ("mercari.com", "mercari.jp", "mercdn.net", "mercari-shops-static.com")
# Asked by every page and always refused to a visitor who is not logged in. The owner allowed
# exactly this address to be ignored (2026-12-23). Never widen it.
IGNORED_REFUSAL = ("api.mercari.jp", "/services/affiliate/user/v1/current_user")
# A deleted listing's own data is refused with 403. The owner allowed that (2026-12-24) only on an
# item page that itself says the listing was deleted, and not twice in a row. Any other such refusal
# is ListingRefused, unless the page shows a sign of a block. Never widen it.
ITEM_DATA = ("api.mercari.jp", "/items/get")
MAX_DELETED_IN_A_ROW = 1

PAGE_TIMEOUT_MS = 45_000
READY_TIMEOUT_MS = 30_000
SETTLE_MS = 1_000  # so that a late refusal is still seen
SCROLL_PX = 900
SCROLL_PAUSE_MS = 500
_log = logging.getLogger(__name__)
MAX_SCROLLS = 25
MAX_MORE_COMMENTS = 5
MORE_TIMEOUT_MS = 2_000

CLOSE_TIMEOUT_S = 5.0

# Guesses, because no real block page has been seen. Only for pages without the expected layout.
REFUSAL_WORDS = (
    "captcha",
    "access denied",
    "forbidden",
    "too many requests",
    "unusual traffic",
    "security check",
    "are human",
    "not a robot",
    "checking your browser",
    "you have been blocked",
    "アクセスが.{0,8}(制限|拒否|集中)",
    "アクセスを.{0,8}(制限|拒否)",
    "不正なアクセス",
    "ロボット",
    "通常と異なる",
    "しばらく(して|時間を)",
    "ログインしてください",
)
_REFUSAL_TEXT = re.compile("|".join(REFUSAL_WORDS), re.IGNORECASE)
CHALLENGE_FRAME = re.compile(
    "captcha|challenge|turnstile|arkose|datadome|perimeterx|px-cloud", re.IGNORECASE
)


def is_mercari(host: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in MERCARI_DOMAINS)


def is_refusal(status: int, url: str) -> bool:
    """A 403 or 429 from any Mercari address, except the one the owner allowed."""
    if status not in (403, 429):
        return False
    parts = urlsplit(url)
    host = parts.hostname or ""
    if status == 403 and (host, parts.path) == IGNORED_REFUSAL:
        return False
    return is_mercari(host)


def may_be_deleted(status: int, url: str) -> bool:
    """A refusal that the page has yet to explain."""
    parts = urlsplit(url)
    return status == 403 and (parts.hostname, parts.path) == ITEM_DATA


def says_deleted(html: str) -> bool:
    return parse.is_deleted(html) and CHALLENGE_FRAME.search(html) is None


def looks_refused(visible_text: str) -> bool:
    """Only for a page without the expected layout: a listing may contain any of these words."""
    return _REFUSAL_TEXT.search(visible_text) is not None


@dataclass(frozen=True)
class LoadedPage:
    status: int
    html: str


@dataclass(frozen=True)
class LoadedPhoto:
    status: int
    media_type: str
    content: bytes


class PageLoader(Protocol):
    """What the source needs from a browser. Tests use a stand-in."""

    on_block: Callable[[str], None]  # called the moment a block is seen, before any clean-up

    async def open_page(
        self, url: str, ready: str, needs_scroll: Callable[[str], bool]
    ) -> LoadedPage: ...

    async def open_photo(self, url: str) -> LoadedPhoto: ...

    async def close(self) -> None: ...


class Browser:
    """One Chromium, started on first use. One context, so scripts are cached between pages."""

    def __init__(self) -> None:
        self.on_block: Callable[[str], None] = lambda _: None
        self._playwright: Playwright | None = None
        self._chromium: Chromium | None = None
        self._context: BrowserContext | None = None
        self.last_html = ""  # memory only; the recorder keeps it when a page cannot be read
        self._doubts: list[str] = []  # refusals of this page's item data
        self._deleted = 0  # pages in a row with such a refusal
        self.answers = 0  # from Mercari's servers for the last page, browser cache excluded

    async def open_page(
        self, url: str, ready: str, needs_scroll: Callable[[str], bool]
    ) -> LoadedPage:
        """Wait for the CSS selector `ready`, then scroll while `needs_scroll(html)` is true."""

        async def visit(page: Page) -> LoadedPage:
            session = await page.context.new_cdp_session(page)
            await session.send("Network.enable")
            session.on("Network.responseReceived", self._count)
            # Unlike page.route this keeps the browser cache working.
            await session.send("Network.setBlockedURLs", {"urls": BLOCKED_URLS})
            response = await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            status = _status(response)
            _check_address(page.url, url)
            if status != 200:
                self.last_html = await page.content()
                if status >= 500:  # challenges are sometimes sent as 503
                    await _refuse_block_page(page, url)
                return LoadedPage(status, "")
            try:
                await page.wait_for_selector(ready, state="attached", timeout=READY_TIMEOUT_MS)
            except PlaywrightTimeout:
                self.last_html = await page.content()
                await _refuse_block_page(page, url)
                return LoadedPage(status, self.last_html)
            await page.wait_for_timeout(SETTLE_MS)
            await _refuse_captcha(page)
            if urlsplit(url).path.startswith("/item/"):
                await _show_comments(page)
            html = await page.content()
            for _ in range(MAX_SCROLLS):
                if not needs_scroll(html):
                    break
                await page.mouse.wheel(0, SCROLL_PX)
                await page.wait_for_timeout(SCROLL_PAUSE_MS)
                html = await page.content()
            _check_address(page.url, url)
            self.last_html = html
            if self._doubts and not says_deleted(html):
                await _refuse_block_page(page, url)
            return LoadedPage(status, html)

        self.last_html, self.answers = "", 0
        self._doubts.clear()
        try:
            loaded = await self._run(visit, item=urlsplit(url).path.startswith("/item/"))
        except SourceBlocked:
            raise
        except SourceError as e:
            if self._doubts:  # whatever went wrong, nothing has explained the refusal
                raise ListingRefused(f"{self._doubts[0]}, on a page that could not be read") from e
            raise
        if not self._doubts:
            self._deleted = 0
            return loaded
        self._deleted += 1
        if not says_deleted(loaded.html):
            raise ListingRefused(f"{self._doubts[0]}, and the page does not say it was deleted")
        if self._deleted > MAX_DELETED_IN_A_ROW:
            raise ListingRefused(f"{self._doubts[0]}, for two deleted listings in a row")
        return loaded

    async def open_photo(self, url: str) -> LoadedPhoto:
        async def visit(page: Page) -> LoadedPhoto:
            response = await page.goto(url, wait_until="commit", timeout=PAGE_TIMEOUT_MS)
            status = _status(response)
            if response is None or (urlsplit(page.url).hostname or "") not in PHOTO_HOSTS:
                raise SourceBlocked("a photo address led somewhere else")
            body = await response.body() if status == 200 else b""
            media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            return LoadedPhoto(status, media_type, body)

        return await self._run(visit)

    async def close(self) -> None:
        chromium, playwright = self._chromium, self._playwright
        self._chromium = self._playwright = self._context = None
        if chromium is not None:
            await _quietly(chromium.close())
        if playwright is not None:
            await _quietly(playwright.stop())

    def _count(self, event: dict[str, Any]) -> None:
        response = event["response"]
        host = urlsplit(response["url"]).hostname or ""
        self.answers += is_mercari(host) and not response.get("fromDiskCache")

    async def _run[T](
        self, visit: Callable[[Page], Coroutine[Any, Any, T]], *, item: bool = False
    ) -> T:
        """Run `visit` in a new tab; the first refusal ends it and closes the browser."""
        refused: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        def watch(response: Response) -> None:
            if is_refusal(response.status, response.url):
                parts = urlsplit(response.url)
                reason = f"HTTP {response.status} from {parts.hostname}{parts.path}"
                if item and may_be_deleted(response.status, response.url):
                    self._doubts.append(reason)
                    return
                self.on_block(reason)
                if not refused.done():
                    refused.set_result(reason)

        async def guarded(page: Page) -> T:
            try:
                return await visit(page)
            except SourceBlocked as e:
                self.on_block(str(e))
                raise

        try:
            page = await (await self._ready_context()).new_page()
            page.on("response", watch)
            task = asyncio.create_task(guarded(page))
            try:
                both: set[asyncio.Future[Any]] = {task, refused}
                await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
                if refused.done():
                    raise SourceBlocked(refused.result())
                return await task
            finally:
                task.cancel()
                await _quietly(page.close())
                await asyncio.wait({task}, timeout=CLOSE_TIMEOUT_S)
                if task.done() and not task.cancelled():
                    task.exception()  # seen, so that asyncio does not complain
        except SourceBlocked:
            await self.close()
            raise
        except SourceError:
            raise
        except PlaywrightTimeout:
            raise SourceUnavailable("the page timed out") from None
        except PlaywrightError as e:
            await self.close()  # start fresh next time
            first_line = (e.message.splitlines() or ["browser error"])[0]
            raise SourceUnavailable(first_line.split(" at http")[0]) from None

    async def _ready_context(self) -> BrowserContext:
        if self._context is None:
            self._playwright = await async_playwright().start()
            self._chromium = await self._playwright.chromium.launch()
            self._context = await self._chromium.new_context()
        return self._context


def _status(response: Response | None) -> int:
    if response is None:
        raise SourceUnavailable("no answer")
    return response.status


def _check_address(actual: str, wanted: str) -> None:
    """A redirect to a login or challenge page has another host or path."""
    a, w = urlsplit(actual), urlsplit(wanted)
    if (a.hostname, a.path.rstrip("/")) != (w.hostname, w.path.rstrip("/")):
        raise SourceBlocked(f"redirected to {a.hostname}{a.path}")


async def _show_comments(page: Page) -> None:
    """The page has them all but shows three. Without the rest the listing can still be read."""
    try:
        for _ in range(MAX_MORE_COMMENTS):
            more = await page.query_selector_all(parse.MORE_COMMENTS)
            if not more:
                return
            await more[0].click(timeout=MORE_TIMEOUT_MS)
            await page.wait_for_timeout(SCROLL_PAUSE_MS)
    except PlaywrightError as e:
        _log.warning("comments not opened: %s", type(e).__name__)


async def _refuse_captcha(page: Page) -> None:
    """For a page with the expected layout: a challenge laid over it."""
    for frame in await page.query_selector_all("iframe[src]"):
        if CHALLENGE_FRAME.search(await frame.get_attribute("src") or "") and (
            await frame.is_visible()
        ):
            raise SourceBlocked("the page shows a CAPTCHA")


async def _refuse_block_page(page: Page, wanted: str) -> None:
    """For a page without the expected layout: look for every sign of a block, shown or not."""
    _check_address(page.url, wanted)
    for frame in await page.query_selector_all("iframe[src]"):
        if CHALLENGE_FRAME.search(await frame.get_attribute("src") or ""):
            raise SourceBlocked("a challenge frame instead of the page")
    if await page.query_selector_all('input[type="password"]'):
        raise SourceBlocked("a login form instead of the page")
    if looks_refused(f"{await page.title()} {await page.inner_text('body')}"):
        raise SourceBlocked("an access or CAPTCHA message instead of the page")


async def _quietly(closing: Awaitable[None]) -> None:
    """Clean-up may fail or hang; it must never hide or delay a block."""
    with suppress(PlaywrightError, TimeoutError):
        await asyncio.wait_for(closing, CLOSE_TIMEOUT_S)
