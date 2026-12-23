"""Invented listings, packs, watches and config. The content is in samples.json and fixtures/."""

import json
import tomllib
from functools import cache
from pathlib import Path
from typing import Any

import contracts
from contracts.config import Config, parse_config
from contracts.fixtures import ListingFixture, load_fixtures
from contracts.models import WatchSpec
from contracts.packs import Pack

HERE = Path(__file__).parent
FIXTURES_DIR = HERE / "fixtures"


@cache
def invented_fixtures() -> dict[str, ListingFixture]:
    """The hand-written listings by fixture_id."""
    return {f.fixture_id: f for f in load_fixtures(FIXTURES_DIR)}


@cache
def _samples() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((HERE / "samples.json").read_text(encoding="utf-8"))
    return data


@cache
def fake_packs() -> dict[str, Pack]:
    """Invented packs for several kinds of product, some with the ids of real packs."""
    return {p["id"]: Pack.model_validate(p) for p in _samples()["packs"]}


@cache
def fake_watches() -> dict[str, WatchSpec]:
    """Group -> the watch its fixtures belong to: one for each fake pack, and some without."""
    return {k: WatchSpec.model_validate(v) for k, v in _samples()["watches"].items()}


@cache
def usual_prices() -> dict[str, tuple[int, int]]:
    """Model -> (normal, junk) in yen, chosen so that the fixtures' notes hold."""
    return {k: (v[0], v[1]) for k, v in _samples()["usual"].items()}


def fake_config(base_dir: Path) -> Config:
    """The example config, placeholders filled, every path inside `base_dir`."""
    example = Path(contracts.__file__).parent / "config.example.toml"
    text = example.read_text(encoding="utf-8").replace("REPLACE_ME", "test-value")
    data = tomllib.loads(text.replace("~/.dealfinder", "shared"))
    data["telegram"]["owner_chat_id"] = 1001
    return parse_config(data, base_dir)
