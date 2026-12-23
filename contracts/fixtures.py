"""Fixture format, the same for invented listings (fakes/fixtures/) and recorded ones
(fixtures/real/, gitignored): one JSON file per listing.

    <root>/<anything>/<fixture_id>.json      a ListingFixture
    <root>/<anything>/<name>.page.json       a SearchPage as recorded
    photo files                              paths relative to the JSON file
"""

import json
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, ValidationError, model_validator

from contracts.errors import PackError
from contracts.models import (
    JudgeVerdict,
    ListingDetail,
    ListingSummary,
    Model,
    SearchPage,
    Slug,
)
from contracts.packs import FilterExpect, explain


class LabelKind(StrEnum):
    GOOD = "good"
    MUST_NOT_PASS = "must_not_pass"  # noqa: S105 - a label, not a password
    UNCLEAR = "unclear"


class BadKind(StrEnum):
    """Why a listing must not alert as good."""

    JUNK = "junk"
    BOX_ONLY = "box_only"
    PARTS = "parts"
    ACCESSORY = "accessory"
    FAKE = "fake"
    MODDED = "modded"  # altered or modified: may alert, but only as MODDED
    OTHER = "other"  # another product


class FixtureOrigin(StrEnum):
    INVENTED = "invented"
    RECORDED = "recorded"


class FixturePhoto(Model):
    """`file` is None for invented listings: the fake source then draws a placeholder image and
    `scene` says what a real photo would show. In recorded fixtures `file` is required, with
    addresses and names blurred."""

    url: str
    file: str | None = None
    scene: str | None = None


class FixtureExpect(Model):
    """Invented fixtures only: the canned answers the fakes give. For a watch without a pack,
    whose model id is the watch id, `model_id` is the fixture's group."""

    label: LabelKind
    bad_kind: BadKind | None = None
    filter: FilterExpect  # with drop_reason set, only that is compared
    verdict: JudgeVerdict | None  # None when the filter drops it, so the judge is never asked

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.label is LabelKind.MUST_NOT_PASS) != (self.bad_kind is not None):
            raise ValueError("bad_kind goes with must_not_pass, and only with it")
        if (self.filter.drop_reason is None) != (self.verdict is not None):
            raise ValueError("give a verdict exactly when the filter passes")
        return self


class ListingFixture(Model):
    format: Literal[2]
    fixture_id: Slug  # also the file name; in recorded fixtures the listing id in lower case
    origin: FixtureOrigin
    group: Slug  # what it is a sample of: a pack id, or a watch of fakes/samples.json
    note: str = ""
    listing: ListingDetail
    photos: tuple[FixturePhoto, ...]  # same urls and order as listing.photo_urls
    expect: FixtureExpect | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if tuple(p.url for p in self.photos) != self.listing.photo_urls:
            raise ValueError("photos must match listing.photo_urls in order")
        if self.origin is FixtureOrigin.INVENTED and self.expect is None:
            raise ValueError("an invented fixture needs `expect`")
        if self.origin is FixtureOrigin.RECORDED:
            if self.expect is not None:
                raise ValueError("a recorded fixture takes its truth from labels/, not `expect`")
            if any(p.file is None for p in self.photos):
                raise ValueError("a recorded fixture needs a file for every photo")
        return self


class Label(Model):
    """One line of `labels/<group>-<a|b>.jsonl`."""

    fixture_id: Slug
    label: LabelKind
    bad_kind: BadKind | None = None  # exactly when label is must_not_pass
    model_id: Slug | None = None  # None = cannot tell, or not the product
    bundle: bool = False
    note: str = Field(default="", max_length=300)  # no seller details

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.label is LabelKind.MUST_NOT_PASS) != (self.bad_kind is not None):
            raise ValueError("bad_kind goes with must_not_pass, and only with it")
        return self


PAGE_ONLY = {"condition", "shipping", "seller_hash", "seller_rating", "listed_at"}


def to_summary(detail: ListingDetail) -> ListingSummary:
    """The same listing as a search page would show it: without what only its own page shows."""
    shown = {k: getattr(detail, k) for k in ListingSummary.model_fields if k not in PAGE_ONLY}
    return ListingSummary(**shown)


def load_fixture(path: Path) -> ListingFixture:
    try:
        fixture = ListingFixture.model_validate_json(path.read_bytes())
    except ValidationError as e:
        raise PackError(f"{path}: {explain(e)}") from None
    if path.stem != fixture.fixture_id:
        raise PackError(f"{path}: file name must be {fixture.fixture_id}.json")
    for photo in fixture.photos:
        if photo.file is None:
            continue
        file = (path.parent / photo.file).resolve()
        if not file.is_relative_to(path.parent.resolve()) or not file.is_file():
            raise PackError(f"{path}: photo file {photo.file} is missing or outside the folder")
    return fixture


def load_fixtures(root: Path) -> list[ListingFixture]:
    """Every listing fixture under `root`, sorted by path. Empty if the folder is absent."""
    paths = [p for p in sorted(root.rglob("*.json")) if not p.name.endswith(".page.json")]
    fixtures = [load_fixture(p) for p in paths]
    ids = [f.fixture_id for f in fixtures]
    if len(ids) != len(set(ids)):
        raise PackError(f"{root}: duplicate fixture_id")
    return fixtures


def load_search_pages(root: Path) -> list[SearchPage]:
    pages = []
    for path in sorted(root.rglob("*.page.json")):
        try:
            pages.append(SearchPage.model_validate_json(path.read_bytes()))
        except ValidationError as e:
            raise PackError(f"{path}: {explain(e)}") from None
    return pages


def load_labels(path: Path) -> list[Label]:
    labels: list[Label] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            labels.append(Label.model_validate(json.loads(line)))
        except json.JSONDecodeError as e:
            raise PackError(f"{path}:{number}: {e}") from None
        except ValidationError as e:
            raise PackError(f"{path}:{number}: {explain(e)}") from None
    ids = [label.fixture_id for label in labels]
    if len(ids) != len(set(ids)):
        raise PackError(f"{path}: a listing is labelled twice")
    return labels
