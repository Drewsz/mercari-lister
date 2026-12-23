"""Records real listings as fixtures into data/recording/ (gitignored). Reaches Mercari.

    python -m dealfinder.source_mercari.record pages gba-sp --pages 3     search and sold pages
    python -m dealfinder.source_mercari.record titles gba-sp              offline: ids and titles
    python -m dealfinder.source_mercari.record general gba-sp --count 25  the first ones, unguided
    python -m dealfinder.source_mercari.record top-up gba-sp --ids FILE   chosen by title

It can be stopped and started again: whatever is saved is not fetched again. A block leaves the file
BLOCKED, and nothing runs until the owner deletes it. A page that cannot be read is kept under
unreadable/ so that the parser can be fixed without opening it again. Next step: review.py.
"""

import argparse
import asyncio
import json
import logging
import re
import secrets
import sys
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path

from pydantic import SecretBytes

from contracts.clock import SystemClock
from contracts.config import load_config
from contracts.errors import (
    RequestBudgetExhausted,
    SourceBlocked,
    SourceChanged,
    SourceUnavailable,
)
from contracts.fixtures import (
    FixtureOrigin,
    FixturePhoto,
    ListingFixture,
)
from contracts.interfaces import Clock, ListingSource
from contracts.matching import reference_result
from contracts.models import ListingDetail, ListingStatus, SearchPage, SearchQuery
from contracts.packs import Pack, load_packs
from contracts.ratelimit import MercariRateLimiter
from dealfinder.source_mercari.browser import Browser, LoadedPage, LoadedPhoto
from dealfinder.source_mercari.source import MercariSource

log = logging.getLogger(__name__)

MAX_PHOTOS = 10  # as many as the judge ever reads
MAX_FAILURES = 3  # in a row, then stop and let a person look
BLOCK_FILE = "BLOCKED"
_SUFFIX = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
_PERSONAL_TEXT = re.compile(
    r"[\w.+-]+@[\w-]+\.[\w.-]+"  # e-mail
    r"|〒?\s?(?<!\d)\d{3}[-ー－]\d{4}(?!\d)"  # postcode
    r"|(?<!\d)0\d{1,4}[-ー－]?\d{1,4}[-ー－]?\d{3,4}(?!\d)"  # phone
)


