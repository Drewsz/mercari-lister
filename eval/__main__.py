"""Commands, in the order they are used:

    merge     compare the two label files, write the questions for the owner
    split     place listings in the tuning or the held-out set (never moves one already placed)
    judge     show what the missing Claude reads would cost; with --spend-up-to, buy them
    report    the acceptance figures from recorded answers; free, as often as you like
    demo      the same report on the invented listings and the fakes

judge and report use the tuning set and, unless told --reads both, the cheap first read alone.
Tuning can never spend the last $17 of the build budget: they are kept for the held-out run.
The held-out set needs --use-heldout "<why>", takes both reads, and every
such use is written to data/eval/heldout-uses.jsonl.
"""

import argparse
import asyncio
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from pydantic import SecretStr

from contracts.clock import SystemClock
from contracts.config import ENV_ANTHROPIC_KEY, ENV_CONFIG_PATH, Config, load_config
from contracts.errors import DealfinderError
from contracts.fixtures import LabelKind, ListingFixture, load_fixtures
from contracts.interfaces import Clock
from contracts.retention import expire
from eval import wiring
from eval.evaluate import Evaluator, Outcome, Parts, check_models
from eval.labels import Merged, Truth, merge, questions
from eval.record import HELDOUT_MICRO_USD, KeepForHeldout, RecordedAI, recorded_cost
from eval.report import Context, render
from eval.split import (
    EvalError,
    Side,
    choose,
    extend_split,
    group_items,
    heldout_uses,
    load_split,
    open_heldout,
    save_split,
)
from eval.stats import what_it_proves
from fakes import invented_fixtures, make_world
from fakes.source import draw

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Workspace:
    """All paths are gitignored. There is no option to write anywhere else."""

    root: Path
    clock: Clock

    @property
    def fixtures(self) -> Path:
        return self.root / "fixtures" / "real"

    @property
    def out(self) -> Path:
        return self.root / "data" / "eval"

    @property
    def uses(self) -> Path:
        return self.out / "heldout-uses.jsonl"

    def answers(self, side: Side) -> Path:
        return self.out / f"answers-{side}.jsonl"

    def config(self) -> Config:
        path = Path(os.environ.get(ENV_CONFIG_PATH, self.root / "config.local.toml"))
        return load_config(path, allow_placeholders=True)

    def load(self) -> tuple[dict[str, ListingFixture], Merged]:
        fixtures = {f.fixture_id: f for f in load_fixtures(self.fixtures)}
        if not fixtures:
            raise EvalError("fixtures/real/ holds no recorded listings yet")
        merged = merge(self.root / "labels", fixtures)
        if not merged.truths:
            raise EvalError("labels/ holds no listing labelled by both labellers yet")
        return fixtures, merged


def _counts(truths: Sequence[Truth]) -> str:
    bad = sum(t.label is LabelKind.MUST_NOT_PASS for t in truths)
    good = sum(t.label is LabelKind.GOOD for t in truths)
    unclear = sum(t.label is LabelKind.UNCLEAR for t in truths)
    still_open = len(truths) - bad - good - unclear
    return (
        f"{len(truths)} listings: {bad} must-not-pass, {good} good, {unclear} unclear, "
        f"{still_open} open\n  can prove at best: {what_it_proves(bad, good)}"
    )


def cmd_merge(work: Workspace) -> str:
    fixtures, merged = work.load()
    path = work.out / "to-settle.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(questions(merged, fixtures), encoding="utf-8")
    blocking = sum(d.blocks for d in merged.open)
    lines = [_counts(list(merged.truths.values()))]
    lines.append(f"labellers agreed fully on {merged.agreed} of {len(merged.truths)}")
    lines.append(
        f"to settle: {blocking} that change the result, {len(merged.open) - blocking} details; "
        f"see {path.relative_to(work.root)}"
    )
    if merged.half_labelled:
        lines.append(f"left out, labelled by one labeller only: {len(merged.half_labelled)}")
    if unlabelled := len(fixtures) - len(merged.truths) - len(merged.half_labelled):
        lines.append(f"not labelled at all: {unlabelled}")
    return "\n".join(lines) + "\n"


