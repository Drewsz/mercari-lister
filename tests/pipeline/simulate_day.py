"""A full day against an invented market, on the fake clock and the real rate limiter.

    uv run python -m tests.pipeline.simulate_day [normal|busy|tight|sleep|outage]

Two days are run and the second is reported, when the re-read list is full. Listing counts and
latencies are assumptions, stated below; the request arithmetic and the order of work are real.
"""

import asyncio
import random
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from contracts.errors import SourceUnavailable
from contracts.fixtures import to_summary
from contracts.interfaces import RateLimiter
from contracts.models import (
    Alert,
    AlertTrigger,
    FilterResult,
    JudgeResult,
    ListingDetail,
    ListingStatus,
    Photo,
    ReadStage,
    SearchPage,
    SearchQuery,
    Shipping,
)
from contracts.packs import MAX_SEARCHES, Pack, PackSearch
from contracts.ratelimit import MercariRateLimiter
from contracts.rules import JST, jst_day
from dealfinder.pipeline import create_pipeline
from fakes import FakeClock, FakeJudge, FakeSource, FakeTelegram, fake_packs, make_world
from fakes.source import draw
from fakes.world import USUAL

DAY1 = datetime(2026, 12, 20, 15, 0, tzinfo=UTC)  # 00:00 JST
DAY2 = DAY1 + timedelta(days=1)
END = DAY2 + timedelta(days=1)
PAGE_LOAD, PHOTO_LOAD, FIRST_READ, SECOND_READ, SEND = 3.0, 1.0, 8.0, 20.0, 1.0  # seconds
DEALS = 0.10  # share of listings under the line at once
DROPS = 0.03  # share that falls under it 12 h later
HOURS = [2, 1, 0.3, 0.2, 0.2, 0.3, 1, 2, 2, 2, 3, 3, 4, 3, 3, 3, 3, 3, 4, 5, 6, 7, 7, 5]


class Done(BaseException):
    """The simulated days are over."""


class DayClock(FakeClock):
    sleeps: Sequence[tuple[datetime, timedelta]] = ()

    async def sleep(self, seconds: float) -> None:
        if self.now() >= END:
            raise Done
        for at, length in self.sleeps:
            if at <= self.now() < at + timedelta(minutes=30):
                self.jump(length)
        await super().sleep(seconds)


class Market(FakeSource):
    """Each listing shows under one search from the second it is listed."""

    outage: tuple[datetime, datetime] | None = None

    def __init__(self, limiter: RateLimiter, clock: DayClock) -> None:
        super().__init__([], limiter, clock)
        self.clock = clock
        self.by_search: dict[str, list[ListingDetail]] = defaultdict(list)
        self.details: dict[str, ListingDetail] = {}
        self.drops: set[str] = set()
        self.deals: set[str] = set()
        self.log: list[tuple[datetime, str, str]] = []

    async def _load(self, kind: str, what: str, seconds: float) -> None:
        await self._limiter.acquire()
        self.log.append((self.clock.now(), kind, what))
        await self.clock.sleep(seconds)
        if self.outage and self.outage[0] <= self.clock.now() < self.outage[1]:
            raise SourceUnavailable("simulated")

    async def search(self, query: SearchQuery) -> SearchPage:
        sold = query.status is ListingStatus.SOLD
        await self._load("sold page" if sold else "search", query.keywords, PAGE_LOAD)
        now, first = self.clock.now(), (query.page - 1) * self.PAGE_SIZE
        found = [x for x in self.by_search[query.keywords] if x.listed_at and x.listed_at <= now]
        shown = [to_summary(x) for x in found[::-1][first : first + self.PAGE_SIZE]]
        if sold:
            usual, _ = USUAL.get(query.keywords.lower(), (9000, 3000))
            shown = [
                summary.model_copy(update={"observed_at": now})
                for i in range(20)
                for summary in [to_summary(sold_listing(query.keywords, i, usual, now))]
            ]
        return SearchPage(
            query=query,
            fetched_at=now,
            listings=tuple(shown),
            has_more=len(found) > first + self.PAGE_SIZE,
        )

    async def fetch_detail(self, listing_id: str) -> ListingDetail | None:
        await self._load("item", listing_id, PAGE_LOAD)
        now, listing = self.clock.now(), self.details[listing_id]
        price, since = listing.price_jpy, listing.listed_at or now
        if listing_id in self.drops and now - since > timedelta(hours=12):
            price //= 2
        return listing.model_copy(update={"observed_at": now, "price_jpy": price})

    async def fetch_photo(self, url: str) -> Photo | None:
        await self._load("photo", url, PHOTO_LOAD)
        return Photo(url=url, media_type="image/png", content=draw(url))