class Recorder:
    def __init__(
        self,
        source: ListingSource,
        root: Path,
        photos: int = MAX_PHOTOS,
        unread_html: Callable[[], str] = str,
    ) -> None:
        self._source = source
        self._root = root
        self._photos = photos
        self._unread_html = unread_html
        self._failures = 0

    async def run(self, work: Coroutine[None, None, None]) -> None:
        """Raises what stopped it: SourceBlocked, RequestBudgetExhausted, or a repeated failure."""
        block_file = self._root / BLOCK_FILE
        if block_file.exists():
            work.close()
            raise SourceBlocked(f"blocked earlier; only the owner may delete {block_file}")
        try:
            await work
        except SourceBlocked as e:
            write(block_file, f"{e}\n".encode())
            raise

    async def pages(self, pack: Pack, count: int) -> None:
        """The first search pages, and one sold page per base model for the usual prices."""
        for model in pack.models:
            if model.sold_keywords:
                query = SearchQuery(keywords=model.sold_keywords, status=ListingStatus.SOLD)
                await self._page(pack, f"sold-{model.id}", query)
        for number in range(1, count + 1):
            for index, search in enumerate(pack.searches, 1):
                query = SearchQuery(**search.model_dump(), page=number)
                await self._page(pack, f"search-{index}-p{number}", query)

    async def listings(self, pack: Pack, ids: Sequence[str], kind: str) -> None:
        for listing_id in ids:
            if not self._known(listing_id):
                await self._attempt(pack, listing_id, kind)

    async def _page(self, pack: Pack, name: str, query: SearchQuery) -> SearchPage | None:
        path = self._root / pack.id / f"{name}.page.json"
        if path.exists():
            return SearchPage.model_validate_json(path.read_bytes())
        try:
            page = await self._source.search(query)
        except (SourceUnavailable, SourceChanged) as e:
            self._keep_unreadable(f"{pack.id}-{name}")
            self._failed(e)
            return None
        self._failures = 0
        write(path, page.model_dump_json(indent=1).encode())
        return page

    async def _attempt(self, pack: Pack, listing_id: str, kind: str) -> None:
        try:
            await self._listing(pack, listing_id, kind)
            self._failures = 0
        except SourceChanged as e:
            self._keep_unreadable(listing_id)
            write(self._root / pack.id / f"{listing_id}.unreadable", str(e).encode())
            self._failed(e)
        except SourceUnavailable as e:
            self._failed(e)

    def _keep_unreadable(self, name: str) -> None:
        if html := self._unread_html():
            write(self._root / "unreadable" / f"{name}.html", html.encode())

    def _failed(self, error: SourceUnavailable | SourceChanged) -> None:
        self._failures += 1
        log.warning("skipped: %s", error)
        if self._failures >= MAX_FAILURES:
            raise error

    async def _listing(self, pack: Pack, listing_id: str, kind: str) -> None:
        folder = self._root / pack.id
        detail = await self._source.fetch_detail(listing_id)
        if detail is None:
            write(folder / f"{listing_id}.gone", b"")
            return
        dropped = reference_result(
            pack, detail.title, detail.description, detail.price_jpy, detail.status
        ).drop_reason
        photos: list[FixturePhoto] = []
        # Only listings that pass the filters get their photos fetched, as in the app.
        for number, url in enumerate(() if dropped else detail.photo_urls[: self._photos], 1):
            name = await self._photo(folder, f"{listing_id}-{number}", url)
            if name:
                photos.append(FixturePhoto(url=url, file=name))
        fixture = ListingFixture(
            format=1,
            fixture_id=listing_id,
            origin=FixtureOrigin.RECORDED,
            pack_id=pack.id,
            note=f"{kind}; {len(detail.photo_urls)} photos on the page"
            + (f"; none fetched, the filter drops it: {dropped}" if dropped else ""),
            listing=_clean(detail, tuple(p.url for p in photos)),
            photos=tuple(photos),
        )
        write(folder / f"{listing_id}.json", fixture.model_dump_json(indent=1).encode())
        log.info("%s: %d listings", pack.id, len(listing_files(folder)))

    async def _photo(self, folder: Path, stem: str, url: str) -> str | None:
        if saved := _saved_photo(folder, stem):
            return saved
        photo = await self._source.fetch_photo(url)
        if photo is None:
            return None
        name = f"{stem}.{_SUFFIX[photo.media_type]}"
        write(folder / name, photo.content)
        return name

    def _known(self, listing_id: str) -> bool:
        """In any pack: a listing may be a fixture only once."""
        endings = ("json", "gone", "unreadable")
        return any(any(self._root.glob(f"*/{listing_id}.{x}")) for x in endings)


def _clean(detail: ListingDetail, photo_urls: tuple[str, ...]) -> ListingDetail:
    """Hides e-mail addresses, postcodes and phone numbers. Names in text are not detected."""
    return detail.model_copy(
        update={
            "title": _PERSONAL_TEXT.sub("[hidden]", detail.title),
            "description": _PERSONAL_TEXT.sub("[hidden]", detail.description),
            "photo_urls": photo_urls,
        }
    )


def _saved_photo(folder: Path, stem: str) -> str | None:
    return next((p.name for p in folder.glob(f"{stem}.*") if p.suffix != ".tmp"), None)


def listing_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("m*.json"))


def write(path: Path, content: bytes) -> None:
    """All or nothing, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.touch(mode=0o600)
    temporary.write_bytes(content)
    temporary.replace(path)


def _salt(path: Path) -> SecretBytes:
    """Its own salt, so that fixtures cannot be linked to the app's database."""
    if not path.exists():
        write(path, secrets.token_bytes(32))
    return SecretBytes(path.read_bytes())


