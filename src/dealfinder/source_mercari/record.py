"""Records real listings as fixtures into data/recording/ (gitignored). Reaches Mercari.

    python -m dealfinder.source_mercari.record pages PACK --pages 3     search and sold pages
    python -m dealfinder.source_mercari.record titles PACK              offline: ids and titles
    python -m dealfinder.source_mercari.record general PACK --count 25  the first ones, unguided
    python -m dealfinder.source_mercari.record top-up PACK --ids FILE   chosen by title

Exit code: 0 done; 3 stopped by --until or the daily cap, go on later; 5 stopped by pages that only
our parser cannot read, fix it and go on the next night; 1 (5xx, timeout, a page that is not
clearly ordinary) or 2 (refusal), do not go on without a person. 6: the app is running (it is
checked before every listing), stop it first.

It can be stopped and started again: whatever is saved is not fetched again. An item page that is
clearly an ordinary one but cannot be read is skipped (its outline goes to unreadable/), until 3 in
one night or 2 in a row. So is a listing with a photo we cannot use. One that is not clearly
ordinary ends the night at once; one with refusal wording is also a block. To open a skipped
listing again after a parser fix, move its outline to unreadable/fixed/. A block is shared through
the limiter: nothing that uses the same limiter reaches Mercari until a PERSON, having read why,
runs

    python -m dealfinder.source_mercari.record clear-block

at a terminal and confirms. Agents and scripts must not. Next step after recording: review.py.
"""

import argparse
import asyncio
import fcntl
import json
import logging
import secrets
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from itertools import chain, zip_longest
from pathlib import Path

from pydantic import SecretBytes
from selectolax.lexbor import LexborHTMLParser

