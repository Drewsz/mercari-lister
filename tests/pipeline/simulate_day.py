"""A full day against an invented market, on the fake clock and the real rate limiter.

    uv run python -m tests.pipeline.simulate_day [scenarios]

They are live noon today nine other one forty none edits.

"live" is the owner's setting of 2026-12-24: 4,000 requests a day, 10 s apart, ten watches with
about 670 new listings a day and 480 on sale before, and one broad watch with 100 new ones an hour.
"noon" is the same, started at
12:00 JST with 3,000 requests spent. "today" is the setting of 2026-12-25: 7,000
requests a day and no broad watch, so that the queue is empty most of the time and there is room
for a more thorough look. The others are nine watches at the default limits; with "other"
a second program uses half of the limiter from 00:15 to 07:00.

The scenarios run side by side, each with several markets. Each run starts at 08:00 JST on a market
full of old listings and reports two days: the FIRST, up to midnight, and the SECOND, a full one,
when the re-read list has filled up. The owner's edits come on the second day. The watches come from
the real packs; listing counts, prices and latencies are assumptions, stated below. Requests, pace
and the order of work are those of the app.
"""

import asyncio
import hashlib
import json
import random
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from contracts.fixtures import to_summary
from contracts.interfaces import RateLimiter
from contracts.models import (
    Alert,
    AlertTrigger,
    FilterResult,
    ItemKind,
    JudgeResult,
    ListingDetail,
    ListingStatus,
    Photo,
    Priority,
    ReadStage,
    SaleFormat,
    SearchPage,
    SearchQuery,
    Shipping,
    WatchSpec,
    WatchState,
)
from contracts.packs import PackSearch, Target, load_packs
from contracts.ratelimit import MercariRateLimiter
from contracts.rules import JST, jst_day
from contracts.watches import Targets, seed_watches
from dealfinder.pipeline import create_pipeline
from fakes import (
    FakeClock,
    FakeDeduper,
    FakeFilter,
    FakeJudge,
    FakeLedger,
    FakePricing,
    FakeSource,
    FakeStore,
    FakeTelegram,
    fake_config,
)
from fakes.source import draw

SCENARIOS = ("live", "noon")
MORE_SCENARIOS = ("today", "nine", "other", "one", "forty", "none", "edits")
SEEDS = (1, 2, 3)
PACKS = Path(__file__).parents[2] / "packs"
DAY1 = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)  # 00:00 JST
DAY2 = DAY1 + timedelta(days=1)
DAYS = ("first", "second")
MORNING, NOON = (DAY1 + timedelta(hours=h) for h in (8, 12))
END = DAY2 + timedelta(days=1)
PAGE_LOAD, PHOTO_LOAD, FIRST_READ, SECOND_READ, SEND = 3.0, 1.0, 8.0, 20.0, 1.0  # seconds
# Measured on 2026-12-23, 21:15 to 23:35 JST, with nine watches: about 80 new listings an hour that
# pass the title filter; 53% of them not the product; pages of 120, of which about 70 pass.
PER_SEARCH = 72  # new listings a day that pass: with 12 searches 80 an hour in the late evening
DROPPED = 0.6  # for each of them, so many that the title filter drops
NOT_PRODUCT = 0.53
# Price in percent of the usual one, with weights. The products are measured (68 of them); of the
# rest only that a quarter costs more than usual.
PRODUCT_PRICES = (((130, 250), 38), ((100, 130), 15), ((72, 100), 12), ((40, 68), 3))
OTHER_PRICES = (((100, 200), 25), ((15, 100), 75))
FIRST_READ_USD = 0.0017
BACKLOG = 150  # older ones per search that pass; the good ones among the products are gone
BACKLOG_SOLD = 0.10  # share sold per day: older ones then move up onto page 1
DROPS = 0.03  # share of the products that falls to 55% of the usual price 12 h later
OTHER_PROGRAM = (DAY1 + timedelta(minutes=15), DAY1 + timedelta(hours=7))  # on the second day too
# The live watches: new listings that pass the title filter, by watch and by hour (JST).
LIVE_MIX = (95, 83, 56, 54, 31, 30, 21, 7, 6, 3)
LIVE_HOURS = [25] * 2 + [12] * 4 + [25] * 12 + [45] * 6
LIVE_BACKLOG = 480
BROAD = "XQ900"
BROAD_PER_DAY = 2400
# Titles that look like an extra: of what is not the product, and of the product.
EXTRA_OTHER, EXTRA_PRODUCT = 0.55, 0.05
HOURS = [2, 1, 0.3, 0.2, 0.2, 0.3, 1, 2, 2, 2, 3, 3, 4, 3, 3, 3, 3, 3, 4, 5, 6, 7, 7, 5]


