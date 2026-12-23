"""At most N Claude calls at once on this machine, over all processes. The key is shared.

Each slot is a lock file next to the ledger. The kernel frees it when its process ends, however it
ends, so there is nothing to clean up. The files stay; they are empty."""

import fcntl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import IO

from contracts.errors import AIUnavailable
from contracts.interfaces import Clock

RETRY_SECONDS = 0.5


class Slots:
    def __init__(self, ledger_path: Path, count: int, clock: Clock) -> None:
        ledger = ledger_path.resolve()  # the same files however the path is written
        self._paths = [ledger.with_name(f"{ledger.name}.slot-{n}.lock") for n in range(count)]
        self._clock = clock

    @asynccontextmanager
    async def one(self) -> AsyncIterator[None]:
        while (held := self._try()) is None:
            await self._clock.sleep(RETRY_SECONDS)
        with held:  # closing the file frees the slot
            yield

    def _try(self) -> IO[bytes] | None:
        for path in self._paths:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                file = path.open("ab")
            except OSError as e:
                raise AIUnavailable(f"call slots: {type(e).__name__}") from None
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                file.close()
            except OSError as e:
                file.close()
                raise AIUnavailable(f"call slots: {type(e).__name__}") from None
            else:
                return file
        return None