from contracts.clock import SystemClock
from contracts.config import Config, load_config
from contracts.errors import (
    ListingRefused,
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
from contracts.matching import filter_listing, plain_target
from contracts.models import ListingDetail, ListingStatus, ListingSummary, SearchPage, SearchQuery
from contracts.packs import Pack, load_packs
from contracts.ratelimit import MercariRateLimiter
from contracts.retention import expire, write
from contracts.rules import JST
from dealfinder.source_mercari import parse
from dealfinder.source_mercari.browser import Browser, LoadedPage, LoadedPhoto, looks_refused
from dealfinder.source_mercari.mask import hide_text
from dealfinder.source_mercari.source import MercariSource
from dealfinder.source_mercari.unread import Unread, outline

log = logging.getLogger(__name__)

MAX_PHOTOS = 10  # as many as the judge ever reads
_SUFFIX = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


MAX_SKIPPED_PER_NIGHT = 3
MAX_SKIPPED_IN_A_ROW = 2


class TooManyUnreadable(Exception):
    """The parser needs a fix before more listings are opened."""


class OutOfTime(Exception):
    """--until has passed. The listing at hand was finished; no new one was opened."""


class AppIsLive(Exception):
    """The app's searches come first: the recorder would take half of its slots."""


class Recorder:
    def __init__(
        self,
        source: ListingSource,
        root: Path,
        photos: int = MAX_PHOTOS,
        unread_html: Callable[[], str] = str,
        may_go_on: Callable[[], None] = lambda: None,
        refuse: Callable[[str], None] = lambda _: None,
        night: str = "",
    ) -> None:
        self._source = source
        self._root = root
        self._photos = photos
        self._unread_html = unread_html
        self._may_go_on = may_go_on  # raises OutOfTime or AppIsLive
        self._refuse = refuse  # shares a block with every process
        self._night = night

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
                self._may_go_on()
                self._check_skipped()  # also when an earlier run of this night reached the limit
                with self._keep_unreadable(listing_id):
                    await self._listing(pack, listing_id, kind)
                self._check_skipped()

    async def _page(self, pack: Pack, name: str, query: SearchQuery) -> SearchPage:
        path = self._root / pack.id / f"{name}.page.json"
        if path.exists():
            return SearchPage.model_validate_json(path.read_bytes())
        self._may_go_on()
        with self._keep_unreadable(f"{pack.id}-{name}"):
            page = await self._source.search(query)
        listings = [x.model_copy(update={"title": hide_text(x.title)}) for x in page.listings]
        page = page.model_copy(update={"listings": tuple(listings)})
        write(path, page.model_dump_json(indent=1).encode())
        return page

    @contextmanager
    def _keep_unreadable(self, name: str) -> Iterator[None]:
        """Any unexpected page ends the run, so that a person looks at it first."""
        try:
            yield
        except (SourceBlocked, SourceChanged, SourceUnavailable) as e:
            if self._unread_html():
                self._write_outline(name, str(e))
            raise

    def _write_outline(self, name: str, reason: str) -> None:
        text = outline(self._unread_html(), path=name, status=None, reason=reason)
        write(self._root / "unreadable" / f"{name}.txt", text.encode())

    async def _listing(self, pack: Pack, listing_id: str, kind: str) -> None:
        folder = self._root / pack.id
        try:
            detail = await self._source.fetch_detail(listing_id)
        except ListingRefused as e:  # to go on after one is allowed to the app alone
            self._refuse(str(e))
            raise SourceBlocked(str(e)) from e
        except SourceChanged as e:
            self._skip(listing_id, str(e))
            return
        if detail is None:
            write(folder / f"{listing_id}.gone", b"")
            self._count_skipped(None)
            return
        dropped = filter_listing(plain_target(pack), detail).drop_reason
        photos: list[FixturePhoto] = []
        # Only listings that pass the filters get their photos fetched, as in the app.
        for number, url in enumerate(() if dropped else detail.photo_urls[: self._photos], 1):
            try:
                name = await self._photo(folder, f"{listing_id}-{number}", url)
            except SourceChanged as e:  # a web page instead of a photo is a SourceBlocked
                for saved in folder.glob(f"{listing_id}-*"):
                    saved.unlink()
                self._leave_out(listing_id, str(e))
                return
            if name:
                photos.append(FixturePhoto(url=url, file=name))
        fixture = ListingFixture(
            format=2,
            fixture_id=listing_id,
            origin=FixtureOrigin.RECORDED,
            group=pack.id,
            note=f"{kind}; {len(detail.photo_urls)} photos on the page"
            + (f"; none fetched, the filter drops it: {dropped}" if dropped else ""),
            listing=_clean(detail, tuple(p.url for p in photos)),
            photos=tuple(photos),
        )
        write(folder / f"{listing_id}.json", fixture.model_dump_json(indent=1).encode())
        self._count_skipped(None)
        log.info("%s: %d listings", pack.id, len(listing_files(folder)))

    def _skip(self, listing_id: str, reason: str) -> None:
        html = self._unread_html()
        if _has_refusal_words(html):
            self._refuse("refusal wording on an item page")
            raise SourceBlocked("refusal wording on an item page")
        if not _clearly_ordinary(html, listing_id):
            raise SourceChanged(f"not clearly an ordinary page: {reason}")
        self._leave_out(listing_id, reason)

    def _leave_out(self, listing_id: str, reason: str) -> None:
        """The saved outline also keeps the listing from being opened again."""
        self._write_outline(listing_id, reason)
        self._count_skipped(reason)
        log.warning("skipped %s, we cannot read it: %s", listing_id, reason)

    def _skipped(self) -> dict[str, int]:
        """Kept in a file, because one night is several runs. (Not .json: that means a listing.)"""
        path = self._root / "unreadable" / "night.count"
        saved = json.loads(path.read_bytes()) if path.exists() else {}
        same = saved.get("night") == self._night
        return {k: saved[k] if same else 0 for k in ("total", "in_a_row")}

    def _count_skipped(self, reason: str | None) -> None:
        """None: a listing was read completely."""
        count = self._skipped()
        if reason is None and not count["in_a_row"]:
            return
        count["total"] += reason is not None
        count["in_a_row"] = 0 if reason is None else count["in_a_row"] + 1
        path = self._root / "unreadable" / "night.count"
        write(path, json.dumps({"night": self._night, **count}).encode())

    def _check_skipped(self) -> None:
        count = self._skipped()
        if count["total"] >= MAX_SKIPPED_PER_NIGHT or count["in_a_row"] >= MAX_SKIPPED_IN_A_ROW:
            raise TooManyUnreadable(f"{count['total']} pages, {count['in_a_row']} in a row")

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
        endings = ("json", "gone", "txt")  # txt: skipped, under unreadable/
        return any(any(self._root.glob(f"*/{listing_id}.{x}")) for x in endings)


def _clearly_ordinary(html: str, listing_id: str) -> bool:
    """Mercari's own item layout and this very listing. (Status 200 is certain: with any other
    status the source does not get as far as reading the page.)"""
    tree = LexborHTMLParser(html)
    try:
        shown = parse.product(tree).get("productID")
    except SourceChanged:
        return False
    layout = tree.css_first('[data-testid="item-detail-container"]')
    return layout is not None and shown == listing_id


def _has_refusal_words(html: str) -> bool:
    tree = LexborHTMLParser(html)
    title = tree.css_first("title")
    return looks_refused(f"{title.text() if title else ''} {parse.visible_text(tree)}")


def _clean(detail: ListingDetail, photo_urls: tuple[str, ...]) -> ListingDetail:
    return detail.model_copy(
        update={
            "title": hide_text(detail.title),
            "description": hide_text(detail.description),
            "comments": tuple(
                c.model_copy(update={"text": hide_text(c.text)}) for c in detail.comments
            ),
            "photo_urls": photo_urls,
        }
    )


def _saved_photo(folder: Path, stem: str) -> str | None:
    return next((p.name for p in folder.glob(f"{stem}.*") if p.suffix != ".tmp"), None)


def listing_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("m*.json"))