def cmd_split(work: Workspace) -> str:
    config = work.config()
    fixtures, merged = work.load()
    chosen = [fixtures[i] for i in sorted(merged.truths)]
    folders = wiring.fixture_folders(work.fixtures)

    def first_photo(f: ListingFixture) -> bytes | None:
        file = f.photos[0].file if f.photos else None
        return (folders[f.fixture_id] / file).read_bytes() if file else None

    items = group_items(
        chosen, first_photo, lambda s: wiring.deduper(s, config), config, work.clock
    )
    path = work.out / "split.json"
    old = load_split(path)
    split = extend_split(merged.truths, items, old)
    save_split(path, split)
    lines = [f"placed {len(split) - len(old)} new listings, {len(old)} were placed before"]
    for side in Side:
        there = [t for i, t in merged.truths.items() if split[i].side is side]
        if there or side is not Side.LEFT_OUT:
            lines.append(f"{side}: {_counts(there)}")
    return "\n".join(lines) + "\n"


async def evaluate(
    work: Workspace,
    command: str,
    *,
    heldout_reason: str | None,
    first_only: bool,
    spend_up_to: Decimal | None = None,
    retry_failed: bool = False,
) -> str:
    config = work.config()
    fixtures, merged = work.load()
    packs = wiring.packs_for(config, fixtures)
    split = load_split(work.out / "split.json")
    choose(split, merged.truths, None)  # complain before a held-out use is written down
    if heldout_reason is not None and any(d.blocks for d in merged.open):
        raise EvalError("settle the open labels before using the held-out set")
    use = None
    if heldout_reason is not None:
        use = open_heldout(work.uses, work.clock, command, heldout_reason)
    ids = choose(split, merged.truths, use)
    truths = [merged.truths[i] for i in ids]
    truths = [t for t in truths if t.label is not None]
    items = {i: split[i].item for i in ids}
    records = work.answers(Side.HELDOUT if use else Side.TUNING)
    stage = "first read only" if first_only else "both reads"

    replay = RecordedAI(records, config.ai, work.clock, retry_failed=retry_failed)
    parts = wiring.real_parts(config, packs, work.clock, replay, work.fixtures)
    check_models(truths, parts)
    evaluator = Evaluator(parts, first_only=first_only, probe=command == "judge")
    run = await evaluator.run(fixtures, truths, items)

    if command == "report":
        shown = sum(u.command == "report" for u in heldout_uses(work.uses))
        notes = [f"Held-out results have been shown {shown} time(s), this one included."]
        context = Context(
            title=f"{'Held-out' if use else 'Tuning'} set, {stage}",
            acceptance=use is not None and not first_only,
            open_labels=len(ids) - len(truths),
            versions=sorted(replay.versions),
            notes=notes if use else (),
        )
        text = render(run.outcomes, context)
        name = f"report-{work.clock.now():%Y%m%d-%H%M%S}-{'heldout' if use else 'tuning'}.txt"
        (work.out / name).write_text(text, encoding="utf-8")
        return text

    ledger = wiring.open_ledger(config, work.clock)
    # What the held-out run has already cost need not be kept any more.
    bought = recorded_cost(work.answers(Side.HELDOUT))
    keep = 0 if use else max(0, HELDOUT_MICRO_USD - bought)
    guarded = KeepForHeldout(ledger, keep)
    left = guarded.left()
    lines = [f"{_counts(truths)}", f"Claude reads still to buy, {stage}:"]
    needed = replay.estimate_all(replay.missing.values())
    for model in sorted({r.ai_model for r in replay.missing.values()}):
        these = [r for r in replay.missing.values() if r.ai_model == model]
        lines.append(f"  {model}: up to {len(these)}, about {_usd(replay.estimate_all(these))}")
    lines.append(f"about {_usd(needed)} in all; {_usd(left)} of the build budget may be used")
    if keep:
        lines.append(f"({_usd(keep)} more is kept for the held-out run)")
    if not first_only:
        lines.append("(buy --reads first before: then the number of second reads is known)")
    if spend_up_to is None or not replay.missing:
        return "\n".join([*lines, "nothing was bought"]) + "\n"
    limit = int(spend_up_to * 1_000_000)
    print("\n".join(lines), flush=True)
    if needed > min(limit, left):
        raise EvalError("the estimate is above --spend-up-to or what may be used; nothing bought")
    key = os.environ.get(ENV_ANTHROPIC_KEY)
    if not key:
        raise EvalError(f"{ENV_ANTHROPIC_KEY} is not set; nothing bought")
    client = wiring.paid_ai(SecretStr(key), guarded, config, work.clock)
    buyer = RecordedAI(records, config.ai, work.clock, client, limit, retry_failed=retry_failed)
    parts = wiring.real_parts(config, packs, work.clock, buyer, work.fixtures)
    paid = await Evaluator(parts, first_only=first_only).run(fixtures, truths, items)
    lines = [f"spent about {_usd(buyer.spent_micro_usd)}"]
    if paid.stopped:
        lines.append(f"stopped early ({paid.stopped}); run it again to go on")
    return "\n".join(lines) + "\n"