class Done(BaseException):
    """The simulated days are over."""


class DayClock(FakeClock):
    """Does what the owner does when its time has come, also in the middle of a piece of work."""

    def __init__(self, start: datetime) -> None:
        super().__init__(start)
        self.owner: list[tuple[datetime, Callable[[], object]]] = []

    async def sleep(self, seconds: float) -> None:
        if self.now() >= END:
            raise Done
        await super().sleep(seconds)
        while self.owner and self.owner[0][0] <= self.now():
            self.owner.pop(0)[1]()


class SharedLimiter(MercariRateLimiter):
    """Each night another program takes every second slot, and its requests count as well."""

    other = 0
    _until: datetime | None = None

    def __init__(self, *args: Any, **more: Any) -> None:
        super().__init__(*args, **more)
        self.shares = True

    async def spend(self, count: int) -> None:
        """So many were made before the start; nothing else shares it."""
        self.shares = False
        self._book_slot()
        self._count(count - 1)

    async def acquire(self) -> None:
        if not self.shares:
            return await super().acquire()
        now = self._clock.now()
        for day in (timedelta(0), timedelta(days=1)):
            start, end = (at + day for at in OTHER_PROGRAM)
            since = max(start, self._until or start)
            if start <= now:
                missed = int((min(now, end) - since) / (2 * self._gap)) if since < end else 0
                if missed > 0:
                    self._until = since + missed * 2 * self._gap
                    self._book_slot()
                    self._count(missed - 1)
                    self.other += missed
        return await super().acquire()

    def _count(self, more: int) -> None:
        state = json.loads(self._path.read_text())
        state["count"] += more
        self._path.write_text(json.dumps(state))


class Market(FakeSource):
    """Each listing shows under one search from the second it is listed until it is sold."""

    PAGE_SIZE = 120

    def __init__(self, limiter: RateLimiter, clock: DayClock) -> None:
        super().__init__([], limiter, clock)
        self.clock = clock
        self.by_search: dict[str, list[ListingDetail]] = defaultdict(list)
        self.sold: dict[str, list[ListingDetail]] = {}
        self.watch_of: dict[str, str] = {}  # search words or listing id -> watch
        self.sold_at: dict[str, datetime] = {}
        self.backlog: set[str] = set()
        self.others: set[str] = set()  # not the product
        self.usual: dict[str, int] = {}
        self.reach: set[str] = set()  # not dearer than usual: the others are never opened
        self.deals: set[str] = set()
        self.drops: set[str] = set()
        self.log: list[tuple[datetime, str, str]] = []  # when, kind, search words or listing

    async def _load(self, kind: str, what: str, seconds: float) -> None:
        await self._limiter.acquire()
        self.log.append((self.clock.now(), kind, what))
        await self.clock.sleep(seconds)

    async def search(self, query: SearchQuery) -> SearchPage:
        is_sold = query.status is ListingStatus.SOLD
        await self._load("sold page" if is_sold else "search", query.keywords, PAGE_LOAD)
        now, first = self.clock.now(), (query.page - 1) * self.PAGE_SIZE
        if is_sold:
            found = self.sold.get(query.keywords, [])  # an extra has no sold page here
        else:
            listed = self.by_search[query.keywords]
            found = [
                x
                for x in reversed(listed)
                if x.listed_at and x.listed_at <= now < self.sold_at.get(x.listing_id, END)
            ]
        return SearchPage(
            query=query,
            fetched_at=now,
            listings=tuple(
                to_summary(x).model_copy(update={"observed_at": now, "price_jpy": self.price(x)})
                for x in found[first : first + self.PAGE_SIZE]
            ),
            has_more=len(found) > first + self.PAGE_SIZE,
        )

    def broad(self, listing_id: str) -> bool:
        return self._listings[listing_id].title.startswith(BROAD)

    def price(self, listing: ListingDetail) -> int:
        falls = (listing.listed_at or END) + timedelta(hours=12)
        if listing.listing_id in self.drops and self.clock.now() > falls:
            return self.usual[listing.listing_id] * 55 // 100
        return listing.price_jpy

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        await self._load("item", listing_id, PAGE_LOAD)
        now, listing = self.clock.now(), self._listings[listing_id]
        gone = now >= self.sold_at.get(listing_id, END)
        status = ListingStatus.SOLD if gone else ListingStatus.ON_SALE
        update = {"observed_at": now, "price_jpy": self.price(listing), "status": status}
        return listing.model_copy(update=update)

    async def fetch_photo(self, url: str) -> Photo | None:
        await self._load("photo", url.split("/")[-2], PHOTO_LOAD)
        return Photo(url=url, media_type="image/png", content=draw(url))


