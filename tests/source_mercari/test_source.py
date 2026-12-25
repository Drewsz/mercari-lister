"""Short tests for what could get the owner blocked or leak personal data."""

import asyncio
import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PIL import Image
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from pydantic import SecretBytes

from contracts.errors import (
    ListingRefused,
    RequestBudgetExhausted,
    SourceBlocked,
    SourceChanged,
    SourceUnreadable,
)
from contracts.fixtures import load_fixtures
from contracts.matching import match_text, plain_target
from contracts.models import ItemCondition, SearchQuery, SellerRating, Shipping
from contracts.packs import load_cases, load_pack
from contracts.ratelimit import MercariRateLimiter
from contracts.retention import delete_all, expire
from dealfinder.ops.files import single_instance
from dealfinder.source_mercari.browser import (
    BLOCKED_URLS,
    Browser,
    LoadedPage,
    LoadedPhoto,
    is_refusal,
    looks_refused,
    may_be_deleted,
    says_deleted,
)
from dealfinder.source_mercari.mask import hide_text
from dealfinder.source_mercari.parse import parse_item
from dealfinder.source_mercari.record import (
    AppIsLive,
    OutOfTime,
    Recorder,
    TooManyUnreadable,
    _clear_block,
    _refuse_while_app_runs,
)
from dealfinder.source_mercari.review import Review, mark, pending, release
from dealfinder.source_mercari.source import MercariSource
from dealfinder.source_mercari.unread import Unread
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
        self.on_block: Callable[[str], None] = lambda _: None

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
    source.clear_block()  # the owner said so
    loader.html = pages.search(pages.tile("m1"))
    assert len((await source.search(QUERY)).listings) == 1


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
    assert detail.seller_rating == SellerRating(stars=4.5, reviews=1234)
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


def _names(folder: Path) -> set[str]:
    return {p.name for p in folder.rglob("*") if p.is_file()}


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
                return LoadedPage(
                    200, pages.item("GBA SP 本体 たろう様専用 〒123-4567 090-1234-5678")
                )
            sold = "sold_out" in url
            status = "sold_out|trading" if sold else "on_sale"
            return LoadedPage(200, pages.search(pages.tile("m900"), status=status))

    source, _ = make(Pages())
    requests = []
    for _ in range(2):
        recorder = Recorder(source, tmp_path / "data/recording")
        await recorder.pages(pack, 1)
        await recorder.listings(pack, ["m900"], "general")
        requests.append(len(loader.opened))
    assert requests[0] == requests[1]

    raw, out = tmp_path / "data/recording" / pack.id, tmp_path / "fixtures/real" / pack.id
    saved = (raw / "m900.json").read_text()
    assert "123-4567" not in saved
    assert "090-1234" not in saved
    assert "たろう" not in saved
    mark(raw, "m900", "a", Review(hide={"m900-1.png": ((0, 0, 20, 20),)}))
    assert (pending(raw, "a"), len(pending(raw, "b"))) == ([], 1)
    assert release(raw, out) == (0, 1)
    assert load_fixtures(tmp_path / "fixtures/real") == []
    mark(raw, "m900", "b", Review(drop=("m900-2.png",)))
    assert release(raw, out) == (1, 0)
    (fixture,) = load_fixtures(tmp_path / "fixtures/real")
    assert [p.file for p in fixture.photos] == ["m900-1.jpg"]
    with Image.open(io.BytesIO((out / "m900-1.jpg").read_bytes())) as image:
        covered = image.convert("L").crop((0, 0, 50, 50)).tobytes()
    assert max(covered) < 10
    assert not list(raw.glob("m900-*"))

    broken = raw / "m1.json"
    broken.write_text("{")
    read_at = fixture.listing.observed_at
    assert expire(tmp_path, read_at + timedelta(days=30)).emptied == 0
    done = expire(tmp_path, read_at + timedelta(days=31))
    assert (done.emptied, len(done.problems)) == (1, 1)
    (old,) = load_fixtures(tmp_path / "fixtures/real")
    assert (old.photos, old.listing.description) == ((), "")
    assert "GBA SP" not in (raw / "m900.json").read_text()
    assert _names(tmp_path) == {"m900.json", "m1.json", "m900.a.json", "m900.b.json"}
    delete_all(tmp_path)
    assert _names(tmp_path) == set()