def candidates(root: Path, pack: Pack) -> dict[str, str]:
    """Listing id to title, from the saved search pages, best first page first."""
    found: dict[str, str] = {}
    for path in sorted((root / pack.id).glob("search-*.page.json")):
        for listing in SearchPage.model_validate_json(path.read_bytes()).listings:
            found.setdefault(listing.listing_id, listing.title)
    return found


class _MeasuredBrowser(Browser):
    """Writes down what each page or photo cost."""

    def __init__(self, clock: Clock, log_path: Path) -> None:
        super().__init__()
        self._clock = clock
        self._log_path = log_path

    async def open_page(
        self, url: str, ready: str, needs_scroll: Callable[[str], bool]
    ) -> LoadedPage:
        start = self._clock.monotonic()
        try:
            return await super().open_page(url, ready, needs_scroll)
        finally:
            self._note("search" if "/search" in url else "item", start, self.answers)

    async def open_photo(self, url: str) -> LoadedPhoto:
        start = self._clock.monotonic()
        try:
            return await super().open_photo(url)
        finally:
            self._note("photo", start, 1)

    def _note(self, kind: str, start: float, answers: int) -> None:
        seconds = round(self._clock.monotonic() - start, 1)
        entry = {"at": self._clock.now().isoformat(), "kind": kind, "seconds": seconds}
        with self._log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({**entry, "mercari_answers": answers}) + "\n")


async def _record(args: argparse.Namespace, pack: Pack) -> int:
    root: Path = args.out
    config = load_config(args.config, allow_placeholders=True)
    clock = SystemClock()
    limiter = MercariRateLimiter(
        config.storage.limiter_state_path,
        clock,
        seconds_per_request=config.pace.seconds_per_request,
        max_per_day=config.pace.max_requests_per_day,
    )
    salt = _salt(root / "salt")  # one for all packs
    browser = _MeasuredBrowser(clock, root / "requests.jsonl")
    source = MercariSource(browser, limiter, clock, salt)
    recorder = Recorder(source, root, args.photos, lambda: browser.last_html)
    if args.step == "pages":
        work = recorder.pages(pack, args.pages)
    else:
        known = list(candidates(root, pack))
        ids = known[: args.count] if args.step == "general" else args.ids.read_text().split()
        if unknown := set(ids) - set(known):
            raise ValueError(f"not on a saved search page: {sorted(unknown)}")
        work = recorder.listings(pack, ids, args.step)
    try:
        await recorder.run(work)
    except SourceBlocked as e:
        log.error("STOPPED, Mercari refused: %s. Do not run again; tell the owner.", e)
        return 2
    except RequestBudgetExhausted as e:
        log.warning("%s. Run again tomorrow.", e)
        return 1
    except (SourceUnavailable, SourceChanged) as e:
        log.error("stopped after %d failures in a row: %s", MAX_FAILURES, e)
        return 1
    finally:
        await source.close()
    log.info("done; %s", limiter.requests_today())
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    parser = argparse.ArgumentParser(description="Record real listings as fixtures")
    parser.add_argument("step", choices=("pages", "titles", "general", "top-up"))
    parser.add_argument("pack")
    parser.add_argument("--pages", type=int, default=3)
    parser.add_argument("--count", type=int, default=25)
    parser.add_argument("--ids", type=Path, help="top-up: a file with listing ids")
    parser.add_argument("--photos", type=int, default=MAX_PHOTOS, help="at most, per listing")
    parser.add_argument("--config", type=Path, default=Path("contracts/config.example.toml"))
    parser.add_argument("--packs", type=Path, default=Path("packs"))
    parser.add_argument("--out", type=Path, default=Path("data/recording"))
    args = parser.parse_args()
    pack = load_packs(args.packs)[args.pack]
    if args.step == "titles":
        for listing_id, title in candidates(args.out, pack).items():
            sys.stdout.write(f"{listing_id}\t{title}\n")
        return 0
    return asyncio.run(_record(args, pack))


if __name__ == "__main__":
    raise SystemExit(main())
