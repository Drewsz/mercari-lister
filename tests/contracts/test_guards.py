"""The repo passes the import rules, and the rules catch what they are meant to catch."""

from pathlib import Path

import pytest

from contracts.guards import check_file, check_repo

ROOT = Path(__file__).resolve().parents[2]
JUDGE_CLIENT = "src/dealfinder/judge/client.py"


def messages(root: Path, path: str, code: str) -> list[str]:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(code, encoding="utf-8")
    assert [str(v) for v in check_repo(root)] == [str(v) for v in check_file(file, root)]
    return [v.message for v in check_file(file, root)]


def test_repo_is_clean() -> None:
    assert [str(v) for v in check_repo(ROOT)] == []


@pytest.mark.parametrize(
    "path",
    [
        "src/dealfinder/pricing/rules.py",
        "src/dealfinder/pipeline/__init__.py",
        "src/dealfinder/judge/client.py",
        "src/dealfinder/telegram/bot.py",
        "src/dealfinder/ops/main.py",
        "src/dealfinder/__main__.py",
        "contracts/extra.py",
        "fakes/extra.py",
        "eval/run.py",
    ],
)
@pytest.mark.parametrize(
    "code",
    [
        "import httpx",
        "import requests",
        "from playwright.async_api import async_playwright",
        "import some_new_http_library",
        "import socket",
        "import urllib.request",
        "from urllib import request",
        "import http.client as h",
        "from http import client",
        "import urllib\nurllib.request.urlopen('x')",
        "import asyncio\nasyncio.open_connection('x', 1)",
        "from asyncio import open_connection",
        "async def f(loop): await loop.create_connection(None, 'x', 1)",
        "import os\nos.system('curl x')",
        "import os as o\no.execvp('curl', [])",
        "import ctypes",
        "import importlib\nimportlib.import_module('socket')",
        "__import__('socket')",
        "exec('import socket')",
        "URL = 'https://jp.mercari.com/search'",
        "URL = f'https://static.mercdn.net/{1}.jpg'",
        "from dealfinder.source_mercari.browser import open_page",
    ],
)
def test_reaching_mercari_is_caught(tmp_path: Path, path: str, code: str) -> None:
    if path == "src/dealfinder/ops/main.py" and "dealfinder.source_mercari" in code:
        pytest.skip("ops wires the source in")
    assert messages(tmp_path, path, code)


def test_child_processes_are_for_ops_only(tmp_path: Path) -> None:
    assert messages(tmp_path, "src/dealfinder/store/a.py", "import subprocess")
    assert not messages(tmp_path / "b", "src/dealfinder/ops/a.py", "import subprocess")


def test_source_may_reach_mercari(tmp_path: Path) -> None:
    code = "import socket\nimport httpx\nimport playwright\nURL = 'https://jp.mercari.com/'"
    assert messages(tmp_path, "src/dealfinder/source_mercari/browser.py", code) == []


def test_httpx_in_telegram_transport_only(tmp_path: Path) -> None:
    assert not messages(tmp_path / "a", "src/dealfinder/telegram/transport.py", "import httpx")
    code = "import httpx\nhttpx.get('https://jp.mercari.com/')"
    assert messages(tmp_path / "b", "src/dealfinder/telegram/transport.py", code)


@pytest.mark.parametrize(
    "code",
    [
        "import anthropic",
        "import anthropic as a",
        "from anthropic import AsyncAnthropic",
        "from anthropic.types import Message",
        "def f():\n    import anthropic",
    ],
)
def test_anthropic_outside_the_wrapper_is_caught(tmp_path: Path, code: str) -> None:
    outside = [
        "src/dealfinder/judge/__init__.py",
        "src/dealfinder/judge/prompt.py",
        "src/dealfinder/judge/sub/client.py",
        "src/dealfinder/pipeline/client.py",
        "src/dealfinder/source_mercari/a.py",
        "src/dealfinder/ops/a.py",
        "contracts/a.py",
        "fakes/a.py",
        "eval/a.py",
        "tests/pipeline/test_a.py",
        "tests/test_a.py",
    ]
    for i, path in enumerate(outside):
        found = messages(tmp_path / str(i), path, code)
        assert any("Anthropic SDK" in m for m in found), path
    assert messages(tmp_path / "ok", JUDGE_CLIENT, code) == []


def test_calling_the_claude_api_by_hand_is_caught(tmp_path: Path) -> None:
    code = "import httpx\nhttpx.post('https://api.anthropic.com/v1/messages')"
    assert messages(tmp_path, "src/dealfinder/telegram/transport.py", code)


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("src/dealfinder/pricing/a.py", "from dealfinder.store import create_store"),
        ("src/dealfinder/pricing/a.py", "from ..store import create_store"),
        ("src/dealfinder/pricing/a.py", "import dealfinder.store"),
        ("src/dealfinder/pricing/a.py", "from fakes import make_world"),
        ("contracts/a.py", "import dealfinder.store"),
        ("contracts/a.py", "from fakes import make_world"),
        ("fakes/a.py", "import dealfinder.store"),
    ],
)
def test_dependency_direction(tmp_path: Path, path: str, code: str) -> None:
    assert messages(tmp_path, path, code)


def test_allowed_imports_pass(tmp_path: Path) -> None:
    code = (
        '"""Alerts link to jp.mercari.com; a docstring may say so."""\n'
        "import asyncio\nimport sqlite3\nfrom urllib.parse import urlparse\n"
        "from contracts.models import Alert\nfrom dealfinder.store.rows import x\n"
        "from .rows import y\nfrom . import rows\n"
    )
    assert messages(tmp_path, "src/dealfinder/store/a.py", code) == []


def test_shell_scripts_are_searched(tmp_path: Path) -> None:
    script = tmp_path / "scripts" / "a.sh"
    script.parent.mkdir()
    script.write_text("curl https://jp.mercari.com/\n")
    assert check_repo(tmp_path)