def test_mask_hides_people_and_leaves_products_alone() -> None:
    for path in sorted((ROOT / "packs").glob("*.yaml")):
        pack = load_pack(path)
        target = plain_target(pack)
        for case in load_cases(path.with_suffix(".cases.jsonl"), pack):
            masked = hide_text(case.title), hide_text(case.description)
            assert match_text(target, *masked) == match_text(target, case.title, case.description)
            if "様専用" not in case.title:  # an invented buyer
                assert masked == (case.title, case.description)
        for model in pack.models:
            for text in (model.model_number, model.name, *model.aliases):
                assert hide_text(text) == text
    for text in ("本体仕様 です", "お客様 へ", "JAN 4902370505566", "製造番号 XJF10123456"):
        assert hide_text(text) == text
    for secret in (
        "たろう様専用", "たろうさん専用", "たろうちゃん専用", "090−1234−5678", "03(1234)5678",
        "+81 90 1234 5678", "０９０ー１２３４ー５６７８", "LINE ID: taro_123", "a@example.com",
        "〒123-4567", "東京都見本区例町1-2-3", "見本市例町1丁目2-3",
    ):  # fmt: skip
        hidden = hide_text(f"本体 {secret} です")
        assert hidden.startswith("本体 [hidden]"), secret
        assert not set("1234１２３４た") & set(hidden), secret


async def test_recorder_opens_nothing_when_out_of_time(tmp_path: Path) -> None:
    loader = FakeLoader(pages.item())
    source, _ = make(loader)

    def no_more() -> None:
        raise OutOfTime

    recorder = Recorder(source, tmp_path, may_go_on=no_more)
    with pytest.raises(OutOfTime):
        await recorder.listings(load_pack(ROOT / "packs" / "gba-sp.yaml"), ["m900"], "general")
    assert loader.opened == []


async def test_a_block_stops_every_process_until_the_owner_clears_it(tmp_path: Path) -> None:
    pack = load_pack(ROOT / "packs" / "gba-sp.yaml")
    clock = FakeClock()
    loader = FakeLoader(status=429)
    sources = []
    for _ in range(2):  # the recorder and the app, or one of them after a restart
        limiter = MercariRateLimiter(tmp_path / "s", clock, seconds_per_request=5, max_per_day=99)
        sources.append(MercariSource(loader, limiter, clock, SecretBytes(b"s" * 32)))
    with pytest.raises(SourceBlocked):
        await sources[0].search(QUERY)
    loader.status = 200
    with pytest.raises(SourceBlocked):
        await Recorder(sources[1], tmp_path).pages(pack, 1)
    assert len(loader.opened) == 1
    assert _clear_block(limiter) == 2  # a test, like a script, is nobody at a terminal
    assert limiter.blocked_reason() == "HTTP 429"
    sources[0].clear_block()
    loader.html = pages.item()
    assert await sources[1].fetch_detail("m900")


async def test_a_web_page_for_a_photo_is_a_block() -> None:
    class HtmlPhoto(FakeLoader):
        async def open_photo(self, url: str) -> LoadedPhoto:
            return LoadedPhoto(200, "text/html", b"<html>")

    source, limiter = make(HtmlPhoto())
    with pytest.raises(SourceBlocked):
        await source.fetch_photo(pages.PHOTOS[0])
    assert limiter.blocked_reason()


class FakeTab:
    """A Playwright page that loads with status 200 but without the expected layout."""

    def __init__(self, *, frame: str = "", url: str = "", text: str = "", refuse: int = 0) -> None:
        self.frame, self.moved_to, self.text, self.refuse = frame, url, text, refuse
        self.url = ""
        self.context = self
        self.close_with: Exception | None = None
        self.close_hangs = False
        self.handler: Callable[[Any], None] = lambda _: None

    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        if event == "response":
            self.handler = handler

    async def new_page(self) -> "FakeTab":
        return self

    async def new_cdp_session(self, page: object) -> "FakeTab":
        return self

    async def send(self, *args: object) -> None: ...

    async def goto(self, url: str, **_: object) -> SimpleNamespace:
        self.url = url
        if self.refuse:
            self.handler(SimpleNamespace(status=self.refuse, url="https://api.mercari.jp/v2/x"))
        return SimpleNamespace(status=200)

    async def wait_for_selector(self, *_: object, **__: object) -> None:
        self.url = self.moved_to or self.url
        raise PlaywrightTimeout("nothing")

    async def content(self) -> str:
        return ""

    async def title(self) -> str:
        return ""

    async def inner_text(self, _: str) -> str:
        return self.text

    async def query_selector_all(self, selector: str) -> list["FakeTab"]:
        return [self] if self.frame and selector.startswith("iframe") else []

    async def get_attribute(self, _: str) -> str:
        return self.frame

    async def close(self) -> None:
        if self.close_with:
            raise self.close_with
        if self.close_hangs:
            await asyncio.Event().wait()


