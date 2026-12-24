"""One owner, one Mac, one market. Everything between the outer edges is the real app, joined by
the real `ops.run_app`; only these are invented:

    Market    what Mercari shows, as little of it as the real source can read
    Claude    the API's HTTP server, with scripted answers
    Chat      Telegram's HTTP server, and the owner's chat: what he sees, types and presses
    clock     FakeClock; nothing moves until `wait`

The two servers are transports under the app's own HTTP clients. No request leaves the process.
"""

import asyncio
import hashlib
import io
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from email import message_from_bytes
from functools import cache
from html.parser import HTMLParser
from itertools import pairwise
from pathlib import Path
from typing import Any, ClassVar

import httpx
import httpx2
from PIL import Image
from pydantic import SecretBytes, SecretStr

from contracts.config import AIConfig, DealConfig, PaceConfig, Secrets, StorageConfig
from contracts.config import TelegramConfig as TelegramSettings
from contracts.errors import SourceBlocked, SourceError
from contracts.interfaces import (
    Clock,
    ListingSource,
    PaidAI,
    RateLimiter,
    SpendLedger,
    Store,
    TelegramBot,
    WatchParser,
)
from contracts.models import (
    AIUsage,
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
    SpendScope,
    WatchSpec,
)
from contracts.packs import Pack, load_packs
from contracts.watches import Targets
from dealfinder.judge import create_ledger
from dealfinder.judge.client import ClaudeClient
from dealfinder.ops.app import run_app
from dealfinder.ops.packages import real_factories
from dealfinder.telegram.bot import Bot
from dealfinder.telegram.text import CAPTION_LIMIT, MESSAGE_LIMIT, length
from dealfinder.telegram.transport import Api
from fakes import FakeClock, fake_config
from fakes.ai import GOOD_VERDICT
from fakes.source import draw

PACKS = Path(__file__).parents[2] / "packs"
OWNER = 1001  # fake_config's
BOT_TOKEN = "1:invented-token"
CLAUDE_KEY = "invented-key"
PAGE_SIZE = 30
SP = "ゲームボーイアドバンスSP"


