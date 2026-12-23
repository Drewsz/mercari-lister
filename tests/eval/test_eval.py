"""Few tests, for what would cost money, spoil the held-out set or flatter the result."""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from contracts.config import ENV_ANTHROPIC_KEY, ENV_CONFIG_PATH, load_config
from contracts.errors import BudgetExceeded
from contracts.fixtures import BadKind, FixtureOrigin, LabelKind, ListingFixture
from contracts.interfaces import SpendLedger
from contracts.models import (
    AIRequest,
    AIResponse,
    AIUsage,
    Classification,
    ListingStatus,
    SpendScope,
)
from eval import wiring
from eval.__main__ import demo_outcomes, main
from eval.evaluate import Evaluator, Outcome, Parts
from eval.labels import Truth
from eval.record import HELDOUT_MICRO_USD, KeepForHeldout
from eval.report import FAIL, NOT_ENOUGH, PASS, Context, leak_rule, pass_rule, render
from eval.split import Side, extend_split
from eval.stats import interval, upper_bound
from fakes import FakeClock, fake_packs, invented_fixtures, make_world
from fakes.source import draw

BAD, GOOD = LabelKind.MUST_NOT_PASS, LabelKind.GOOD


class ScriptedAI:
    """Answers with the invented verdicts, through the real ledger."""

    def __init__(self, ledger: SpendLedger) -> None:
        self.ledger = ledger
        self.calls: list[AIRequest] = []

    async def complete(self, request: AIRequest) -> AIResponse:
        self.calls.append(request)
        entry = self.ledger.reserve(SpendScope.BUILD, "eval", request.ai_model, 900)
        usage = AIUsage(input_tokens=1, output_tokens=1)
        self.ledger.settle(entry, usage, 900)
        found = next(
            f for f in invented_fixtures().values() if f.listing.listing_id == request.listing_id
        )
        assert found.expect is not None
        assert found.expect.verdict is not None
        return AIResponse(
            data=found.expect.verdict.model_dump(mode="json"),
            ai_model=request.ai_model,
            usage=usage,
            cost_micro_usd=900,
        )


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo with the invented listings as if recorded and labelled, every label agreed."""
    example = Path(wiring.__file__).parents[1] / "contracts" / "config.example.toml"
    config = tmp_path / "config.local.toml"
    config.write_text(example.read_text(encoding="utf-8").replace("~/", ""), encoding="utf-8")
    monkeypatch.setenv(ENV_CONFIG_PATH, str(config))
    monkeypatch.setenv(ENV_ANTHROPIC_KEY, "not-a-key")
    monkeypatch.setattr(wiring, "packs_for", lambda config, fixtures: fake_packs())
    (tmp_path / "labels").mkdir()
    for f in invented_fixtures().values():
        if f.group not in fake_packs():
            continue
        assert f.expect is not None
        folder = tmp_path / "fixtures" / "real" / f.group
        folder.mkdir(parents=True, exist_ok=True)
        photos = []
        for i, p in enumerate(f.photos):
            name = f"{f.fixture_id}-{i}.png"
            (folder / name).write_bytes(draw(p.url))
            photos.append(p.model_copy(update={"file": name}))
        update = {"origin": FixtureOrigin.RECORDED, "expect": None, "photos": tuple(photos)}
        text = f.model_copy(update=update).model_dump_json()
        (folder / f"{f.fixture_id}.json").write_text(text, encoding="utf-8")
        label = {
            "fixture_id": f.fixture_id,
            "label": f.expect.label,
            "bad_kind": f.expect.bad_kind,
        }
        for side in "ab":
            with (tmp_path / "labels" / f"{f.group}-{side}.jsonl").open("a") as file:
                file.write(json.dumps(label) + "\n")
    return tmp_path


@pytest.fixture
def run(root: Path) -> Callable[..., int]:
    clock = FakeClock()
    return lambda *argv: main(argv, root, clock)


def test_paid_only_when_told_and_never_twice(
    run: Callable[..., int],
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clients: list[ScriptedAI] = []

    def client(key: object, ledger: SpendLedger, config: object, clock: object) -> ScriptedAI:
        clients.append(ScriptedAI(ledger))
        return clients[-1]

    monkeypatch.setattr(wiring, "paid_ai", client)
    assert run("split") == 0
    assert run("judge") == 0
    assert "nothing was bought" in capsys.readouterr().out
    assert run("judge", "--spend-up-to", "0.0001") == 1  # the estimate is above the limit
    assert clients == []
    assert run("judge", "--spend-up-to", "5") == 0
    bought = len(clients[0].calls)
    assert bought > 0
    capsys.readouterr()
    assert run("report") == 0
    text = capsys.readouterr().out
    assert "Not judged yet: 0" in text
    assert run("judge", "--spend-up-to", "5") == 0
    assert len(clients) == 1  # nothing was missing, so no client was even made
    for f in invented_fixtures().values():  # a report names no listing
        assert f.fixture_id not in text
        assert f.listing.listing_id not in text


def test_tuning_cannot_eat_into_the_heldout_money(
    run: Callable[..., int], root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[ScriptedAI] = []

    def client(key: object, ledger: SpendLedger, config: object, clock: object) -> ScriptedAI:
        clients.append(ScriptedAI(ledger))
        return clients[-1]

    monkeypatch.setattr(wiring, "paid_ai", client)
    run("split")
    ledger = wiring.open_ledger(load_config(root / "config.local.toml", allow_placeholders=True),
                                FakeClock())  # fmt: skip
    ledger.reserve(SpendScope.BUILD, "earlier", "any", 2_999_999)  # $20 - $17 - this = nothing
    assert run("judge", "--spend-up-to", "20") == 1
    assert run("judge", "--spend-up-to", "20", "--reads", "both") == 1
    assert clients == []
    assert run("judge", "--spend-up-to", "20", "--use-heldout", "testing the harness") == 0
    assert clients[0].calls

    guarded = KeepForHeldout(ledger, HELDOUT_MICRO_USD)
    with pytest.raises(BudgetExceeded):  # the worst case of a single call counts too
        guarded.reserve(SpendScope.BUILD, "x", "any", 2)


def test_heldout_needs_the_flag_and_is_written_down(run: Callable[..., int], root: Path) -> None:
    log = root / "data" / "eval" / "heldout-uses.jsonl"
    run("split")
    assert run("report") == 0
    assert not log.exists()
    assert run("report", "--use-heldout", "x") == 1  # no reason given
    assert run("report", "--use-heldout", "testing the harness") == 0
    assert run("judge", "--use-heldout", "testing the harness") == 0
    assert [json.loads(x)["command"] for x in log.read_text().splitlines()] == ["report", "judge"]


def test_open_label_blocks_heldout_until_answered(run: Callable[..., int], root: Path) -> None:
    path = root / "labels" / "gba-sp-b.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    changed = next(x for x in lines if x["label"] == "good")
    changed["label"] = "unclear"
    path.write_text("\n".join(map(json.dumps, lines)), encoding="utf-8")
    run("split")
    assert run("report", "--use-heldout", "testing the harness") == 1
    assert run("merge") == 0
    assert changed["fixture_id"] in (root / "data/eval/to-settle.md").read_text(encoding="utf-8")
    (root / "labels" / "owner").mkdir()
    answer = json.dumps({"fixture_id": changed["fixture_id"], "take": "a"})
    (root / "labels" / "owner" / "answers.jsonl").write_text(answer, encoding="utf-8")
    assert run("report", "--use-heldout", "testing the harness") == 0


def test_split_is_exact_stratified_frozen_and_keeps_relists_together() -> None:
    truths = {}
    for pack in range(9):
        for i in range(100):
            label = BAD if i < 55 else GOOD if i < 85 else LabelKind.UNCLEAR
            kind = BadKind.JUNK if label is BAD else None
            truths[f"m{pack}x{i:03}"] = Truth(f"m{pack}x{i:03}", f"pack-{pack}", label, kind)
    items = {i: i for i in truths}
    split = extend_split(truths, items, {})
    held = [truths[i] for i, p in split.items() if p.side is Side.HELDOUT]
    assert len(held) == 600
    for pack in range(9):
        assert 36 <= sum(t.label is BAD and t.group == f"pack-{pack}" for t in held) <= 38

    items |= {"m0x001": "m0x000", "m0x002": "m0x000"}  # three relists of one item
    grouped = extend_split(truths, items, {})
    assert len({grouped[i].side for i in ("m0x000", "m0x001", "m0x002")}) == 1

    more = truths | {"new": Truth("new", "pack-0", GOOD)}
    later = extend_split(more, {i: i for i in more}, split)
    assert {i: later[i] for i in split} == split


async def test_a_bad_listing_cannot_hide_behind_its_price_or_status(tmp_path: Path) -> None:
    """Dear, sold, and the judge is wrong about it: that is a leak."""
    world = make_world(tmp_path)
    fixture = invented_fixtures()["good-gba-sp"]
    update = {"price_jpy": 900_000, "status": ListingStatus.SOLD}
    listing = fixture.listing.model_copy(update=update)
    fixture = fixture.model_copy(update={"listing": listing})
    parts = Parts(
        targets=world.targets,
        watch_ids=world.watch_ids,
        listing_filter=world.listing_filter,
        pricing=world.pricing,
        judge=world.judge,
        photo_bytes=_photo,
    )
    truth = Truth(fixture.fixture_id, fixture.group, BAD, BadKind.FAKE)
    outcome = await Evaluator(parts).one(fixture, truth, "x")
    assert outcome.as_good
    assert leak_rule([outcome]) == FAIL


def _photo(f: ListingFixture, i: int) -> bytes:
    return draw(f.photos[i].url)


async def test_demo_puts_the_relist_with_its_original(tmp_path: Path) -> None:
    items = {o.truth.fixture_id: o.item for o in await demo_outcomes(tmp_path)}
    assert items["relist-gba-sp"] == items["good-gba-sp"]


def test_rules_and_bounds() -> None:
    assert upper_bound(0, 300) == pytest.approx(1 - 0.05 ** (1 / 300))
    assert interval(120, 150) == pytest.approx((0.727, 0.861), abs=0.001)

    as_good = Classification(rejected=False, model_id="ags-001")
    unsure = Classification(rejected=False, unclear=True, model_id="ags-001")

    def many(n: int, label: LabelKind, c: Classification | None, **more: bool) -> list[Outcome]:
        kind = BadKind.JUNK if label is BAD else None
        return [Outcome(Truth(f"x{i}", "gba-sp", label, kind), f"x{i}", c, **more)
                for i in range(n)]  # fmt: skip

    assert leak_rule(many(300, BAD, unsure)) == PASS
    assert leak_rule(many(299, BAD, unsure)) == NOT_ENOUGH
    assert leak_rule(many(299, BAD, unsure) + many(1, BAD, None, failed=True)) == NOT_ENOUGH
    assert leak_rule(many(299, BAD, unsure) + many(1, BAD, as_good)) == FAIL
    assert pass_rule(many(120, GOOD, as_good) + many(30, GOOD, unsure)) == PASS
    assert pass_rule(many(119, GOOD, as_good) + many(31, GOOD, unsure)) == FAIL
    assert pass_rule(many(119, GOOD, as_good) + many(31, GOOD, None, failed=True)) == FAIL
    everything = many(300, BAD, unsure) + many(150, GOOD, as_good)
    assert "RESULT: ACCEPTED" in render(everything, Context("t", True, 0))
    assert "ACCEPTED" not in render(everything, Context("t", False, 0))
    assert "ACCEPTED" not in render(everything, Context("t", True, 1))
