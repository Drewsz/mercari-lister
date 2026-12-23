"""The core knows no product: what is special about one belongs in packs/. This fails when shared
code, contracts or a package names a product that a pack describes, or uses its special terms."""

import re
from pathlib import Path

import pytest

from contracts.packs import load_packs
from contracts.wiring import FACTORIES

ROOT = Path(__file__).resolve().parents[2]
TERMS = (
    r"consoles?|handhelds?|cartridges?|re-?shell\w*|firmware|nintendo|playstation|game ?boy|"
    r"gamecube|gba|gbc|psp|vita|dsi|ips|cfw"
)
JAPANESE = (
    "ゲーム機|ゲームボーイ|ゲームキューブ|ゲームソフト|ソフトのみ|外装交換|シェル交換"
    "|バックライト|改造"
)
PACKAGES = sorted({*FACTORIES, "ops"})
NOT_CORE = {"CHANGES-watches.md"}  # tells the packages which of their terms must go


def _pattern() -> re.Pattern[str]:
    numbers = {n for p in load_packs(ROOT / "packs").values() for m in p.models
               for n in (m.id, m.model_number)}  # fmt: skip
    names = "|".join(re.escape(n) for n in sorted(numbers, key=len, reverse=True))
    known = rf"(?<![a-z0-9])(?:{TERMS}{'|' + names if names else ''})(?![a-z0-9])"
    return re.compile(f"{known}|{JAPANESE}", re.IGNORECASE)


def _found(folder: Path, *endings: str) -> list[str]:
    pattern = _pattern()
    return [
        f"{path.relative_to(ROOT)}:{number}: {hit[0]}"
        for path in sorted(folder.rglob("*"))
        if path.suffix in endings and path.name not in NOT_CORE and "requests" not in path.parts
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if (hit := pattern.search(line))
    ]


def test_contracts() -> None:
    assert _found(ROOT / "contracts", ".py", ".sql", ".toml", ".md") == []


@pytest.mark.parametrize("folder", ["fakes", "eval"])
def test_shared_code(folder: str) -> None:
    assert _found(ROOT / folder, ".py") == []


@pytest.mark.parametrize("package", PACKAGES)
def test_packages(package: str) -> None:
    assert _found(ROOT / "src" / "dealfinder" / package, ".py") == []


def test_it_catches() -> None:
    pattern = _pattern()
    for bad in ("a game console", "possible reshell", "IPS液晶", "AGS-001", "ゲームボーイ"):
        assert pattern.search(bad), bad
    for good in ("consolidate", "chips", "a shell script"):
        assert not pattern.search(good), good