class SlowJudge(FakeJudge):
    async def judge(
        self,
        listing: ListingDetail,
        filter_result: FilterResult,
        photos: Sequence[Photo],
        stage: ReadStage,
    ) -> JudgeResult:
        await self._clock.sleep(FIRST_READ if stage is ReadStage.FIRST else SECOND_READ)
        return await super().judge(listing, filter_result, photos, stage)


class SlowTelegram(FakeTelegram):
    def __init__(self, clock: DayClock) -> None:
        super().__init__()
        self.clock = clock
        self.sent: list[tuple[datetime, Alert]] = []

    async def send_alert(self, alert: Alert, photo: Photo | None) -> int:
        await self.clock.sleep(SEND)
        self.sent.append((self.clock.now(), alert))
        return await super().send_alert(alert, photo)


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
        shipping=Shipping.SELLER_PAYS,
        thumbnail_url=urls[0],
        seller_hash=f"{abs(hash(number)):032x}"[-32:],
        listed_at=at,
        observed_at=at,
        description="動作確認済みです",
        photo_urls=urls,
    )


def sold_listing(model: str, i: int, usual: int, now: datetime) -> ListingDetail:
    number = f"s{model.replace('-', '')}{now:%d}{i}"
    return make_listing(number, f"{model} 本体", usual - 100 + 10 * i, now, 1, ListingStatus.SOLD)


def twelve_searches() -> dict[str, Pack]:
    packs = {}
    for pack in fake_packs().values():
        names = [m.model_number for m in pack.models if m.variant_of is None]
        searches = tuple(
            PackSearch(keywords=f"{pack.id} {names[i % len(names)]}", price_min_jpy=500,
                       price_max_jpy=40000)
            for i in range(MAX_SEARCHES[pack.id])
        )  # fmt: skip
        packs[pack.id] = pack.model_copy(update={"searches": searches})
    return packs


def fill(market: Market, packs: dict[str, Pack], per_day: int) -> None:
    rng = random.Random(7)  # noqa: S311 - invented listings, not a secret
    searches = [s for p in packs.values() for s in p.searches]
    for day in (DAY1, DAY2):
        for n in range(per_day * 3):  # two in three are dropped by title, for free
            search = rng.choice(searches)
            model = search.keywords.split()[1]
            usual, _ = USUAL.get(model.lower(), (9000, 3000))
            hour = rng.choices(range(24), HOURS)[0]
            at = day + timedelta(hours=hour, seconds=rng.uniform(0, 3600))
            number = f"m{day:%d}{n:06d}"
            deal = rng.random() < DEALS
            title = f"{model} {'箱のみ' if n % 3 else '本体'} {number}"
            x = make_listing(
                number, title, usual * (55 if deal else 105) // 100, at, rng.randint(2, 10),
                ListingStatus.ON_SALE,
            )  # fmt: skip
            market.by_search[search.keywords].append(x)
            market.details[number] = x
            if deal and n % 3 == 0:
                market.deals.add(number)
            if not deal and rng.random() < DROPS:
                market.drops.add(number)
    for listings in market.by_search.values():
        listings.sort(key=lambda x: x.listed_at or DAY1)


def percentile(values: Sequence[float], share: float) -> float:
    ranked = sorted(values)
    return ranked[min(len(ranked) - 1, int(len(ranked) * share))] if ranked else float("nan")