def browser_with(tab: FakeTab) -> tuple[MercariSource, FakeRateLimiter]:
    browser = Browser()
    browser._context = cast(Any, tab)
    clock = FakeClock()
    limiter = FakeRateLimiter(clock)
    return MercariSource(browser, limiter, clock, SecretBytes(b"s" * 32)), limiter


@pytest.mark.parametrize(
    "tab",
    [
        FakeTab(frame="https://example.com/turnstile/x"),
        FakeTab(url="https://login.jp.mercari.com/signin"),
        FakeTab(text="Verify you are human"),
        FakeTab(text="アクセスが一時的に制限されています"),
    ],
)
async def test_block_pages_with_status_200_stop_everything(tab: FakeTab) -> None:
    source, limiter = browser_with(tab)
    with pytest.raises(SourceBlocked):
        await source.search(QUERY)
    assert limiter.blocked_reason()


class RefusedTab(FakeTab):
    """An item page that opens as expected while its data is refused."""

    html, status, address = "", 403, "https://api.mercari.jp/items/get?id=m900"

    async def goto(self, url: str, **_: object) -> SimpleNamespace:
        self.url = url
        self.handler(SimpleNamespace(status=self.status, url=self.address))
        return SimpleNamespace(status=200)

    async def wait_for_selector(self, *_: object, **__: object) -> None: ...

    async def wait_for_timeout(self, _: float) -> None: ...

    async def content(self) -> str:
        return self.html

    async def is_visible(self) -> bool:
        return False


async def test_a_refused_listing_is_a_block_only_with_a_sign_of_one() -> None:
    tab = RefusedTab()
    source, limiter = browser_with(tab)
    with pytest.raises(ListingRefused, match="does not say"):
        await source.fetch_detail("m900")
    tab.html = "<p>該当する商品は削除されています。</p>"
    with pytest.raises(ListingRefused, match="in a row"):
        await source.fetch_detail("m900")
    assert limiter.blocked_reason() is None

    for sign in (
        {"text": "Verify you are human"},
        {"frame": "https://example.com/captcha"},
        {"status": 429},
        {"address": "https://api.mercari.jp/v2/x"},
    ):
        tab = RefusedTab()
        for name, value in sign.items():
            setattr(tab, name, value)
        source, limiter = browser_with(tab)
        with pytest.raises(SourceBlocked):
            await source.fetch_detail("m900")
        assert limiter.blocked_reason()


