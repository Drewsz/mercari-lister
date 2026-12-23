"""The tuning and held-out sets: one third and two thirds, whatever the number of listings.

The split depends only on the listings and labels. Once written it is frozen: a later run places
new listings and never moves an old one, also when a label is corrected. Relists of one item stay
on one side. The held-out set opens only through `open_heldout`, which records the use first.
"""

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from contracts.config import Config
from contracts.errors import DealfinderError
from contracts.fixtures import ListingFixture
from contracts.interfaces import Clock, Deduper, Store
from contracts.models import ListingRecord, UtcDatetime
from contracts.models import Model as ContractModel
from contracts.packs import read_jsonl
from contracts.rules import total_price_jpy
from eval.labels import Truth
from eval.photos import photo_from
from fakes import FakeStore

SEED = "dealfinder-split-1"


class EvalError(DealfinderError):
    """The harness cannot go on; the message says what to do."""


class Side(StrEnum):
    TUNING = "tuning"
    HELDOUT = "heldout"
    LEFT_OUT = "left_out"  # a late listing that ties a tuning item to a held-out one


class Place(ContractModel):
    side: Side
    item: str  # the same for all relists of one item


Split = dict[str, Place]


# --- Relists -----------------------------------------------------------------------------------


class _OneAlerted(FakeStore):
    """A store that knows one listing, already alerted. The Deduper then answers "same item?"."""

    record: ListingRecord | None = None

    def get_record(self, listing_id: str, watch_id: str) -> ListingRecord | None:
        return None

    def records_by_seller(self, seller_hash: str) -> list[ListingRecord]:
        known = self.record
        return [known] if known and known.seller_hash == seller_hash else []


def group_items(
    fixtures: Sequence[ListingFixture],
    first_photo: Callable[[ListingFixture], bytes | None],
    make_deduper: Callable[[Store], Deduper],
    config: Config,
    clock: Clock,
) -> dict[str, str]:
    """fixture_id -> item id. Same item: what the app calls a relist or a possible one, or the
    very same first photo file under another seller."""
    store = _OneAlerted(clock)
    deduper = make_deduper(store)
    parent = {f.fixture_id: f.fixture_id for f in fixtures}

    def root(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    def join(x: str, y: str) -> None:
        low, high = sorted((root(x), root(y)))
        parent[high] = low

    by_file: dict[str, str] = {}
    by_seller: dict[str, list[tuple[ListingFixture, str | None]]] = {}
    for f in fixtures:
        content = first_photo(f)
        photo_hash = None
        if content is not None:
            join(f.fixture_id, by_file.setdefault(_digest(content), f.fixture_id))
            try:
                photo_hash = deduper.photo_hash(photo_from(f.photos[0].url, content))
            except ValueError:
                photo_hash = None  # not a usable picture: titles still decide
        by_seller.setdefault(f.listing.seller_hash, []).append((f, photo_hash))
    for listings in by_seller.values():
        for i, (old, old_hash) in enumerate(listings):
            total = total_price_jpy(old.listing, config.deal)
            store.record = ListingRecord(
                listing_id=old.listing.listing_id,
                watch_id=old.group,
                seller_hash=old.listing.seller_hash,
                title=old.listing.title,
                first_photo_hash=old_hash,
                last_total_jpy=total,
                listed_at=old.listing.listed_at,
                first_seen_at=old.listing.observed_at,
                alerted_total_jpy=total,
                alerted_at=old.listing.observed_at,
            )
            for new, new_hash in listings[i + 1 :]:
                if deduper.check(new.listing, new.group, new_hash, total).matched_listing_id:
                    join(old.fixture_id, new.fixture_id)
    return {x: root(x) for x in parent}


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# --- Placing -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Item:
    ids: tuple[str, ...]
    truth: Truth  # of its first listing
    side: Side | None  # already placed

    def order(self) -> tuple[object, ...]:
        """Walking in this order and taking every third keeps each group and label in proportion,
        and bad kinds too, roughly."""
        t = self.truth
        return (
            t.group,
            t.label or "open",
            self.side is None,
            -len(self.ids),
            t.bad_kind or "",
            _digest(f"{SEED}:{self.ids[0]}".encode()),
        )


def extend_split(truths: Mapping[str, Truth], items: Mapping[str, str], old: Split) -> Split:
    members: dict[str, list[str]] = {}
    for fixture_id in sorted(truths):
        members.setdefault(items[fixture_id], []).append(fixture_id)
    split = dict(old)
    todo = []
    for ids in members.values():
        sides = {old[i].side for i in ids if i in old} - {Side.LEFT_OUT}
        side = None if not sides else sides.pop() if len(sides) == 1 else Side.LEFT_OUT
        todo.append(_Item(tuple(ids), truths[ids[0]], side))
    tuning = total = 0
    for item in sorted(todo, key=_Item.order):
        size = len(item.ids)
        side = item.side
        if side is not Side.LEFT_OUT:
            total += size
        if side is None:
            closer = abs(3 * (tuning + size) - total) < abs(3 * tuning - total)
            side = Side.TUNING if closer else Side.HELDOUT
        tuning += size if side is Side.TUNING else 0
        for i in item.ids:
            kept = old[i].side if i in old else side
            split[i] = Place(side=kept, item=items[i])
    return split


def load_split(path: Path) -> Split:
    if not path.is_file():
        return {}
    return {k: Place.model_validate(v) for k, v in json.loads(path.read_bytes()).items()}


def save_split(path: Path, split: Split) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    data = {k: v.model_dump(mode="json") for k, v in sorted(split.items())}
    temporary.write_text(json.dumps(data, indent=0), encoding="utf-8")
    temporary.replace(path)


# --- Held-out uses -----------------------------------------------------------------------------


class HeldoutUse(ContractModel):
    at: UtcDatetime
    command: str  # only "report" shows results
    reason: str


def heldout_uses(log: Path) -> list[HeldoutUse]:
    if not log.is_file():
        return []
    return [HeldoutUse.model_validate_json(line) for _, line in read_jsonl(log)]


def open_heldout(log: Path, clock: Clock, command: str, reason: str) -> HeldoutUse:
    """Writes the use down before anything can be read."""
    if len(reason.strip()) < 10:
        raise EvalError("say in a few words why the held-out set is needed now")
    use = HeldoutUse(at=clock.now(), command=command, reason=" ".join(reason.split()))
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as file:
        file.write(use.model_dump_json() + "\n")
    return use


def choose(split: Split, truths: Iterable[str], heldout: HeldoutUse | None) -> list[str]:
    """The tuning listings, or the held-out ones for whoever holds a recorded use."""
    ids = sorted(truths)
    if missing := [i for i in ids if i not in split]:
        raise EvalError(f"{len(missing)} labelled listings are in no set: run `split` first")
    wanted = Side.TUNING if heldout is None else Side.HELDOUT
    return [i for i in ids if split[i].side is wanted]