class QuickFile(sqlite3.Connection):
    """The real databases, minus two waits that took nine tenths of the run time on a busy Mac:
    for the disk to confirm each commit, and for the file locks between processes. So `kill` must
    close the connections, as the kernel would."""

    opened: ClassVar[list[sqlite3.Connection]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.opened.append(self)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        if sql == "PRAGMA synchronous = FULL":
            sql = "PRAGMA synchronous = OFF"
        elif sql == "PRAGMA fullfsync = ON":
            sql = "PRAGMA locking_mode = EXCLUSIVE"
        return super().execute(sql, parameters)

    @classmethod
    def close_all(cls) -> None:
        while cls.opened:
            cls.opened.pop().close()


@cache
def real_packs() -> dict[str, Pack]:
    return load_packs(PACKS)


# --- Mercari ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    at: datetime
    kind: str  # "search", "sold", "item" or "photo"
    what: str  # search words, listing id or photo address


@dataclass
class Market:
    """Outlives the app, as Mercari does."""

    listings: dict[str, ListingDetail] = field(default_factory=dict)
    recorded_sold: dict[str, tuple[ListingSummary, ...]] = field(default_factory=dict)
    pictures: dict[str, bytes] = field(default_factory=dict)  # else one is drawn from the address
    trouble: SourceError | None = None  # every request ends like this
    calls: list[Call] = field(default_factory=list)

    def asked(self, kind: str, what: str = "", since: datetime | None = None) -> int:
        return sum(
            c.kind == kind and what in c.what and (since is None or c.at >= since)
            for c in self.calls
        )


class Stall:
    """The ListingSource of one start of the app."""

    def __init__(self, market: Market, limiter: RateLimiter, clock: Clock) -> None:
        self._market, self._limiter, self._clock = market, limiter, clock

    async def _request(self, kind: str, what: str) -> None:
        await self._limiter.acquire()
        self._market.calls.append(Call(self._clock.now(), kind, what))
        if self._market.trouble is not None:
            if isinstance(self._market.trouble, SourceBlocked):
                self._limiter.block(str(self._market.trouble))
            raise self._market.trouble

    async def search(self, query: SearchQuery) -> SearchPage:
        sold = query.status is ListingStatus.SOLD
        await self._request("sold" if sold else "search", query.keywords)
        now = self._clock.now()
        words = query.keywords.lower().split()
        low, high = query.price_min_jpy or 0, query.price_max_jpy or 10**9
        found: list[ListingDetail] = [
            x
            for x in self._market.listings.values()
            if x.status is query.status
            and low <= x.price_jpy <= high
            and all(w in x.title.lower() for w in words)
        ]
        found.sort(key=lambda x: x.listed_at or now, reverse=True)
        tiles = [_tile(x, now) for x in found]
        if sold:
            tiles += self._market.recorded_sold.get(query.keywords, ())
        start = (query.page - 1) * PAGE_SIZE
        return SearchPage(
            query=query,
            fetched_at=now,
            listings=tuple(tiles[start : start + PAGE_SIZE]),
            has_more=len(tiles) > start + PAGE_SIZE,
        )

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        await self._request("item", listing_id)
        listing = self._market.listings.get(listing_id)
        return listing and listing.model_copy(update={"observed_at": self._clock.now()})

    async def fetch_photo(self, url: str) -> Photo | None:
        await self._request("photo", url)
        content = self._market.pictures.get(url)
        kind = "image/jpeg" if content else "image/png"
        return Photo(url=url, media_type=kind, content=content or draw(url))

    def clear_block(self) -> None:
        self._limiter.clear_block()

    async def close(self) -> None: ...


def _tile(x: ListingDetail, now: datetime) -> ListingSummary:
    """What MercariSource.search can fill in. Shipping, grade, seller and age stay unknown."""
    return ListingSummary(
        listing_id=x.listing_id,
        url=x.url,
        title=x.title,
        price_jpy=x.price_jpy,
        status=x.status,
        sale_format=x.sale_format,
        thumbnail_url=x.thumbnail_url,
        observed_at=now,
    )


def as_jpeg(png: bytes) -> bytes:
    """The same picture, uploaded again: smaller and re-encoded."""
    out = io.BytesIO()
    with Image.open(io.BytesIO(png)) as image:
        image.convert("RGB").resize((216, 192)).save(out, "JPEG", quality=80)
    return out.getvalue()


# --- Claude -----------------------------------------------------------------------------------


@dataclass
class Claude:
    """Finds everything good and genuine, unless told otherwise."""

    verdicts: dict[str, dict[str, object]] = field(default_factory=dict)  # by title
    watches: dict[str, WatchSpec] = field(default_factory=dict)  # by the owner's sentence
    titles: dict[str, str] = field(default_factory=dict)  # by listing id, which Claude never sees
    read: list[str] = field(default_factory=list)  # titles, one for each answer or hang
    hangs: bool = False
    overloaded: int = 0  # so many requests are turned away first
    faults: list[str] = field(default_factory=list)  # mistakes of this server

    def reads(self, listing_id: str) -> int:
        return self.read.count(self.titles[listing_id])

    async def serve(self, request: httpx2.Request) -> httpx2.Response:
        try:
            return await self._serve(request)
        except Exception as e:  # the client would take it for a lost connection
            self.faults.append(repr(e))
            raise

    async def _serve(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == f"Bearer {CLAUDE_KEY}"
        if self.overloaded:
            self.overloaded -= 1
            error = {"type": "overloaded_error", "message": "Overloaded"}
            return httpx2.Response(529, json={"type": "error", "error": error})
        body = json.loads(await request.aread())
        texts = [b["text"] for b in body["messages"][0]["content"] if b["type"] == "text"]
        prompt = "\n".join(texts)
        if "item_kind" in body["output_config"]["format"]["schema"]["properties"]:
            seller = re.search(r"<(listing_\w+)>\n(\{.*\})\n</\1>", prompt, re.DOTALL)
            assert seller, "the seller's text is fenced off"
            title = json.loads(seller[2])["title"]
            assert title not in body["system"]
            self.read.append(title)
            suggested = re.search(r"suggests model (\S+)", prompt)
            model = suggested[1] if suggested and suggested[1] != "unknown" else None
            answer = GOOD_VERDICT.model_dump(mode="json") | {"model_id": model}
            answer |= self.verdicts.get(title, {})
        else:
            answer = self.watches[prompt.rsplit("\n", 1)[-1]].model_dump(mode="json")
        if self.hangs:
            await asyncio.Event().wait()
        return httpx2.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": json.dumps(answer)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 7_500, "output_tokens": 300},
            },
        )


# --- Telegram ---------------------------------------------------------------------------------