async def simulate(scenario: str, folder: Path) -> list[str]:
    w = make_world(folder)
    clock = DayClock(DAY1)
    if scenario == "sleep":
        clock.sleeps = [(DAY2 + timedelta(hours=1), timedelta(hours=7))]
    cap = 4500 if scenario == "tight" else w.config.pace.max_requests_per_day
    pace = w.config.pace.model_copy(update={"max_requests_per_day": cap})
    config = w.config.model_copy(update={"pace": pace})
    limiter = MercariRateLimiter(
        config.storage.limiter_state_path, clock, seconds_per_request=5.0, max_per_day=cap
    )
    packs = twelve_searches()
    market = Market(limiter, clock)
    fill(market, packs, 600 if scenario == "busy" else 300)
    if scenario == "outage":
        market.outage = (DAY2 + timedelta(hours=14), DAY2 + timedelta(hours=16))
    telegram, judge = SlowTelegram(clock), SlowJudge([], clock)
    for part in (w.store, w.pricing, w.ledger):
        part._clock = clock
    pipeline = create_pipeline(
        source=market, limiter=limiter, listing_filter=w.listing_filter, deduper=w.deduper,
        pricing=w.pricing, judge=judge, ledger=w.ledger, notifier=telegram, store=w.store,
        packs=packs, config=config, clock=clock,
    )  # fmt: skip
    with suppress(Done):
        await pipeline.run()
    return report(scenario, market, telegram, judge, cap)


def report(
    scenario: str, market: Market, telegram: SlowTelegram, judge: FakeJudge, cap: int
) -> list[str]:
    today = jst_day(DAY2)
    opened: set[str] = set()
    counts: Counter[str] = Counter()
    seen: dict[str, datetime] = {}
    gaps: dict[bool, list[float]] = {True: [], False: []}  # by night
    fastest = min(
        (b[0] - a[0]).total_seconds() for a, b in zip(market.log, market.log[1:], strict=False)
    )
    for at, kind, what in market.log:
        if kind == "item":
            kind = "re-read" if what in opened else "new item page"
            opened.add(what)
        if jst_day(at) == today:
            counts[kind] += 1
            if kind == "search":
                night = 2 <= at.astimezone(JST).hour < 6
                if what in seen:
                    gaps[night].append((at - seen[what]).total_seconds() / 60)
        if kind == "search":
            seen[what] = at
    lines = [f"== {scenario}: {sum(counts.values())} requests, cap {cap}"]
    lines += [f"  {kind:14} {n:5}" for kind, n in counts.most_common()]
    lines.append(f"  closest two requests: {fastest:.1f} s")
    for night, values in gaps.items():
        name = "night" if night else "day"
        lines.append(
            f"  minutes between searches, {name}: median {percentile(values, 0.5):.1f}, "
            f"p95 {percentile(values, 0.95):.1f}, max {max(values, default=0):.1f}"
        )
    sent = [(at, a) for at, a in telegram.sent if jst_day(at) == today]
    for name, hours in (("day", range(6, 26)), ("night", range(2, 6))):
        delays = [
            (at - a.event_at).total_seconds() / 60
            for at, a in sent
            if a.trigger is AlertTrigger.NEW_LISTING
            and a.event_at.astimezone(JST).hour in {h % 24 for h in hours}
        ]
        within = sum(d <= 7 for d in delays)
        lines.append(
            f"  listed by {name}: {len(delays)} alerts, delay in minutes: median "
            f"{percentile(delays, 0.5):.1f}, p90 {percentile(delays, 0.9):.1f}, "
            f"max {max(delays, default=0):.1f}; within 7 min {within}/{len(delays)}"
        )
    late = sum(a.late for _, a in sent)
    drops = sum(a.trigger is AlertTrigger.PRICE_DROP for _, a in sent)
    ids = [a.alert_id for _, a in telegram.sent]
    expected = {
        x.listing_id
        for x in market.details.values()
        if x.listing_id in market.deals
        and x.listed_at
        and x.listed_at < END - timedelta(minutes=15)
    }
    missed = expected - {a.listing_id for _, a in telegram.sent}
    lines.append(f"  price-drop alerts {drops}, late {late}, repeats {len(ids) - len(set(ids))}")
    lines.append(f"  deals listed on both days {len(expected)}, never alerted {len(missed)}")
    reads = Counter(stage for _, stage, _ in judge.calls)
    lines.append(f"  AI reads over both days: {dict(reads)}")
    lines.append(f"  notices over both days: {[n.kind.value for n in telegram.notices]}")
    return lines


def main() -> None:
    for scenario in sys.argv[1:] or ["normal"]:
        with tempfile.TemporaryDirectory() as folder:
            lines = asyncio.run(simulate(scenario, Path(folder)))
        sys.stdout.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
