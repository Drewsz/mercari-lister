import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path

import pytest
import pytest_asyncio

from tests.e2e.world import Day, QuickFile


async def _at_once[**P, T](work: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    return work(*args, **kwargs)


@pytest_asyncio.fixture
async def day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Day]:
    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=QuickFile))
    # The fake clock cannot wait for a real thread; it would run on for hours meanwhile.
    monkeypatch.setattr(asyncio, "to_thread", _at_once)
    day = Day(tmp_path)
    yield day
    await day.close()
