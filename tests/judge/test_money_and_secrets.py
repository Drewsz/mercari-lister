"""The caps are hard stops, and nothing secret reaches an error or a log."""

import asyncio
import json
import logging
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path

import anthropic
import httpx2
import pytest
from pydantic import SecretStr

from contracts.errors import AIBadResponse, AIError, AIUnavailable, BudgetExceeded
from contracts.models import AIRequest, AIUsage, SpendScope
from dealfinder.judge.client import ClaudeClient
from dealfinder.judge.ledger import SqliteLedger
from dealfinder.judge.slots import Slots
from fakes import make_world

KEY = "INVENTED-TEST-KEY"
SELLER = "SELLERTEXT"
SYSTEM = "SYSTEMPROMPT"
MODEL = "claude-haiku-5-5"
Handler = Callable[[httpx2.Request], httpx2.Response]


def answer(text: str = "{}", stop: str = "end_turn") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 100},
        },
    )


def error(status: int, **headers: str) -> httpx2.Response:
    body = {"type": "error", "error": {"type": "api_error", "message": f"{SELLER} {SYSTEM}"}}
    return httpx2.Response(status, json=body, headers=headers)


def request() -> AIRequest:
    return AIRequest(
        purpose="first_read",
        ai_model=MODEL,
        system=SYSTEM,
        untrusted_text=SELLER,
        json_schema={"type": "object"},
        max_output_tokens=4000,
    )


class Setup:
    def __init__(self, tmp_path: Path, handler: Handler) -> None:
        w = make_world(tmp_path)
        self.clock = w.clock
        self.sent = 0

        def count(r: httpx2.Request) -> httpx2.Response:
            self.sent += 1
            return handler(r)

        self.ledger = SqliteLedger(w.config.storage.ledger_path, w.config.ai, w.clock)
        self.client = ClaudeClient(
            SecretStr(KEY),
            w.config.storage,
            self.ledger,
            SpendScope.RUNNING,
            w.config.ai,
            w.clock,
            anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(count)),
        )

    @property
    def spent(self) -> int:
        return self.ledger.totals().running_today_micro_usd


async def test_success_is_settled_and_a_full_cap_sends_nothing(tmp_path: Path) -> None:
    s = Setup(tmp_path, lambda _: answer())
    assert (await s.client.complete(request())).cost_micro_usd == 150
    assert s.spent == 150
    s.ledger.reserve(SpendScope.RUNNING, "x", MODEL, 2_000_000 - 150)
    with pytest.raises(BudgetExceeded):
        await s.client.complete(request())
    assert s.sent == 1


async def test_timeout_and_5xx_keep_the_reservation_without_a_retry(tmp_path: Path) -> None:
    def timeout(r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=r)

    handlers: list[Handler] = [timeout, lambda _: error(500)]
    for number, handler in enumerate(handlers):
        (tmp_path / str(number)).mkdir()
        s = Setup(tmp_path / str(number), handler)
        with pytest.raises(AIUnavailable):
            await s.client.complete(request())
        assert s.sent == 1
        assert s.spent > 2000  # the worst case, output included


async def test_429_backs_off_and_costs_nothing(tmp_path: Path) -> None:
    replies = [error(429, **{"retry-after": "7"}), error(429), answer()]
    s = Setup(tmp_path, lambda _: replies.pop(0))
    await s.client.complete(request())
    assert s.clock.slept == [7.0, 20.0]
    assert s.spent == 150


async def test_unusable_answers_are_still_paid_for(tmp_path: Path) -> None:
    replies = [answer(stop="refusal"), answer("not json")]
    s = Setup(tmp_path, lambda _: replies.pop(0))
    for _ in range(2):
        with pytest.raises(AIBadResponse):
            await s.client.complete(request())
    assert s.spent == 300


async def test_at_most_two_calls_at_once_over_separate_clients(tmp_path: Path) -> None:
    clients = [Setup(tmp_path, lambda _: answer()).client for _ in range(3)]
    running = most = 0

    async def slow(*_: object) -> object:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.wait([asyncio.ensure_future(asyncio.to_thread(lambda: None))])
        running -= 1
        return anthropic.types.Message.model_validate(json.loads(answer().content))

    for client in clients:
        client._send = slow  # type: ignore[assignment, method-assign]
    await asyncio.gather(*(c.complete(request()) for c in clients * 3))
    assert most == 2


async def test_errors_and_logs_hold_no_key_prompt_or_listing_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(r: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadError(f"{KEY} {SELLER}", request=r)

    caplog.set_level(logging.DEBUG)
    handlers: list[Handler] = [
        lambda _: error(400),
        lambda _: error(401),
        lambda _: error(500),
        lambda _: answer(SELLER),
        broken,
    ]
    said = ""
    for number, handler in enumerate(handlers):
        (tmp_path / str(number)).mkdir()
        s = Setup(tmp_path / str(number), handler)
        with pytest.raises(AIError) as caught:
            await s.client.complete(request())
        assert caught.value.__context__ is None
        said += "".join(traceback.format_exception(caught.value)) + repr(vars(s.client))
    for secret in (KEY, SELLER, SYSTEM):
        assert secret not in said + caplog.text


HOLDER = """
import asyncio, sys
from pathlib import Path
from contracts.clock import SystemClock
from dealfinder.judge.slots import Slots
async def main():
    slots = Slots(Path(sys.argv[1]), 2, SystemClock())
    async with slots.one(), slots.one():
        print("held", flush=True)
        sys.stdin.read()
asyncio.run(main())
"""


@pytest.mark.allow_subprocess
async def test_slots_hold_across_processes_and_a_kill_frees_them(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite3"
    child = subprocess.Popen(  # noqa: ASYNC220 - nothing else runs meanwhile
        [sys.executable, "-c", HOLDER, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    assert child.stdout is not None
    assert child.stdout.readline() == b"held\n"
    slots = Slots(path, 2, make_world(tmp_path).clock)
    assert slots._try() is None
    child.kill()
    child.communicate()
    async with slots.one(), slots.one():
        assert slots._try() is None


CHILD = """
import sys
from pathlib import Path
from contracts.errors import BudgetExceeded
from contracts.models import SpendScope
from dealfinder.judge.ledger import SqliteLedger
from fakes import make_world
w = make_world(Path(sys.argv[1]))
ledger = SqliteLedger(Path(sys.argv[1]) / "shared.sqlite3", w.config.ai, w.clock)
for _ in range(40):
    try:
        ledger.reserve(SpendScope.RUNNING, "x", "m", 30_000)
    except BudgetExceeded:
        pass
"""


@pytest.mark.allow_subprocess
def test_cap_holds_across_processes_that_never_settle(tmp_path: Path) -> None:
    children = [subprocess.Popen([sys.executable, "-c", CHILD, str(tmp_path)]) for _ in range(4)]
    assert [c.wait(60) for c in children] == [0, 0, 0, 0]
    w = make_world(tmp_path)
    ledger = SqliteLedger(tmp_path / "shared.sqlite3", w.config.ai, w.clock)  # after a restart
    assert ledger.totals().running_today_micro_usd == 66 * 30_000  # 67 would pass $2
    entry = ledger.entries(w.clock.now())[0].entry_id
    ledger.settle(entry, AIUsage(input_tokens=1, output_tokens=1), 1)
    with pytest.raises(ValueError, match="settled"):
        ledger.settle(entry, AIUsage(input_tokens=1, output_tokens=1), 1)