@dataclass
class Message:
    """One the bot sent, as the owner sees it now."""

    message_id: int
    text: str
    buttons: dict[str, str]  # label -> data
    photo: bytes | None = None
    silent: bool = False
    links: dict[str, str] = field(default_factory=dict)  # label -> address

    @property
    def marks(self) -> str:
        """The line of an alert that says what kind of deal it is."""
        return self.text.split("\n")[2]

    @property
    def is_alert(self) -> bool:
        return "Good" in self.buttons and "Bad" in self.buttons


@dataclass
class Chat:
    """Telegram's side: outlives the app, and keeps updates until they are confirmed."""

    messages: list[Message] = field(default_factory=list)
    toasts: list[str] = field(default_factory=list)
    updates: list[dict[str, object]] = field(default_factory=list)
    offline: bool = False
    flood: int = 0  # so many messages are refused first: 30 s to wait
    # Telegram takes the next alert, but its answer never arrives.
    loses_answer: bool = False
    news: asyncio.Event = field(default_factory=asyncio.Event)
    _last_update: int = 700

    def push(self, update: dict[str, object]) -> None:
        self._last_update += 1
        self.updates.append({"update_id": self._last_update, **update})
        self.news.set()

    @property
    def alerts(self) -> list[Message]:
        return [m for m in self.messages if m.is_alert]

    def alerts_for(self, listing_id: str) -> list[Message]:
        return [m for m in self.alerts if any(listing_id in url for url in m.links.values())]

    def saying(self, words: str) -> list[Message]:
        return [m for m in self.messages if words in m.text]


class _Tags(HTMLParser):
    """Telegram refuses a message whose tags do not pair up."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.open: list[str] = []
        self.bad = False
        self.feed(text)
        self.close()

    def handle_starttag(self, tag: str, attrs: object) -> None:
        self.bad = self.bad or tag not in ("b", "i", "a", "code")
        self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        self.bad = self.bad or not self.open or self.open.pop() != tag


class _Refused(Exception):
    """Status code and `parameters` of Telegram's answer."""


def _form(content_type: str, body: bytes) -> tuple[dict[str, Any], bytes | None]:
    """The parameters, and the photo if there is one."""
    if content_type.startswith("application/json"):
        return json.loads(body), None
    params: dict[str, Any] = {}
    photo = None
    form = message_from_bytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    for part in form.walk():
        name, content = (
            part.get_param("name", header="content-disposition"),
            part.get_payload(decode=True),
        )
        if not isinstance(content, bytes):
            continue
        if name == "photo":
            photo = content
        elif name in ("caption", "parse_mode"):
            params[name] = content.decode()
        else:
            params[str(name)] = json.loads(content)
    return params, photo


class Line(httpx.AsyncBaseTransport):
    """Telegram's server, as one start of the app reaches it."""

    def __init__(self, chat: Chat) -> None:
        self._chat = chat
        self.lost = asyncio.Event()
        self.dead = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._chat.offline:
            raise httpx.ConnectError("offline", request=request)
        path, method = request.url.path.rsplit("/", 1)
        assert (request.url.host, path) == ("api.telegram.org", f"/bot{BOT_TOKEN}")
        params, photo = _form(request.headers["content-type"], await request.aread())
        try:
            result = await self._do(method, params, photo)
        except _Refused as e:
            code, more = e.args
            body = {"ok": False, "error_code": code, "description": "refused", "parameters": more}
            return httpx.Response(code, json=body)
        return httpx.Response(200, json={"ok": True, "result": result})

    async def _do(self, method: str, params: dict[str, Any], photo: bytes | None) -> object:
        chat = self._chat
        if method == "getUpdates":
            return await self._updates(params)
        if method == "answerCallbackQuery":
            chat.toasts.append(params["text"])
            return True
        assert params["chat_id"] == OWNER
        if chat.flood:
            chat.flood -= 1
            raise _Refused(429, {"retry_after": 30})
        text = params["caption"] if photo else params["text"]
        tags = _Tags(text)
        if tags.bad or tags.open or length(text) > (CAPTION_LIMIT if photo else MESSAGE_LIMIT):
            raise _Refused(400, {})
        shown = Message(
            len(chat.messages) + 1,
            text.replace("\u2060", ""),  # the invisible joiner that stops links in seller text
            _labels(params),
            photo,
            params.get("disable_notification", False),
            _labels(params, "url"),
        )
        if method == "editMessageText":
            old = next(m for m in chat.messages if m.message_id == params["message_id"])
            old.text, old.buttons = shown.text, shown.buttons
            return {"message_id": old.message_id}
        assert method == ("sendPhoto" if photo else "sendMessage")
        chat.messages.append(shown)
        if chat.loses_answer and shown.is_alert:
            chat.loses_answer = False
            await self.lost.wait()
            raise httpx.ReadTimeout("no answer")
        return {"message_id": shown.message_id}

    async def _updates(self, params: Mapping[str, object]) -> object:
        chat, offset = self._chat, params.get("offset")
        if isinstance(offset, int):
            chat.updates = [u for u in chat.updates if int(str(u["update_id"])) >= offset]
        while not chat.updates or self.dead:
            chat.news.clear()
            await chat.news.wait()
        return list(chat.updates)


