"""Blocks the network for every test, with an audit hook: it sees sockets opened by any library
and cannot be removed once installed."""

import sys
from collections.abc import Iterator

import pytest


class NetworkBlocked(BaseException):
    """BaseException, so that code under test cannot swallow it with `except Exception`."""


_NETWORK = {
    "socket.connect",
    "socket.sendto",
    "socket.sendmsg",
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "socket.gethostbyaddr",
    "socket.getnameinfo",
}
_PROCESS = {"subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.spawn"}
_state = {"active": False, "subprocess": False}


def _hook(event: str, args: tuple[object, ...]) -> None:
    if not _state["active"]:
        return
    if event in _NETWORK:
        address = args[1] if event in ("socket.connect", "socket.sendto") else None
        if isinstance(address, str | bytes):  # a Unix socket: stays on this machine
            return
        raise NetworkBlocked(f"tests may not use the network: {event} {args[1:]}")
    if event in _PROCESS and not _state["subprocess"]:
        raise NetworkBlocked("starting a process needs @pytest.mark.allow_subprocess")


sys.addaudithook(_hook)


def pytest_configure() -> None:
    _state["active"] = True  # from here on, collection included


def pytest_unconfigure() -> None:
    _state["active"] = False


@pytest.fixture(autouse=True)
def _subprocess_permission(request: pytest.FixtureRequest) -> Iterator[None]:
    _state["subprocess"] = request.node.get_closest_marker("allow_subprocess") is not None
    yield
    _state["subprocess"] = False
