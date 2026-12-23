"""This repo is public: nothing private may be in a file that could be committed."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
IGNORED = {
    ".git", ".venv", "data", "logs", "labels", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".hypothesis",
}  # fmt: skip
PLAN = ROOT / "docs" / "plan.md"  # gitignored
TOKENS = {
    "Claude key": r"sk-ant-[A-Za-z0-9_-]{8,}",
    "Telegram bot token": r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    "AWS key id": r"\b(AKIA|ASIA)[A-Z0-9]{16}\b",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
}


def public_texts() -> dict[str, str]:
    texts = {}
    for path in ROOT.rglob("*"):
        relative = path.relative_to(ROOT)
        private = (
            IGNORED & set(relative.parts)
            or relative.is_relative_to("fixtures/real")
            or path == PLAN
            or path.name.startswith((".env", "config.local."))
        )
        if not private and path.is_file():
            texts[str(relative)] = path.read_text(encoding="utf-8", errors="ignore")
    return texts


def test_no_credentials() -> None:
    texts = public_texts()
    assert "contracts/models.py" in texts
    found = [(f, what) for f, t in texts.items() for what, p in TOKENS.items() if re.search(p, t)]
    assert found == []


@pytest.mark.skipif(not PLAN.is_file(), reason="the plan is not in the public repo")
def test_no_private_values_from_the_plan() -> None:
    """Reads the private values from the local plan, so that they need not be written here."""
    plan = PLAN.read_text(encoding="utf-8")
    patterns = {
        "chat id": r"Chat ID: `(\d+)`",
        "user name": r"username `([^`]+)`",
        "secret name": r"secret `([^`]+)`",
        "other project": r"\*\*Claude key\*\* \((\w+) ",
    }
    texts = public_texts()
    for what, pattern in patterns.items():
        match = re.search(pattern, plan)
        assert match, f"the plan's wording for the {what} has changed; update this test"
        leaks = [f for f, t in texts.items() if match[1].lower() in t.lower()]
        assert leaks == [], f"{what} found in {leaks}"  # names the files, not the value
