"""A working fake for every interface. Start with `make_world()`."""

from fakes.ai import FakeJudge, FakeLedger, FakePaidAI, FakeWatchParser
from fakes.clock import FakeClock
from fakes.data import FIXTURES_DIR, fake_config, fake_packs, fake_watches, invented_fixtures
from fakes.logic import FakeDeduper, FakeFilter, FakePricing
from fakes.source import FakeRateLimiter, FakeSource
from fakes.store import FakeStore
from fakes.telegram import FakePipeline, FakeTelegram
from fakes.world import World, make_world

__all__ = [
    "FIXTURES_DIR",
    "FakeClock",
    "FakeDeduper",
    "FakeFilter",
    "FakeJudge",
    "FakeLedger",
    "FakePaidAI",
    "FakePipeline",
    "FakePricing",
    "FakeRateLimiter",
    "FakeSource",
    "FakeStore",
    "FakeTelegram",
    "FakeWatchParser",
    "World",
    "fake_config",
    "fake_packs",
    "fake_watches",
    "invented_fixtures",
    "make_world",
]
