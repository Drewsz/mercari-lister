"""Packs, config, fixtures, labels, SQL, verdict schema."""

import json
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from contracts import validate
from contracts.config import load_config
from contracts.errors import ConfigError, PackError
from contracts.fixtures import load_labels
from contracts.models import JudgeVerdict, ListingSummary, Model, WatchSpec
from contracts.packs import load_pack, load_packs
from contracts.verdict import strict_schema
from fakes import fake_packs, invented_fixtures

CONTRACTS = Path(validate.__file__).parent


def write_pack(root: Path, **change: Any) -> Path:
    data = json.loads(fake_packs()["headphones"].model_dump_json()) | change
    (root / "packs").mkdir(parents=True, exist_ok=True)
    path = root / "packs" / "headphones.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def write_cases(root: Path, *, wrong: bool = False) -> None:
    lines = []
    for i in range(30):
        box = i < 10
        expect = {"drop_reason": "skip_word"} if box != wrong else {"model_id": "wh-1000xm4"}
        title = "WH-1000XM4 箱のみ" if box else "WH-1000XM4 本体"
        lines.append({"case_id": f"c-{i}", "title": title, "price_jpy": 3000, "expect": expect})
    path = root / "packs" / "headphones.cases.jsonl"
    path.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")


def test_nothing_there_is_fine(tmp_path: Path) -> None:
    assert validate.validate(tmp_path, [])[0] == []
    (tmp_path / "packs").mkdir()
    assert validate.validate(tmp_path, [])[0] == []
    assert load_packs(tmp_path / "packs") == {}


def test_good_pack(tmp_path: Path) -> None:
    write_pack(tmp_path)
    assert validate.validate(tmp_path, [])[0]  # the cases file is missing
    write_cases(tmp_path)
    assert validate.validate(tmp_path, ["headphones"])[0] == []
    assert validate.validate(tmp_path, ["psp"])[0]


def test_cases_are_run(tmp_path: Path) -> None:
    write_pack(tmp_path)
    write_cases(tmp_path, wrong=True)
    problems, _ = validate.validate(tmp_path, [])
    assert "30 problem(s)" in problems[0]


@pytest.mark.parametrize(
    "change",
    [
        {"id": "unknown"},
        {"models": []},
        {"sources": []},
        {"surprise": 1},
        {"format": 1},
        {"id": "w1"},
        {"rules": {"percent_of_usual": 90}},
        {"faults": []},
        {"faults": [{"sign": "x", "where": "photo", "severity": "major", "cites": []}]},
        {"searches": [{"keywords": "x", "price_min_jpy": 5, "price_max_jpy": 5}]},
        {"searches": [{"keywords": "x", "price_min_jpy": 1, "price_max_jpy": 5}] * 4},
        {"faults": [{"sign": "x", "where": "photo", "severity": "major", "cites": ["nope"]}]},
    ],
)
def test_bad_packs(tmp_path: Path, change: dict[str, Any]) -> None:
    with pytest.raises(PackError):
        load_pack(write_pack(tmp_path, **change))


def test_repeated_yaml_key(tmp_path: Path) -> None:
    path = write_pack(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + "\nname: again\n", encoding="utf-8")
    with pytest.raises(PackError, match="repeated key"):
        load_pack(path)


def test_readme_pack_example_is_valid(tmp_path: Path) -> None:
    text = (CONTRACTS / "README.md").read_text(encoding="utf-8")
    example = text.split("```yaml\n")[1].split("```")[0]
    path = tmp_path / "headphones.yaml"
    path.write_text(example, encoding="utf-8")
    pack = load_pack(path)
    assert pack.price_model("wh-1000xm4-import") == "wh-1000xm4"
    assert pack.price_model("wh-1000xm4-gold") == "wh-1000xm4-gold"


def test_config_example(tmp_path: Path) -> None:
    example = CONTRACTS / "config.example.toml"
    with pytest.raises(ConfigError, match=r"telegram\.owner_chat_id"):
        load_config(example)
    config = load_config(example, allow_placeholders=True)
    assert (config.pace.day_poll_minutes, config.deal.max_percent_of_usual) == (15, 70)
    assert config.storage.db_path == CONTRACTS / "data" / "dealfinder.sqlite3"
    assert "~" not in str(config.storage.ledger_path)
    for old, new in [("= 5.0 ", "= 1.0 "), ('"2.00"     #', '"3.00"     #')]:
        broken = tmp_path / "c.toml"
        text = example.read_text(encoding="utf-8")
        assert old in text
        broken.write_text(text.replace(old, new), encoding="utf-8")
        with pytest.raises(ConfigError):
            load_config(broken, allow_placeholders=True)


def test_config_errors_do_not_show_values(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text('[telegram]\nowner_chat_id = "private-value"\n')
    with pytest.raises(ConfigError) as e:
        load_config(path)
    assert "private-value" not in str(e.value)


def test_invented_fixtures() -> None:
    fixtures = invented_fixtures().values()
    assert len(fixtures) == 25
    kinds = {f.expect.bad_kind for f in fixtures if f.expect}
    assert kinds >= {"junk", "box_only", "parts", "accessory", "fake", "modded"}
    assert all(".invalid/" in u for f in fixtures for u in (f.listing.url, *f.listing.photo_urls))


def test_labels(tmp_path: Path) -> None:
    path = tmp_path / "psp-a.jsonl"
    line = '{"fixture_id": "m1", "label": "must_not_pass", "bad_kind": "junk"}\n'
    path.write_text(line)
    assert len(load_labels(path)) == 1
    for bad in (line * 2, '{"fixture_id": "m1", "label": "good", "bad_kind": "junk"}'):
        path.write_text(bad)
        with pytest.raises(PackError):
            load_labels(path)


@pytest.mark.parametrize(("name", "version"), [("schema.sql", 3), ("ledger.sql", 1)])
def test_sql_loads(name: str, version: int) -> None:
    with sqlite3.connect(":memory:") as db:
        db.executescript((CONTRACTS / name).read_text(encoding="utf-8"))
        assert db.execute("PRAGMA user_version").fetchone() == (version,)


@pytest.mark.parametrize("model", [JudgeVerdict, WatchSpec])
def test_schemas_suit_structured_output(model: type[Model]) -> None:
    """Every object closed, every field required, no keyword that structured output refuses."""
    refused = {"minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum", "default"}

    def walk(node: object) -> None:
        if isinstance(node, dict):
            assert not refused & node.keys()
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    schema = strict_schema(model)
    walk(schema)
    assert set(schema["properties"]) == set(model.model_fields)


def test_times_must_have_a_zone_and_become_utc() -> None:
    data = {"listing_id": "m1", "url": "x", "title": "x", "price_jpy": 1, "status": "sold"}
    data["sale_format"] = "fixed_price"
    with pytest.raises(ValidationError):
        ListingSummary.model_validate(data | {"observed_at": "2026-12-20T12:00:00"})
    got = ListingSummary.model_validate(data | {"observed_at": "2026-12-20T21:00:00+09:00"})
    assert got.observed_at.isoformat() == "2026-12-20T12:00:00+00:00"


def test_example_toml_parses() -> None:
    tomllib.loads((CONTRACTS / "config.example.toml").read_text(encoding="utf-8"))
