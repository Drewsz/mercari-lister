"""Short tests for what could get the owner blocked or leak personal data."""

import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image
from pydantic import SecretBytes

from contracts.errors import RequestBudgetExhausted, SourceBlocked, SourceChanged
from contracts.fixtures import load_fixtures
from contracts.models import ItemCondition, SearchQuery, Shipping
from contracts.packs import load_pack
from contracts.ratelimit import MercariRateLimiter
from dealfinder.source_mercari.browser import (
    BLOCKED_URLS,
    LoadedPage,
    LoadedPhoto,
    is_refusal,
    looks_refused,
)
from dealfinder.source_mercari.record import BLOCK_FILE, Recorder
from dealfinder.source_mercari.review import Review, mark, pending, release
from dealfinder.source_mercari.source import MercariSource
from fakes.clock import FakeClock
from fakes.source import FakeRateLimiter, draw
from tests.source_mercari import pages

AFFILIATE = "https://api.mercari.jp/services/affiliate/user/v1/current_user"
QUERY = SearchQuery(keywords="console")


class FakeLoader:
    def __init__(self, html: str = "", status: int = 200) -> None:
        self.html, self.status = html, status
        self.opened: list[str] = []
        self.scrolled: str | None = None  # the page after scrolling
        self.error: Exception | None = None

    async def open_page(
        self, url: str, ready: str, needs_scroll: Callable[[str], bool]
    ) -> LoadedPage:
        self.opened.append(url)
        if self.error:
            raise self.error
        html = self.html
        if self.status == 200 and needs_scroll(html) and self.scrolled:
            html = self.scrolled
        return LoadedPage(self.status, html)

    async def open_photo(self, url: str) -> LoadedPhoto:
        self.opened.append(url)
        return LoadedPhoto(self.status, "image/png", draw(url))

    async def close(self) -> None: ...


def make(loader: FakeLoader) -> tuple[MercariSource, FakeRateLimiter]:
    clock = FakeClock()
    limiter = FakeRateLimiter(clock)
    return MercariSource(loader, limiter, clock, SecretBytes(b"s" * 32)), limiter


def test_only_the_allowed_refusal_is_ignored() -> None:
    assert not is_refusal(403, AFFILIATE + "?a=1")
    assert is_refusal(429, AFFILIATE)
    assert is_refusal(403, AFFILIATE + "/x")
    assert is_refusal(403, "https://api.mercari.jp/v2/entities:search")
    assert is_refusal(429, "https://static.mercdn.net/a.jpg")
    assert not is_refusal(403, "https://ads.example.com/")
    assert looks_refused("Please solve the CAPTCHA")


def test_only_mercari_photo_servers_are_blocked() -> None:
    assert BLOCKED_URLS == ["*://static.mercdn.net/*", "*://assets.mercari-shops-static.com/*"]


@pytest.mark.parametrize("how", ["status", "raised"])
async def test_a_block_stops_every_later_request(how: str) -> None:
    loader = FakeLoader(status=403 if how == "status" else 200)
    loader.error = SourceBlocked("captcha") if how == "raised" else None
    source, limiter = make(loader)
    with pytest.raises(SourceBlocked):
        await source.search(QUERY)
    loader.status, loader.error = 200, None
    for call in (source.search(QUERY), source.fetch_detail("m900")):
        with pytest.raises(SourceBlocked):
            await call
    with pytest.raises(SourceBlocked):
        await source.fetch_photo(pages.PHOTOS[0])
    assert len(loader.opened) == limiter.count == 1


async def test_every_request_waits_for_the_limiter(tmp_path: Path) -> None:
    clock = FakeClock()
    loader = FakeLoader(pages.item())
    limiter = MercariRateLimiter(tmp_path / "s", clock, seconds_per_request=5, max_per_day=3)
    source = MercariSource(loader, limiter, clock, SecretBytes(b"s" * 32))
    start = clock.now()
    await source.fetch_detail("m900")
    await source.fetch_photo(pages.PHOTOS[0])
    loader.html = pages.search(pages.tile("m1"))
    await source.search(QUERY)
    assert clock.now() - start >= timedelta(seconds=10)
    with pytest.raises(RequestBudgetExhausted):
        await source.search(QUERY)
    assert len(loader.opened) == 3


async def test_photos_come_only_from_mercari_photo_servers() -> None:
    loader = FakeLoader()
    source, _ = make(loader)
    for url in (
        "https://example.com/a.jpg",
        "http://static.mercdn.net/a.jpg",
        "https://static.mercdn.net.example.com/a.jpg",
        "https://x@static.mercdn.net/a.jpg",
    ):
        with pytest.raises(ValueError, match="photo servers"):
            await source.fetch_photo(url)
    assert loader.opened == []


