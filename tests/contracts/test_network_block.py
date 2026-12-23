import socket
import subprocess
import sys

import httpx
import pytest


def _is_block(error: BaseException) -> bool:
    return type(error).__name__ == "NetworkBlocked"


@pytest.mark.parametrize("host", ["192.0.2.1", "127.0.0.1"])
def test_sockets_are_blocked(host: str) -> None:
    with socket.socket() as s, pytest.raises(BaseException, match="may not use") as e:
        s.connect((host, 80))
    assert _is_block(e.value)


def test_name_lookup_is_blocked() -> None:
    with pytest.raises(BaseException, match="may not use") as e:
        socket.getaddrinfo("example.invalid", 443)
    assert _is_block(e.value)


async def test_http_libraries_are_blocked() -> None:
    with pytest.raises(BaseException, match="may not use") as e:
        async with httpx.AsyncClient() as client:
            await client.get("https://example.invalid/")
    assert _is_block(e.value)


def test_processes_need_the_marker() -> None:
    with pytest.raises(BaseException, match="allow_subprocess") as e:
        subprocess.run([sys.executable, "-c", ""], check=True)
    assert _is_block(e.value)


@pytest.mark.allow_subprocess
def test_marker_allows_processes() -> None:
    subprocess.run([sys.executable, "-c", ""], check=True)