def _salt(path: Path) -> SecretBytes:
    """Its own salt, so that fixtures cannot be linked to the app's database."""
    if not path.exists():
        write(path, secrets.token_bytes(32))
    return SecretBytes(path.read_bytes())


def candidates(root: Path, pack: Pack, kind: str = "search") -> dict[str, str]:
    """Listing id to title from the saved pages of this kind ("search" or "sold"), newest first. A
    pack's searches take turns, so that the first ones are not all from one search."""
    pages: dict[str, list[ListingSummary]] = {}  # by search
    for path in sorted((root / pack.id).glob(f"{kind}-*.page.json")):
        page = SearchPage.model_validate_json(path.read_bytes())
        pages.setdefault(page.query.keywords, []).extend(page.listings)
    turns = chain.from_iterable(zip_longest(*pages.values()))
    found: dict[str, str] = {}
    for listing in turns:
        if listing is not None:
            found.setdefault(listing.listing_id, listing.title)
    return found


def _in_another_pack(root: Path, pack: Pack, listing_id: str) -> bool:
    return any(p.parent.name != pack.id for p in root.glob(f"*/{listing_id}.json"))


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


def _refuse_while_app_runs(lock_path: Path) -> None:
    """Looks at the lock the app holds while it runs (ops/cli.py) and does not keep it, so that the
    app can start at any time; the recorder then stops before the next listing."""
    if lock_path.exists():
        with lock_path.open("rb") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AppIsLive from None


def _limiter(config: Config, clock: Clock) -> MercariRateLimiter:
    return MercariRateLimiter(
        config.storage.limiter_state_path,
        clock,
        seconds_per_request=config.pace.seconds_per_request,
        max_per_day=config.pace.max_requests_per_day,
    )


def _clear_block(limiter: MercariRateLimiter) -> int:
    reason = limiter.blocked_reason()
    if reason is None:
        sys.stdout.write("no block stands\n")
        return 0
    sys.stdout.write(f"Mercari refused us: {reason}\n")
    if not sys.stdin.isatty():
        sys.stdout.write("only a person at a terminal may clear this\n")
        return 2
    if input("Type 'clear' to allow requests again: ").strip() != "clear":
        return 1
    limiter.clear_block()
    return 0