async def test_item_page_is_read_without_the_seller() -> None:
    source, _ = make(FakeLoader(pages.item()))
    detail = await source.fetch_detail("m900")
    assert detail is not None
    assert (detail.price_jpy, detail.condition) == (1200, ItemCondition.FAIR)
    assert detail.shipping is Shipping.BUYER_PAYS
    assert detail.photo_urls == tuple(pages.PHOTOS)
    text = detail.model_dump_json()
    assert pages.SELLER_ID not in text
    assert pages.SELLER_NAME not in text


async def test_search_leaves_out_auctions_and_shops_and_scrolls_only_for_news() -> None:
    first = [
        pages.tile("m5"),
        pages.tile("m4", price="現在 ¥900"),
        pages.tile("x", href="/shops/product/abc"),
        pages.tile("m3"),
    ]
    loader = FakeLoader(pages.search(*first, pages.EMPTY_TILE))
    source, _ = make(loader)
    with pytest.raises(SourceChanged):  # nothing known yet, and scrolling did not fill the page
        await source.search(QUERY)
    loader.scrolled = pages.search(*first, pages.tile("m2"))
    ids = [x.listing_id for x in (await source.search(QUERY)).listings]
    assert ids == ["m5", "m3", "m2"]
    loader.scrolled = None
    loader.html = pages.search(pages.tile("m6"), *first, pages.EMPTY_TILE)
    ids = [x.listing_id for x in (await source.search(QUERY)).listings]
    assert ids == ["m6", "m5", "m3", "m2"]


@pytest.mark.parametrize(
    "html",
    [
        "<main>something new</main>",
        "<main></main><script>出品された商品がありません</script>",
        pages.search(pages.EMPTY_TILE),
        pages.search(pages.tile("m1"), sort="score:desc"),
        pages.search(pages.tile("m1"), status="sold_out|trading"),
    ],
)
async def test_an_unknown_search_page_is_never_an_empty_result(html: str) -> None:
    source, _ = make(FakeLoader(html))
    with pytest.raises(SourceChanged):
        await source.search(QUERY)


ROOT = Path(__file__).resolve().parents[2]


async def test_recorder_resumes_and_releases_only_reviewed_photos(tmp_path: Path) -> None:
    pack = load_pack(ROOT / "packs" / "gba-sp.yaml")
    loader = FakeLoader()

    class Pages(FakeLoader):
        async def open_page(
            self, url: str, ready: str, needs_scroll: Callable[[str], bool]
        ) -> LoadedPage:
            loader.opened.append(url)
            if "/item/" in url:
                return LoadedPage(200, pages.item("GBA SP 本体 〒123-4567 090-1234-5678"))
            sold = "sold_out" in url
            status = "sold_out|trading" if sold else "on_sale"
            return LoadedPage(200, pages.search(pages.tile("m900"), status=status))

    source, _ = make(Pages())
    requests = []
    for _ in range(2):
        recorder = Recorder(source, tmp_path / "raw")
        await recorder.run(recorder.pages(pack, 1))
        await recorder.run(recorder.listings(pack, ["m900"], "general"))
        requests.append(len(loader.opened))
    assert requests[0] == requests[1]

    raw, out = tmp_path / "raw" / pack.id, tmp_path / "out" / pack.id
    saved = (raw / "m900.json").read_text()
    assert "123-4567" not in saved
    assert "090-1234" not in saved
    mark(raw, "m900", "a", Review(hide={"m900-1.png": ((0, 0, 20, 20),)}))
    assert (pending(raw, "a"), len(pending(raw, "b"))) == ([], 1)
    assert release(raw, out) == (0, 1)
    assert load_fixtures(tmp_path / "out") == []
    mark(raw, "m900", "b", Review(drop=("m900-2.png",)))
    assert release(raw, out) == (1, 0)
    (fixture,) = load_fixtures(tmp_path / "out")
    assert [p.file for p in fixture.photos] == ["m900-1.jpg"]
    with Image.open(io.BytesIO((out / "m900-1.jpg").read_bytes())) as image:
        covered = image.convert("L").crop((0, 0, 50, 50)).tobytes()
    assert max(covered) < 10
    assert not list(raw.glob("m900-*"))


async def test_recorder_stays_stopped_after_a_block(tmp_path: Path) -> None:
    pack = load_pack(ROOT / "packs" / "gba-sp.yaml")
    loader = FakeLoader(status=429)
    for _ in range(2):  # a new source each time, as after a restart
        source, _ = make(loader)
        recorder = Recorder(source, tmp_path)
        with pytest.raises(SourceBlocked):
            await recorder.run(recorder.pages(pack, 1))
    assert len(loader.opened) == 1
    assert (tmp_path / BLOCK_FILE).exists()