class SlowJudge(FakeJudge):
    def __init__(self, market: Market, clock: DayClock) -> None:
        super().__init__([], clock)
        self.market = market
        self.reads: list[tuple[datetime, ReadStage]] = []

    async def judge(
        self,
        listing: ListingDetail,
        filter_result: FilterResult,
        photos: Sequence[Photo],
        stage: ReadStage,
    ) -> JudgeResult:
        await self._clock.sleep(FIRST_READ if stage is ReadStage.FIRST else SECOND_READ)
        self.reads.append((self._clock.now(), stage))
        result = await super().judge(listing, filter_result, photos, stage)
        if listing.listing_id not in self.market.others:
            return result
        verdict = result.verdict.model_copy(update={"item_kind": ItemKind.OTHER})
        return result.model_copy(update={"verdict": verdict})


class SlowTelegram(FakeTelegram):
    def __init__(self, clock: DayClock) -> None:
        super().__init__()
        self.clock = clock
        self.sent: list[tuple[datetime, Alert]] = []

    async def send_alert(self, alert: Alert, photo: Photo | None, *, silent: bool = False) -> int:
        await self.clock.sleep(SEND)
        self.sent.append((self.clock.now(), alert))
        return await super().send_alert(alert, photo, silent=silent)


def make_listing(
    number: str, title: str, price: int, at: datetime, photos: int, status: ListingStatus
) -> ListingDetail:
    urls = tuple(f"https://photos.example.invalid/{number}/{i}.png" for i in range(photos))
    return ListingDetail(
        listing_id=number,
        url=f"https://listings.example.invalid/{number}",
        title=title,
        price_jpy=price,
        status=status,
        sale_format=SaleFormat.FIXED_PRICE,
        shipping=Shipping.SELLER_PAYS,
        thumbnail_url=urls[0],
        seller_hash=hashlib.sha256(number.encode()).hexdigest()[:32],
        listed_at=at,
        observed_at=at,
        description="動作確認済みです",
        photo_urls=urls,
    )