async def _record(args: argparse.Namespace, pack: Pack) -> int:
    root: Path = args.out
    clock = SystemClock()
    config = load_config(args.config, allow_placeholders=True)
    limiter = _limiter(config, clock)

    def may_go_on() -> None:
        _refuse_while_app_runs(config.storage.ledger_path.parent / "dealfinder.lock")
        if args.until is not None and clock.now() >= args.until:
            raise OutOfTime

    salt = _salt(root / "salt")  # one for all packs
    browser = _MeasuredBrowser(clock, root / "requests.jsonl")
    source = MercariSource(
        browser, limiter, clock, salt, Unread(root / "unreadable" / "last", clock)
    )
    recorder = Recorder(
        source,
        root,
        args.photos,
        lambda: browser.last_html,
        may_go_on,
        limiter.block,
        str(clock.now().astimezone(JST).date()),
    )
    if args.step == "pages":
        work = recorder.pages(pack, args.pages)
    else:
        known = [i for i in candidates(root, pack) if not _in_another_pack(root, pack, i)]
        ids = known[: args.count] if args.step == "general" else args.ids.read_text().split()
        if unknown := set(ids) - set(known) - set(candidates(root, pack, "sold")):
            raise ValueError(f"not on a saved search page: {sorted(unknown)}")
        work = recorder.listings(pack, ids, args.step)
    try:
        await work
    except SourceBlocked as e:
        log.error("STOPPED, Mercari refused: %s. Do not run again; tell the owner.", e)
        return 2
    except AppIsLive:
        log.error("the app is running, and the recorder must not take its requests. Stop it first.")
        return 6
    except OutOfTime:
        log.info("out of time; %s", limiter.requests_today())
        return 3
    except RequestBudgetExhausted as e:
        log.warning("%s. Run again tomorrow.", e)
        return 3
    except TooManyUnreadable as e:
        log.error("stopped, our parser cannot read: %s. Fix it from unreadable/ first.", e)
        return 5
    except (SourceUnavailable, SourceChanged) as e:
        log.error("stopped at an unexpected answer: %s. Do not go on without a person.", e)
        return 1
    finally:
        await source.close()
    log.info("done; %s", limiter.requests_today())
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    parser = argparse.ArgumentParser(description="Record real listings as fixtures")
    parser.add_argument("step", choices=("pages", "titles", "general", "top-up", "clear-block"))
    parser.add_argument("pack", nargs="?", default="")
    parser.add_argument("--pages", type=int, default=3)
    parser.add_argument("--count", type=int, default=25)
    parser.add_argument("--ids", type=Path, help="top-up: a file with listing ids")
    parser.add_argument("--photos", type=int, default=MAX_PHOTOS, help="at most, per listing")
    parser.add_argument(
        "--until",
        type=datetime.fromisoformat,
        help="open no listing after this, e.g. ...T07:00+09:00",
    )
    parser.add_argument("--config", type=Path, default=Path("contracts/config.example.toml"))
    parser.add_argument("--packs", type=Path, default=Path("packs"))
    parser.add_argument("--out", type=Path, default=Path("data/recording"))
    args = parser.parse_args()
    if args.until is not None and args.until.tzinfo is None:
        parser.error("--until needs a time zone, e.g. +09:00")
    if args.step == "clear-block":
        config = load_config(args.config, allow_placeholders=True)
        return _clear_block(_limiter(config, SystemClock()))
    log.info("30-day rule: %s", expire(args.out.resolve().parent.parent, SystemClock().now()))
    pack = load_packs(args.packs)[args.pack]
    if args.step == "titles":
        for kind in ("search", "sold"):
            for listing_id, title in candidates(args.out, pack, kind).items():
                sys.stdout.write(f"{listing_id}\t{kind}\t{title}\n")
        return 0
    return asyncio.run(_record(args, pack))


if __name__ == "__main__":
    raise SystemExit(main())