def _labels(params: Mapping[str, object], kind: str = "callback_data") -> dict[str, str]:
    markup = params.get("reply_markup")
    rows = markup["inline_keyboard"] if isinstance(markup, dict) else []
    return {b["text"]: b[kind] for row in rows for b in row if kind in b}


# --- The Mac with the app on it ---------------------------------------------------------------


@dataclass
class _Running:
    task: asyncio.Task[None]
    stop: asyncio.Event
    lines: list[Line]


class Day:
    def __init__(self, folder: Path) -> None:
        self.clock = FakeClock(auto=False)
        self.config = fake_config(folder)
        self.market, self.claude, self.chat = Market(), Claude(), Chat()
        self._app: _Running | None = None
        self._killed: list[_Running] = []
        self._serial = 10_000_000_000

    @property
    def now(self) -> datetime:
        return self.clock.now()

    # --- the app: start, stop, kill -----------------------------------------------------------

    async def start(self, *, no_key: str = "") -> None:
        """`no_key`: why ops could not get the Claude key."""
        lines: list[Line] = []

        def source(
            limiter: RateLimiter,
            clock: Clock,
            seller_salt: SecretBytes,
            unread_dir: Path | None = None,
        ) -> ListingSource:
            return Stall(self.market, limiter, clock)

        def paid_ai(
            api_key: SecretStr,
            storage: StorageConfig,
            ledger: SpendLedger,
            scope: SpendScope,
            ai: AIConfig,
            clock: Clock,
        ) -> PaidAI:
            server = httpx2.AsyncClient(transport=httpx2.MockTransport(self.claude.serve))
            return ClaudeClient(api_key, storage, ledger, scope, ai, clock, server)

        def telegram(
            token: SecretStr,
            telegram: TelegramSettings,
            store: Store,
            targets: Targets,
            watch_parser: WatchParser | None,
            pace: PaceConfig,
            deal: DealConfig,
            clock: Clock,
        ) -> TelegramBot:
            lines.append(Line(self.chat))
            api = Api(token, lines[-1])
            return Bot(api, telegram, store, targets, watch_parser, pace, deal, clock)

        secrets = Secrets(
            telegram_bot_token=SecretStr(BOT_TOKEN),
            anthropic_api_key=None if no_key else SecretStr(CLAUDE_KEY),
            seller_salt=SecretBytes(b"s" * 32),
        )
        factories = replace(real_factories(), source=source, paid_ai=paid_ai, telegram=telegram)
        stop = asyncio.Event()
        running = run_app(self.config, secrets, real_packs(), factories, self.clock, no_key, stop)
        self._app = _Running(asyncio.create_task(running), stop, lines)
        await self.wait(seconds=2)

    async def stop(self) -> None:
        """As launchd does it."""
        assert self._app is not None
        self._app.stop.set()
        await self._app.task
        self._app = None

    def kill(self) -> None:
        """Like `kill -9`: it does nothing any more, not even clean up. Its clock
        stands still for ever; the next start gets a new one."""
        assert self._app is not None
        for line in self._app.lines:
            line.dead = True
        self._killed.append(self._app)
        self._app = None
        QuickFile.close_all()
        self.clock = FakeClock(self.now, auto=False)

    async def close(self) -> None:
        for app in self._killed:
            for line in app.lines:
                line.lost.set()
            app.stop.set()
            await asyncio.wait([app.task])
            app.task.exception()  # its database is gone, so it may well have one
        if self._app is not None:
            await self.stop()
        QuickFile.close_all()
        # True of every story: never faster than one request in 5 s.
        gaps = [(b.at - a.at).total_seconds() for a, b in pairwise(self.market.calls)]
        assert min(gaps, default=5.0) >= 5.0
        assert not self.chat.saying("Unexpected error")
        assert not self.claude.faults

    async def wait(self, *, hours: float = 0, minutes: float = 0, seconds: float = 0) -> None:
        await self.clock.advance(hours * 3600 + minutes * 60 + seconds)
        if self._app is not None and self._app.task.done():
            self._app.task.result()
            raise AssertionError("the app ended by itself")

    # --- the market ---------------------------------------------------------------------------

    def offer(
        self,
        title: str,
        price: int,
        *,
        seller: str = "",
        description: str = "動作確認済みです。",
        condition: ItemCondition = ItemCondition.GOOD,
        shipping: Shipping = Shipping.SELLER_PAYS,
        status: ListingStatus = ListingStatus.ON_SALE,
        ago: timedelta = timedelta(0),
        picture: bytes | None = None,
        sees: dict[str, object] | None = None,
    ) -> str:
        """Put a listing up. `sees`: what Claude finds in it, where that is not all good."""
        self._serial += 1
        listing_id = f"m{self._serial}"
        photos = tuple(f"https://photos.example.invalid/{listing_id}/{i}.png" for i in range(3))
        if picture:
            self.market.pictures[photos[0]] = picture
        self.claude.titles[listing_id] = title
        if sees:
            self.claude.verdicts[title] = sees
        self.market.listings[listing_id] = ListingDetail(
            listing_id=listing_id,
            url=f"https://listings.example.invalid/{listing_id}",
            title=title,
            price_jpy=price,
            status=status,
            sale_format=SaleFormat.FIXED_PRICE,
            shipping=shipping,
            condition=condition,
            thumbnail_url=photos[0],
            seller_hash=hashlib.sha256((seller or listing_id).encode()).hexdigest()[:32],
            seller_rating=SellerRating(stars=4.9, reviews=120),
            listed_at=self.now - ago,
            observed_at=self.now,
            description=description,
            photo_urls=photos,
        )
        return listing_id

    def sold(self, title: str, prices: Iterable[int]) -> None:
        for price in prices:
            self.offer(title, price, status=ListingStatus.SOLD, ago=timedelta(days=2))

    def usual_prices(self) -> None:
        """10,000 yen, and 4,000 for junk."""
        self.sold(f"{SP} 本体", range(9_600, 10_500, 100))
        self.sold(f"{SP} 本体 ジャンク", range(3_600, 4_500, 100))

    def change(self, listing_id: str, **update: object) -> None:
        old = self.market.listings[listing_id]
        self.market.listings[listing_id] = old.model_copy(update=update)

    # --- the owner ----------------------------------------------------------------------------

    async def says(self, text: str) -> Message:
        """Type something. Returns the bot's last answer."""
        person = {"id": OWNER}
        date = int(self.now.timestamp())
        message = {"message_id": 1, "chat": person, "from": person, "date": date, "text": text}
        self.chat.push({"message": message})
        await self.wait(seconds=4)
        return self.chat.messages[-1]

    async def press(self, message: Message, label: str) -> Message:
        """Press a button. Returns the message as it is then."""
        person = {"id": OWNER}
        under = {"message_id": message.message_id, "chat": person, "date": 1}
        press = {"id": "p", "from": person, "message": under, "data": message.buttons[label]}
        self.chat.push({"callback_query": press})
        await self.wait(seconds=4)
        return message

    def spend_all_but(self, micro_usd: int) -> None:
        """Another checkout uses up the day's AI money: the ledger is shared."""
        ledger = create_ledger(self.config.storage, self.config.ai, self.clock)
        totals = ledger.totals()
        left = totals.running_cap_micro_usd - totals.running_today_micro_usd - micro_usd
        entry = ledger.reserve(SpendScope.RUNNING, "elsewhere", "any", left)
        ledger.settle(entry, AIUsage(input_tokens=0, output_tokens=0), left)

    def ask_all_but(self, requests: int) -> None:
        """F1's recorder uses up the day's Mercari requests: the count is shared."""
        path = self.config.storage.limiter_state_path
        state = json.loads(path.read_text(encoding="utf-8"))
        state["count"] = self.config.pace.max_requests_per_day - requests
        path.write_text(json.dumps(state), encoding="utf-8")

    def on_disk(self, text: str) -> bool:
        """Whether the app's database files hold it anywhere, deleted pages included."""
        path = self.config.storage.db_path
        everything = b"".join(f.read_bytes() for f in path.parent.glob(f"{path.name}*"))
        return any(x in everything for x in (text.encode(), json.dumps(text)[1:-1].encode()))
