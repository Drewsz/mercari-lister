"""Invented listings, packs and config."""

import tomllib
from functools import cache
from pathlib import Path

from pydantic import HttpUrl

import contracts
from contracts.config import Config, parse_config
from contracts.fixtures import ListingFixture, load_fixtures
from contracts.packs import (
    TRACKED_MODELS,
    Complete,
    Fault,
    Pack,
    PackModel,
    PackSearch,
    Sign,
    Source,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"

_KEYWORDS = {
    "gb-classic": "ゲームボーイ",
    "gbc": "ゲームボーイカラー",
    "gba": "ゲームボーイアドバンス",
    "gba-sp": "SP",
    "gb-micro": "ゲームボーイミクロ",
    "gamecube": "ゲームキューブ",
    "dsi-ll": "DSi LL",
    "vita": "Vita",
    "psp": "PSP",
}


_ALIASES = {
    "dmg-01": ("ゲームボーイ", "初代ゲームボーイ"),
    "cgb-001": ("ゲームボーイカラー",),
    "agb-001": ("ゲームボーイアドバンス",),
    "ags-001": ("ゲームボーイアドバンスSP", "GBA SP"),
    "oxy-001": ("ゲームボーイミクロ",),
    "dol-001": ("ゲームキューブ",),
    "utl-001": ("DSi LL", "DS LL"),
    "pch-1000": ("PS Vita",),
    "psp-n1000": ("PSP go",),
}
_OTHER_NAMES = {
    "gb-classic": ("ゲームボーイカラー", "ゲームボーイアドバンス", "ゲームボーイミクロ"),
    "gba": ("ゲームボーイアドバンスSP", "GBA SP"),
    "dsi-ll": ("3DS LL", "2DS LL"),
}


@cache
def invented_fixtures() -> dict[str, ListingFixture]:
    """The hand-written listings by fixture_id."""
    return {f.fixture_id: f for f in load_fixtures(FIXTURES_DIR)}


def _fake_pack(pack_id: str) -> Pack:
    cites = ("invented",)
    models = [
        PackModel(
            id=m,
            model_number=m.upper(),
            name=f"Test {m.upper()}",
            aliases=_ALIASES.get(m, ()),
            sold_keywords=m.upper(),
            cites=cites,
        )
        for m in TRACKED_MODELS[pack_id]
    ]
    if pack_id == "gb-micro":
        models.append(
            PackModel(
                id="oxy-001-famicom",
                model_number="OXY-S-ZA",
                name="Test Famicom edition",
                aliases=("ファミコンカラー", "ファミコンバージョン"),
                variant_of="oxy-001",
                pricing="own",
                cites=cites,
            )
        )
    if pack_id == "gba-sp":
        models.append(
            PackModel(
                id="ags-101",
                model_number="AGS-101",
                name="Test AGS-101",
                variant_of="ags-001",
                pricing="base",
                flag="Backlit model: import or reshell",
                check_yourself=True,
                cites=cites,
            )
        )
    return Pack(
        format=1,
        id=pack_id,
        name=f"Test pack {pack_id}",
        models=tuple(models),
        searches=(PackSearch(keywords=_KEYWORDS[pack_id], price_min_jpy=500, price_max_jpy=30000),),
        faults=(Fault(sign="cracked shell", where="photo", severity="major", cites=cites),),
        fake_signs=(Sign(sign="no serial on the label", where="photo", cites=cites),),
        reshell_signs=(Sign(sign="mismatched screws", where="photo", cites=cites),),
        other_names=_OTHER_NAMES.get(pack_id, ()),
        complete=Complete(required=("console",), optional=("charger", "box", "manual")),
        sources=(Source(id="invented", url=HttpUrl("https://example.invalid/"), note="invented"),),
    )


@cache
def fake_packs() -> dict[str, Pack]:
    """All nine packs with the real model ids and invented content."""
    return {pack_id: _fake_pack(pack_id) for pack_id in TRACKED_MODELS}


def fake_config(base_dir: Path) -> Config:
    """The example config, placeholders filled, every path inside `base_dir`."""
    example = Path(contracts.__file__).parent / "config.example.toml"
    text = example.read_text(encoding="utf-8").replace("REPLACE_ME", "test-value")
    data = tomllib.loads(text.replace("~/.dealfinder", "shared"))
    data["telegram"]["owner_chat_id"] = 1001
    return parse_config(data, base_dir)