def usual_of(target: Target) -> int:
    """A price whose 40% and, if possible, 250% lie inside every search of the watch."""
    low = max(s.price_min_jpy for s in target.searches)
    high = min(s.price_max_jpy for s in target.searches)
    return max(low * 5 // 2 + 1, min(9000, high * 2 // 5))


def fill(
    market: Market, targets: Targets, listing_filter: FakeFilter, seed: int, *, live: bool
) -> None:
    rng = random.Random(seed)  # noqa: S311 - invented listings, not a secret
    serial = 0

    def add(target: Target, search: PackSearch, day: datetime | None, usual: int) -> None:
        """`day` None: an old one."""
        nonlocal serial
        serial += 1
        number = f"m{serial:07d}"
        hours = [1] * 24 if search.keywords == BROAD else LIVE_HOURS if live else HOURS
        hour = timedelta(hours=rng.choices(range(24), hours)[0], seconds=rng.uniform(0, 3600))
        at = day + hour if day else DAY1 - timedelta(days=rng.uniform(0, 14))
        other = rng.random() < NOT_PRODUCT
        bands = OTHER_PRICES if other else PRODUCT_PRICES if day else PRODUCT_PRICES[:-1]
        (band,) = rng.choices([b for b, _ in bands], [weight for _, weight in bands])
        percent = rng.randint(*band)
        deal = not other and percent < 70
        price = min(max(usual * percent // 100, search.price_min_jpy), search.price_max_jpy)
        base = rng.choice([m for m in target.models if m.variant_of is None])
        extra = live and rng.random() < (EXTRA_OTHER if other else EXTRA_PRODUCT)
        what = "ソフト付き" if extra else "本体"
        x = make_listing(
            number,
            f"{base.model_number} {what} {number}",
            price,
            at,
            rng.randint(2, 10),
            ListingStatus.ON_SALE,
        )
        found = listing_filter.check_detail(x, target.watch_id)
        if not found.passed or found.model_id != base.id:
            raise ValueError(f"the invented listing does not fit {target.name}: {found}")
        market.put(x)
        market.by_search[search.keywords].append(x)
        market.watch_of[number] = target.watch_id
        market.usual[number] = usual
        if other:
            market.others.add(number)
        if day is None:
            market.backlog.add(number)
            if (sold := rng.expovariate(BACKLOG_SOLD)) < 2:
                market.sold_at[number] = market.clock.now() + timedelta(days=sold)
        if percent <= 100:
            market.reach.add(number)
        if deal:
            market.deals.add(number)
        elif not other and rng.random() < DROPS:
            market.drops.add(number)
        if rng.random() < DROPPED:
            junk = x.model_copy(update={"listing_id": number + "a", "title": f"箱のみ {number}a"})
            market.by_search[search.keywords].append(junk)

    parts = zip((t.watch_id for t in targets.active()), LIVE_MIX, strict=False)
    shares = {i: part / sum(LIVE_MIX) for i, part in parts}
    for target in targets.active():
        usual = usual_of(target)
        for search in target.searches:
            market.watch_of[search.keywords] = target.watch_id
            backlog, per_day = BACKLOG, PER_SEARCH
            if live:
                share = shares.get(target.watch_id, 0) / len(target.searches)
                backlog, per_day = round(LIVE_BACKLOG * share), round(sum(LIVE_HOURS) * share)
            if search.keywords == BROAD:
                backlog, per_day = 100, BROAD_PER_DAY
            for _ in range(backlog):
                add(target, search, None, usual)
            for day in (DAY1, DAY2):
                for _ in range(per_day):
                    add(target, search, day, usual)
        for m in target.models:
            if m.sold_keywords:
                market.sold[m.sold_keywords] = [
                    make_listing(f"s{m.id.replace('-', '')}{i}", f"{m.model_number} 本体",
                                 usual - 100 + 10 * i, DAY1, 1, ListingStatus.SOLD)
                    for i in range(20)
                ]  # fmt: skip
    for listings in market.by_search.values():
        listings.sort(key=lambda x: x.listed_at or DAY1)


def is_live(scenario: str) -> bool:
    return scenario in ("live", "noon", "today")


def set_up_watches(scenario: str, store: FakeStore, targets: Targets) -> None:
    if scenario == "none":
        return
    seed_watches(store, targets.packs)
    if is_live(scenario):
        store.add_watch(WatchSpec(name="Lens", phrases=("XQ800", "XQ801")))
        if scenario != "today":
            store.add_watch(WatchSpec(name="Broad", phrases=(BROAD,)))
    if scenario == "one":
        for watch in store.watches()[1:]:
            store.set_watch_state(watch.watch_id, WatchState.PAUSED)
    if scenario == "forty":
        order = (Priority.HIGH, Priority.NORMAL, Priority.NORMAL, Priority.LOW)
        for i in range(40 - sum(d.searches for d in targets.demands())):
            spec = WatchSpec(name=f"Thing {i}", phrases=(f"XQ{i + 100}",), priority=order[i % 4])
            store.add_watch(spec)


EDIT, PAUSE, RESUME, DELETE = (DAY2 + timedelta(hours=h, minutes=7) for h in (9, 13, 16, 20))


def edited(targets: Targets) -> str:
    """A watch with two searches."""
    return next(d.watch_id for d in targets.demands() if d.searches == 2)


def owner_acts(store: FakeStore, watch_id: str) -> list[tuple[datetime, Callable[[], object]]]:
    def edit() -> None:
        watch = next(w for w in store.watches() if w.watch_id == watch_id)
        spec = watch.spec.model_copy(update={"percent_of_usual": 60, "exclude": ("難あり",)})
        store.update_watch(watch_id, spec, watch.revision)

    return [
        (EDIT, edit),
        (PAUSE, lambda: store.set_watch_state(watch_id, WatchState.PAUSED)),
        (RESUME, lambda: store.set_watch_state(watch_id, WatchState.ACTIVE)),
        (DELETE, lambda: store.set_watch_state(watch_id, WatchState.DELETED)),
    ]


@dataclass
class Result:
    """Of one day; summed over the markets."""

    title: str = ""
    requests: Counter[str] = field(default_factory=Counter)
    closest: float = float("inf")
    delays: dict[str, list[float]] = field(default_factory=lambda: {"day": [], "night": []})
    gaps: list[float] = field(default_factory=list)  # minutes between polls of a search, 6 to 24 h
    new: Counter[str] = field(default_factory=Counter)
    reach: Counter[str] = field(default_factory=Counter)  # of `new`
    waits: dict[str, list[float]] = field(default_factory=dict)  # minutes from listed to opened
    totals: Counter[str] = field(default_factory=Counter)
    notices: Counter[str] = field(default_factory=Counter)
    spans: dict[str, Counter[str]] = field(default_factory=dict)

    def add(self, other: "Result") -> None:
        self.title = other.title
        self.requests += other.requests
        self.closest = min(self.closest, other.closest)
        for name, values in other.delays.items():
            self.delays[name] += values
        self.gaps += other.gaps
        self.new += other.new
        self.reach += other.reach
        for name, values in other.waits.items():
            self.waits.setdefault(name, []).extend(values)
        self.totals.update(other.totals)
        self.notices += other.notices
        for name, counts in other.spans.items():
            self.spans.setdefault(name, Counter()).update(counts)


async def simulate(scenario: str, seed: int, folder: Path) -> dict[str, Result]:
    start = NOON if scenario == "noon" else MORNING
    clock, config = DayClock(start), fake_config(folder)
    if is_live(scenario):
        cap = 7000 if scenario == "today" else 4000
        pace = {"max_requests_per_day": cap, "seconds_per_request": 10.0}
        config = config.model_copy(update={"pace": config.pace.model_copy(update=pace)})
    store = FakeStore(clock)
    targets = Targets(load_packs(PACKS), store)
    set_up_watches(scenario, store, targets)
    listing_filter = FakeFilter(targets)
    limiter = (SharedLimiter if scenario in ("other", "noon") else MercariRateLimiter)(
        config.storage.limiter_state_path,
        clock,
        seconds_per_request=config.pace.seconds_per_request,
        max_per_day=config.pace.max_requests_per_day,
    )
    if start == NOON and isinstance(limiter, SharedLimiter):
        await limiter.spend(3000)
    market = Market(limiter, clock)
    fill(market, targets, listing_filter, seed, live=is_live(scenario))
    changing = edited(targets) if scenario == "edits" else None
    if changing:
        clock.owner = owner_acts(store, changing)
    telegram, judge = SlowTelegram(clock), SlowJudge(market, clock)
    pipeline = create_pipeline(
        source=market,
        limiter=limiter,
        listing_filter=listing_filter,
        deduper=FakeDeduper(store, config),
        pricing=FakePricing(store, targets, config, clock),
        judge=judge,
        ledger=FakeLedger(config.ai, clock),
        notifier=telegram,
        store=store,
        targets=targets,
        config=config,
        clock=clock,
    )
    plan = pipeline.status().poll_plan
    told: list[int] = []  # notices before midnight
    clock.owner = [(DAY2, lambda: told.append(len(telegram.notices))), *clock.owner]
    with suppress(Done):
        await pipeline.run()
    minutes = dict(Counter(p.day_minutes for p in plan.paces))
    searches = sum(p.searches for p in plan.paces)
    title = (
        f"{len(plan.paces)} watches, {searches} searches, plan {plan.pages_per_day} pages a day, "
        f"watches by minutes between polls {minutes}"
    )
    results = {day: Result(title) for day in DAYS}
    measure(results["first"], market, telegram, judge, start, DAY2)
    measure(results["second"], market, telegram, judge, DAY2, END)
    split = told[0]
    results["first"].notices.update(n.kind.value for n in telegram.notices[:split])
    results["second"].notices.update(n.kind.value for n in telegram.notices[split:])
    if changing:
        measure_edits(results["second"], market, telegram, changing)
    return results


def listed(market: Market, listing_id: str) -> datetime:
    return market._listings[listing_id].listed_at or DAY1


def first_sent(telegram: SlowTelegram) -> dict[str, datetime]:
    return {a.listing_id: at for at, a in reversed(telegram.sent)}


def measure(
    result: Result,
    market: Market,
    telegram: SlowTelegram,
    judge: SlowJudge,
    start: datetime,
    end: datetime,
) -> None:
    today = jst_day(start)
    old_today = 0
    opened: set[str] = set()
    for at, kind, what in market.log:
        if kind == "item":
            kind = "re-read" if what in opened else "new item page"
            if kind == "new item page":
                old_today += jst_day(at) == today and what in market.backlog
            opened.add(what)
        if jst_day(at) == today:
            result.requests[kind] += 1
    times = [at for at, _, _ in market.log]
    read_at: dict[str, datetime] = {}
    for at, kind, what in market.log:
        if kind == "item":
            read_at.setdefault(what, at)
    result.closest = min(
        ((b - a).total_seconds() for a, b in pairwise(times)), default=float("inf")
    )
    polls: dict[str, list[datetime]] = defaultdict(list)
    for at, kind, what in market.log:
        if kind == "search" and start <= at < end and at.astimezone(JST).hour >= 6:
            polls[what].append(at)
    for ats in polls.values():
        result.gaps += [(b - a).total_seconds() / 60 for a, b in pairwise([*ats, end])]
    first = first_sent(telegram)
    # Long enough before the end of the day to be found, read and sent.
    fresh = {
        i for i in market._listings if start <= listed(market, i) < end - timedelta(minutes=45)
    }
    broad = {i for i in fresh if market.broad(i)}
    for name, group in (("ten watches", fresh - broad), ("broad watch", broad)):
        waits = [(read_at[i] - listed(market, i)).total_seconds() / 60 for i in group & opened]
        result.waits.setdefault(name, []).extend(waits)
        result.new[name] += len(group)
        result.reach[name] += len(group & market.reach)
        deals = market.deals & group
        result.totals[f"deals of the {name}"] += len(deals)
        result.totals[f"missed of the {name}"] += len(deals - first.keys())
    due = market.deals & fresh
    for listing_id in due & first.keys():
        at = listed(market, listing_id)
        name = "night" if 2 <= at.astimezone(JST).hour < 6 else "day"
        result.delays[name].append((first[listing_id] - at).total_seconds() / 60)
    sent = [a for at, a in telegram.sent if jst_day(at) == today]
    ids = Counter(a.listing_id for _, a in telegram.sent)
    result.totals.update(
        {
            "deals listed": len(due),
            "missed": len(due - first.keys()),
            "alerts": len(sent),
            "price drops": sum(a.trigger is AlertTrigger.PRICE_DROP for a in sent),
            "late": sum(a.late for a in sent),
            "check yourself": sum(a.decision.classification.unclear for a in sent),
            "alerted twice": sum(n > 1 for n in ids.values()),
            "never opened": len(fresh - opened),
            "of the backlog opened": old_today,
            "backlog alerts": sum(a.listing_id in market.backlog for a in sent),
            "first reads": sum(start <= at < end and s is ReadStage.FIRST for at, s in judge.reads),
            "second reads": sum(
                start <= at < end and s is ReadStage.SECOND for at, s in judge.reads
            ),
        }
    )


def measure_edits(result: Result, market: Market, telegram: SlowTelegram, watch_id: str) -> None:
    spans = {
        "before the edit": (DAY2, EDIT),
        "edited": (EDIT, PAUSE),
        "paused": (PAUSE, RESUME),
        "resumed": (RESUME, DELETE),
        "deleted": (DELETE, END),
    }
    first = first_sent(telegram)
    for name, (start, end) in spans.items():
        mine = {i for i in market.deals if market.watch_of[i] == watch_id}
        deals = {i for i in mine if start <= listed(market, i) < end}
        requests = [
            what
            for at, _, what in market.log
            if start <= at < end and market.watch_of.get(what) == watch_id
        ]
        result.spans[name] = Counter(
            {
                "requests": len(requests),
                "alerts sent": sum(
                    start <= at < end and a.watch_id == watch_id for at, a in telegram.sent
                ),
                "deals listed": len(deals),
                "of them never alerted": len(deals - first.keys()),
            }
        )


def percentile(values: Sequence[float], share: float) -> float:
    ranked = sorted(values)
    return ranked[min(len(ranked) - 1, int(len(ranked) * share))] if ranked else float("nan")


def show(scenario: str, day: str, r: Result) -> str:
    runs = len(SEEDS)
    requests = {k: round(n / runs) for k, n in r.requests.most_common()}
    lines = [
        f"== {scenario}, {day} day: {r.title}",
        f"  requests a day {round(r.requests.total() / runs)}: {requests}",
        f"  closest two requests {r.closest:.1f} s",
    ]
    for name, delays in r.delays.items():
        lines.append(
            f"  listed by {name}: {len(delays)} alerts, minutes from listed to sent: median "
            f"{percentile(delays, 0.5):.1f}, p90 {percentile(delays, 0.9):.1f}, "
            f"max {max(delays, default=0):.1f}"
        )
    lines.append(
        f"  minutes between polls by day: median {percentile(r.gaps, 0.5):.1f}, "
        f"p90 {percentile(r.gaps, 0.9):.1f}, max {max(r.gaps, default=0):.1f}"
    )
    for name, count in r.new.items():
        waits = r.waits[name]
        lines.append(
            f"  {name}: {count / runs:.0f} new a day, {r.reach[name] / runs:.0f} within "
            f"reach, opened {len(waits) / max(r.reach[name], 1):.0%} of these, minutes "
            f"from listed to opened: median {percentile(waits, 0.5):.0f}, "
            f"p90 {percentile(waits, 0.9):.0f}"
        )
    if pages := r.requests["new item page"]:
        cost = (pages + r.requests["photo"]) / pages
        lines.append(f"  requests for each opened listing: {cost:.1f}")
    reads = r.totals["first reads"] / runs
    lines.append(f"  first reads a day {reads:.0f}: ${reads * FIRST_READ_USD:.2f}")
    lines.append(f"  over {runs} days: {dict(r.totals)}")
    lines.append(f"  notices over {runs} days: {dict(r.notices)}")
    lines += [f"  changed watch, {name}: {dict(counts)}" for name, counts in r.spans.items()]
    return "\n".join(lines)


def run(job: tuple[str, int]) -> dict[str, Result]:
    with tempfile.TemporaryDirectory() as folder:
        return asyncio.run(simulate(*job, Path(folder)))


def main() -> None:
    scenarios = sys.argv[1:] or (*SCENARIOS, *MORE_SCENARIOS)
    jobs = [(scenario, seed) for scenario in scenarios for seed in SEEDS]
    results = {(s, day): Result() for s in scenarios for day in DAYS}
    with ProcessPoolExecutor() as pool:
        for (scenario, _), days in zip(jobs, pool.map(run, jobs), strict=True):
            for day, result in days.items():
                results[scenario, day].add(result)
    sys.stdout.write("\n".join(show(*k, r) for k, r in results.items()) + "\n")


if __name__ == "__main__":
    main()
