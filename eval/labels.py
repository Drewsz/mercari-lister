"""Merge the two label files of each pack with the owner's answers.

    labels/<pack>-a.jsonl, labels/<pack>-b.jsonl    the labellers, one `Label` per line
    labels/owner/answers.jsonl                      the owner, for all packs together

An answer is a full `Label`, or the short form {"fixture_id": "...", "take": "a"}. It wins even
where the labellers agree, so the owner's spot check can correct them.

Only a different `label` blocks a result. If just the kind of bad listing or the model differs, the
label stands and that detail counts as not known until settled. `bundle` is not compared.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from contracts.errors import PackError
from contracts.fixtures import BadKind, Label, LabelKind, ListingFixture, load_labels
from contracts.models import Model, Slug
from contracts.packs import explain, read_jsonl


class _Take(Model):
    fixture_id: Slug
    take: Literal["a", "b"]


@dataclass(frozen=True)
class Truth:
    fixture_id: str
    pack_id: str
    label: LabelKind | None  # None: the labellers disagree and the owner has not settled it
    bad_kind: BadKind | None = None
    model_id: str | None = None


@dataclass(frozen=True)
class Disagreement:
    a: Label
    b: Label

    @property
    def blocks(self) -> bool:
        return self.a.label is not self.b.label


@dataclass(frozen=True)
class Merged:
    truths: dict[str, Truth]
    open: tuple[Disagreement, ...]  # blocking ones first
    agreed: int  # before the owner's answers
    half_labelled: tuple[str, ...]  # only one labeller did these; left out everywhere


def load_answers(path: Path) -> dict[str, Label | _Take]:
    answers: dict[str, Label | _Take] = {}
    if not path.is_file():
        return answers
    for number, line in read_jsonl(path):
        try:
            data = json.loads(line)
            short = isinstance(data, dict) and "take" in data
            answer = (_Take if short else Label).model_validate(data)
        except json.JSONDecodeError as e:
            raise PackError(f"{path}:{number}: {e}") from None
        except ValidationError as e:
            raise PackError(f"{path}:{number}: {explain(e)}") from None
        if answer.fixture_id in answers:
            raise PackError(f"{path}:{number}: a listing is answered twice")
        answers[answer.fixture_id] = answer
    return answers


def _agreed_truth(pack_id: str, a: Label, b: Label) -> Truth:
    if a.label is not b.label:
        return Truth(a.fixture_id, pack_id, None)
    return Truth(
        a.fixture_id,
        pack_id,
        a.label,
        a.bad_kind if a.bad_kind is b.bad_kind else None,
        a.model_id if a.model_id == b.model_id else None,
    )


def merge(labels_dir: Path, fixtures: Mapping[str, ListingFixture]) -> Merged:
    answers = load_answers(labels_dir / "owner" / "answers.jsonl")
    truths: dict[str, Truth] = {}
    still_open: list[Disagreement] = []
    half: list[str] = []
    agreed = 0
    for pack_id in sorted({p.stem.rpartition("-")[0] for p in labels_dir.glob("*-[ab].jsonl")}):
        sides = []
        for side in "ab":
            path = labels_dir / f"{pack_id}-{side}.jsonl"
            labels = {x.fixture_id: x for x in load_labels(path)} if path.is_file() else {}
            for fixture_id in labels:
                if fixture_id not in fixtures or fixtures[fixture_id].pack_id != pack_id:
                    raise PackError(f"{path}: {fixture_id} is not a listing of {pack_id}")
            sides.append(labels)
        first, second = sides
        half += sorted(first.keys() ^ second.keys())
        for fixture_id in sorted(first.keys() & second.keys()):
            a, b = first[fixture_id], second[fixture_id]
            same = (a.label, a.bad_kind, a.model_id) == (b.label, b.bad_kind, b.model_id)
            agreed += same
            answer = answers.pop(fixture_id, None)
            if isinstance(answer, _Take):
                answer = a if answer.take == "a" else b
            if answer is not None:
                a = b = answer
            elif not same:
                still_open.append(Disagreement(a, b))
            truths[fixture_id] = _agreed_truth(pack_id, a, b)
    if unused := sorted(answers.keys() - set(half)):
        raise PackError(f"owner's answers for listings without labels: {', '.join(unused)}")
    still_open.sort(key=lambda d: (not d.blocks, d.a.fixture_id))
    return Merged(truths, tuple(still_open), agreed, tuple(half))


def questions(merged: Merged, fixtures: Mapping[str, ListingFixture]) -> str:
    """For the owner. Holds real titles and links: write it to data/eval/ only."""

    def opinion(x: Label) -> str:
        parts = [x.label, x.bad_kind, x.model_id, x.note]
        return ", ".join(str(p) for p in parts if p)

    lines = [
        "# Labels to settle",
        "",
        "Put one line per listing in labels/owner/answers.jsonl: the line shown, with a or b, or a",
        "full label if both are wrong. The ones that change the result come first.",
    ]
    for d in merged.open:
        listing = fixtures[d.a.fixture_id].listing
        lines += [
            "",
            f"## {d.a.fixture_id} ({'changes the result' if d.blocks else 'detail only'})",
            f"- title: {' '.join(listing.title.split())}",
            f"- link: {listing.url}",
            f"- a: {opinion(d.a)}",
            f"- b: {opinion(d.b)}",
            f'- answer: {{"fixture_id": "{d.a.fixture_id}", "take": "a"}}',
        ]
    return "\n".join(lines) + "\n"