def _usd(micro: int) -> str:
    return f"${micro / 1_000_000:.2f}"


async def demo_outcomes(folder: Path) -> tuple[Outcome, ...]:
    world = make_world(folder)
    fixtures = invented_fixtures()
    truths = [
        Truth(f.fixture_id, f.group, f.expect.label, f.expect.bad_kind)
        for f in fixtures.values()
        if f.expect is not None
    ]
    parts = Parts(
        targets=world.targets,
        watch_ids=world.watch_ids,
        listing_filter=world.listing_filter,
        pricing=world.pricing,
        judge=world.judge,
        photo_bytes=lambda f, i: draw(f.photos[i].url),
    )
    items = group_items(
        list(fixtures.values()),
        lambda f: draw(f.photos[0].url),
        lambda s: wiring.deduper(s, world.config),
        world.config,
        world.clock,
    )
    return (await Evaluator(parts).run(fixtures, truths, items)).outcomes


def cmd_demo() -> str:
    with tempfile.TemporaryDirectory() as folder:
        outcomes = asyncio.run(demo_outcomes(Path(folder)))
    return render(outcomes, Context("DEMO: invented listings and canned answers", False, 0))


def main(argv: Sequence[str], root: Path = ROOT, clock: Clock | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("merge", "split", "demo"):
        commands.add_parser(name, allow_abbrev=False)
    for name in ("judge", "report"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument(
            "--reads", choices=("first", "both"), help="default: first; both for the held-out set"
        )
        sub.add_argument("--use-heldout", metavar="WHY", help="use the held-out set; recorded")
        if name == "judge":
            sub.add_argument("--spend-up-to", type=Decimal, metavar="USD", help="really buy")
            sub.add_argument("--retry-failed", action="store_true", help="ask again if unusable")
    args = parser.parse_args(argv)
    work = Workspace(root, clock or SystemClock())
    if args.command != "demo":
        print(f"30-day rule: {expire(root, work.clock.now())}", file=sys.stderr)
    try:
        if args.command == "merge":
            text = cmd_merge(work)
        elif args.command == "split":
            text = cmd_split(work)
        elif args.command == "demo":
            text = cmd_demo()
        else:
            text = asyncio.run(
                evaluate(
                    work,
                    args.command,
                    heldout_reason=args.use_heldout,
                    first_only=(args.reads or ("both" if args.use_heldout is not None else "first"))
                    == "first",
                    spend_up_to=getattr(args, "spend_up_to", None),
                    retry_failed=getattr(args, "retry_failed", False),
                )
            )
    except DealfinderError as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