@pytest.mark.parametrize("closing", ["fails", "hangs"])
async def test_a_block_survives_a_tab_that_does_not_close(
    closing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dealfinder.source_mercari.browser.CLOSE_TIMEOUT_S", 0.01)
    tab = FakeTab(refuse=429)
    tab.close_with = PlaywrightError("crashed") if closing == "fails" else None
    tab.close_hangs = closing == "hangs"
    source, limiter = browser_with(tab)
    with pytest.raises(SourceBlocked):
        await source.search(QUERY)
    assert "429" in str(limiter.blocked_reason())


async def test_comments_say_who_answers_and_name_nobody() -> None:
    said = pages.comments(
        (pages.SELLER_ID, pages.SELLER_NAME, "太郎丸様 バッテリーがなく動作未確認です"),
        ("5", "太郎丸", f"{pages.SELLER_NAME}様 電源は入りますか"),
        count=4,
    )
    source, _ = make(FakeLoader(pages.item() + said))
    detail = await source.fetch_detail("m900")
    assert detail is not None
    assert [(c.by_seller, c.text) for c in detail.comments] == [
        (False, "[name]様 電源は入りますか"),
        (True, "[name]様 バッテリーがなく動作未確認です"),
    ]
    assert detail.comments_unread == 2
    source, _ = make(FakeLoader(pages.item()))
    plain = await source.fetch_detail("m900")
    assert plain is not None
    assert plain.comments == ()


def test_an_auction_without_any_button_is_still_an_auction() -> None:
    page = pages.item().replace("checkout-button-container", "bid-history-button")
    item = parse_item(page, "m900", str)
    assert item is not None
    assert item.auction


def test_an_open_auction_has_a_bid_button_instead_of_a_checkout_button() -> None:
    page = pages.item().replace("checkout-button-container", "bid-button-container")
    page = page.replace("購入手続きへ", "入札する").replace(">¥1,200<", ">現在 ¥1,200<")
    item = parse_item(page, "m900", lambda _: "hash")
    assert item is not None
    assert item.auction
    assert not item.sold


async def test_recorder_skips_only_clearly_ordinary_pages_and_not_many(tmp_path: Path) -> None:
    pack = load_pack(ROOT / "packs" / "gba-sp.yaml")
    loader = FakeLoader()
    refused: list[str] = []

    async def record(listing_id: str, html: str, night: str = "1") -> None:
        loader.html = html.replace("m900", listing_id)
        source, _ = make(loader)
        recorder = Recorder(
            source, tmp_path, 0, lambda: loader.html, refuse=refused.append, night=night
        )
        await recorder.listings(pack, [listing_id], "general")

    odd = pages.item().replace("購入手続きへ", "new words")
    await record("m1", odd)
    await record("m2", pages.item())
    await record("m3", odd)
    assert (tmp_path / "unreadable" / "m1.txt").exists()
    with pytest.raises(TooManyUnreadable):
        await record("m4", odd)  # the third, over several runs
    opened = len(loader.opened)
    with pytest.raises(TooManyUnreadable):
        await record("m5", pages.item())
    assert len(loader.opened) == opened

    await record("m6", odd, night="2")
    with pytest.raises(TooManyUnreadable):
        await record("m7", odd, night="2")  # two in a row
    assert not refused
    with pytest.raises(SourceChanged):
        await record("m8", "<main>new</main>", night="3")
    assert not refused  # only doubtful: the night ends, the live app goes on
    with pytest.raises(SourceBlocked):
        await record("m9", odd.replace("works", "Access denied"), night="3")
    assert len(refused) == 1


async def test_a_photo_is_judged_by_its_content_not_by_the_stated_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = FakeLoader()
    source, _ = make(loader)
    answers = [LoadedPhoto(200, "image/jpg", b"\xff\xd8\xff\xe0"), LoadedPhoto(200, "x", b"")]

    async def open_photo(url: str) -> LoadedPhoto:
        return answers.pop(0)

    monkeypatch.setattr(loader, "open_photo", open_photo)
    photo = await source.fetch_photo(pages.PHOTOS[0])
    assert photo is not None
    assert photo.media_type == "image/jpeg"
    with pytest.raises(SourceChanged, match="x, 0 bytes"):
        await source.fetch_photo(pages.PHOTOS[0])


async def test_recorder_skips_a_listing_with_an_unusable_photo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack = load_pack(ROOT / "packs" / "gba-sp.yaml")
    page = (
        pages.item()
        .replace("console", "ゲームボーイアドバンスSP 本体")
        .replace("着払い", "送料込み")
    )
    loader = FakeLoader(page)
    source, limiter = make(loader)
    good = LoadedPhoto(200, "image/png", draw("x"))
    bad = LoadedPhoto(200, "image/avif", b"avif")
    answers = [good, bad, good, good, good, bad, bad]

    async def open_page(url: str, *_: object) -> LoadedPage:
        return LoadedPage(200, page.replace("m900", url.rsplit("/", 1)[1]))

    async def open_photo(url: str) -> LoadedPhoto:
        return answers.pop(0)

    monkeypatch.setattr(loader, "open_page", open_page)
    monkeypatch.setattr(loader, "open_photo", open_photo)
    recorder = Recorder(source, tmp_path, unread_html=lambda: page, night="1")
    with pytest.raises(TooManyUnreadable):  # m1 skipped, m2 read, m3 and m4 skipped
        await recorder.listings(pack, ["m1", "m2", "m3", "m4", "m5"], "general")
    saved = {p.stem for p in (tmp_path / pack.id).iterdir()}
    assert saved == {"m2", "m2-1", "m2-2"}
    assert (tmp_path / "unreadable" / "m1.txt").exists()
    assert answers == []
    assert limiter.blocked_reason() is None


def test_only_a_page_that_says_deleted_explains_a_refusal_of_item_data() -> None:
    data = "https://api.mercari.jp/items/get"
    assert is_refusal(403, data)
    assert may_be_deleted(403, data + "?id=m1")
    assert not may_be_deleted(429, data)
    assert not may_be_deleted(403, data + "/x")
    assert says_deleted("<p>該当する商品は削除されています。</p>")
    assert not says_deleted("<p>Access denied</p>")
    assert not says_deleted(pages.item("該当する商品は削除されています"))


async def test_unusable_photos_neither_count_nor_reset_and_unread_answers_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loader = FakeLoader("<main>new</main>")
    clock = FakeClock()
    limiter = FakeRateLimiter(clock)
    unread = Unread(tmp_path / "unread", clock)
    source = MercariSource(loader, limiter, clock, SecretBytes(b"s" * 32), unread)
    avif = b"\0\0\0\x20ftypavif" + b"x" * 100_000

    async def open_photo(url: str) -> LoadedPhoto:
        return LoadedPhoto(200, "image/avif", avif)

    monkeypatch.setattr(loader, "open_photo", open_photo)
    for _ in range(2):
        with pytest.raises(SourceChanged):
            await source.search(QUERY)
    for _ in range(12):
        with pytest.raises(SourceChanged, match="AVIF, image/avif, 100012 bytes"):
            await source.fetch_photo(pages.PHOTOS[0])
        await clock.sleep(1)
    kept = list((tmp_path / "unread").iterdir())
    assert len(kept) == 10
    assert all(avif[:64].hex(" ") in p.read_text() for p in kept)
    assert all(p.stat().st_size < 300 for p in kept)
    assert limiter.blocked_reason() is None
    with pytest.raises(SourceUnreadable):  # the third unknown page, whatever photos came between
        await source.search(QUERY)
    assert any("\n  main\n" in p.read_text() for p in (tmp_path / "unread").iterdir())

    await clock.sleep(3 * 86400 + 1)
    unread.expire()
    assert not list((tmp_path / "unread").iterdir())


async def test_unreadable_pages_leave_one_test_search_at_a_time_then_block() -> None:
    clock, ordinary = FakeClock(), pages.item()
    loader = FakeLoader("<main>new</main>")
    limiter = FakeRateLimiter(clock)
    source = MercariSource(loader, limiter, clock, SecretBytes(b"s" * 32))

    async def three_unreadable() -> None:
        for _ in range(2):
            with pytest.raises(SourceChanged):
                await source.fetch_detail("m900")
        with pytest.raises(SourceUnreadable):
            await source.fetch_detail("m900")

    async def wait_and_test() -> None:
        opened = len(loader.opened)
        await clock.sleep(14 * 60)
        for ask in (source.search(QUERY), source.fetch_detail("m900")):
            with pytest.raises(SourceUnreadable):
                await ask
        await clock.sleep(2 * 60)
        with pytest.raises(SourceUnreadable):
            await source.fetch_detail("m900")
        with pytest.raises(SourceUnreadable):
            await source.fetch_photo(pages.PHOTOS[0])
        assert len(loader.opened) == opened, "nothing was asked meanwhile"

    await three_unreadable()
    for _ in range(3):
        await wait_and_test()
        with pytest.raises(SourceUnreadable):
            await source.search(QUERY)
    await wait_and_test()
    assert limiter.blocked_reason() is None
    with pytest.raises(SourceBlocked):
        await source.search(QUERY)
    assert limiter.blocked_reason()

    # Once a test search can be read, all goes on. A refusal stops everything at once, as ever.
    source.clear_block()
    await three_unreadable()
    await wait_and_test()
    loader.html = pages.search(pages.tile("m900"))
    await source.search(QUERY)
    loader.html = ordinary
    assert await source.fetch_detail("m900")
    loader.html = "<main>new</main>"
    await three_unreadable()
    await wait_and_test()
    loader.status = 403
    with pytest.raises(SourceBlocked):
        await source.search(QUERY)


def test_recorder_does_not_run_beside_the_app(tmp_path: Path) -> None:
    lock = tmp_path / "dealfinder.lock"
    _refuse_while_app_runs(lock)
    with single_instance(lock), pytest.raises(AppIsLive):
        _refuse_while_app_runs(lock)
    _refuse_while_app_runs(lock)
    with single_instance(lock):  # looking does not keep the app from starting
        pass


def _texts(folder: Path) -> list[str]:
    return [p.read_text() for p in folder.iterdir()]


async def test_a_kept_page_holds_structure_and_no_listing_text(tmp_path: Path) -> None:
    html = pages.item("secret description").replace("購入手続きへ", "Access denied")
    clock = FakeClock()
    unread = Unread(tmp_path, clock)
    source = MercariSource(
        FakeLoader(html), FakeRateLimiter(clock), clock, SecretBytes(b"s" * 32), unread
    )
    with pytest.raises(SourceChanged):
        await source.fetch_detail("m900")
    (text,) = _texts(tmp_path)
    for said in ("path: /item/m900\n", "status: 200\n", "whether it is sold", "[seller-link]"):
        assert said in text
    assert "refusal access denied: yes" in text
    assert "refusal captcha: no" in text
    for secret in (pages.SELLER_NAME, pages.SELLER_ID, "secret", "console", "http", "1,200"):
        assert secret not in text
