"""What the pipeline must remember across a restart. One JSON document under one state key, so
that every change is a single transaction."""

import json
import logging
from collections import Counter
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field, ValidationError

from contracts.interfaces import SettingsStore
from contracts.models import AlertTrigger, NearMiss, Notice, Stop, UtcDatetime, Works

KEY = "pipeline"
GLANCES_KEY = "pipeline.glances"
MAX_GLANCES = 5000  # some weeks
_log = logging.getLogger(__name__)


class Candidate(BaseModel):
    """A listing that a search showed and that is not finished yet. It leaves the queue only after
    its alert or watch entry is saved, so a crash in between loses nothing."""

    listing_id: str
    watch_id: str
    at: UtcDatetime  # listed_at, else found_at
    found_at: UtcDatetime
    # Set just before save_listing: a saved listing without it was dropped, so it is finished.
    trigger: AlertTrigger | None = None
    search: str = ""  # key of the search that found it
    model_id: str | None = None  # as far as the title tells
    junk: bool = False
    price_jpy: int | None = None  # as last seen on a search page
    cheaper: bool = False  # it was seen before at a higher price: `at` is when it fell
    backlog: bool = False  # on sale before the watch looked
    extra: bool = False  # by its title something sold beside the product
    seen_at: UtcDatetime | None = None  # when a search page last showed it
    title: str = ""  # UNTRUSTED; only to say later what was set aside
    possible_relist: bool = False
    attempts: int = 0
    not_before: UtcDatetime | None = None

    @property
    def key(self) -> str:
        return f"{self.listing_id}:{self.watch_id}"


class Followed(BaseModel):
    """A listing that alerted. Its page is opened a few times more: sellers answer questions."""

    listing_id: str
    watch_id: str
    model_name: str
    total_jpy: int
    works: Works | None  # as the owner was told
    alerted_at: UtcDatetime
    next_at: UtcDatetime

    @property
    def key(self) -> str:
        return f"{self.listing_id}:{self.watch_id}"


class Review(StrEnum):
    """After an edit: what to do with the listings that did not alert."""

    PRICES = "prices"  # a usual price rose: decide again, and open no more than a few pages
    MUTES = "mutes"  # only the muted models changed: decide again
    RULES = "rules"  # and those never judged count as new
    WORDS = "words"  # perhaps another product: all count as new


class Counts(BaseModel):
    """The figures of contracts.models.WatchDay."""

    opened: int = 0
    not_wanted: int = 0
    too_dear: int = 0
    no_price: int = 0
    alerts: int = 0


class Day(BaseModel):
    day: date  # JST
    watches: dict[str, Counts] = Field(default_factory=dict)
    nearest: list[NearMiss] = Field(default_factory=list)
    second_reads: Counter[str] = Field(default_factory=Counter)  # by watch
    idle: int = 0  # requests made because nothing else was to do
    old: int = 0  # listings opened that were neither new nor deals by the look of them


class Saved(BaseModel):
    # By watch_id:keywords; the last complete success.
    searches: dict[str, UtcDatetime] = Field(default_factory=dict)
    # The last attempt, saved before it is made, so that restarts do not search more often.
    attempts: dict[str, UtcDatetime] = Field(default_factory=dict)
    retries: dict[str, UtcDatetime] = Field(default_factory=dict)  # when to try once more
    queue: dict[str, Candidate] = Field(default_factory=dict)  # by Candidate.key
    # By search: what its page showed last time. What is still there but neither seen nor queued has
    # been given up, or was dropped by the filter, and is no news.
    shown: dict[str, list[str]] = Field(default_factory=dict)
    # By search: listings on its page that were left alone (out of reach or given up), with the
    # lowest price seen. If one gets cheaper it is new.
    left: dict[str, dict[str, int]] = Field(default_factory=dict)
    relook: list[str] = Field(default_factory=list)  # searches whose old finds deserve a new look
    # Searches that lost listings to a full queue: they are looked at anew when it has room.
    crowded: list[str] = Field(default_factory=list)
    # By search: when its pages after the first were last read, with nothing else to do.
    further: dict[str, UtcDatetime] = Field(default_factory=dict)
    # watch:model:kind -> the usual price that the watch's stored listings were last decided by.
    usual: dict[str, int] = Field(default_factory=dict)
    # listing:watch -> how often its page was opened because a usual price rose.
    reopened: dict[str, int] = Field(default_factory=dict)
    specs: dict[str, dict[str, object]] = Field(default_factory=dict)  # watch -> rules dealt with
    review: dict[str, Review] = Field(default_factory=dict)  # watches whose finds are gone through
    # (listing, watch) on the re-read list, to be decided again after an edit.
    recheck: list[tuple[str, str]] = Field(default_factory=list)
    # (listing, watch) opened before and now cheaper on a search page, to be read again at once.
    fallen: list[tuple[str, str]] = Field(default_factory=list)
    followed: dict[str, Followed] = Field(default_factory=dict)  # by Followed.key
    # Listings whose page Mercari refused. Asking for one again would be refused again.
    refused: list[str] = Field(default_factory=list)
    refused_at: UtcDatetime | None = None  # the last one that was no block
    refused_test: bool = False  # since then no search has worked
    today: Day | None = None
    yesterday: Day | None = None
    morning_told: date | None = None
    stop: Stop | None = None  # what keeps the searches from running now
    stops: list[Stop] = Field(default_factory=list)  # those that ended lately
    notices: list[Notice] = Field(default_factory=list)  # not delivered yet
    block_told: bool = False
    outage_told: bool = False
    searches_told: list[str] = Field(default_factory=list)  # failing on their own, owner told
    text_only_day: date | None = None
    error_day: date | None = None
    started_told_at: UtcDatetime | None = None
    started_text: str = ""
    lost_told: int = 0  # alerts that may not have arrived, as many as the owner was told of
    woke_told_at: UtcDatetime | None = None
    gap_from: UtcDatetime | None = None
    gap_to: UtcDatetime | None = None
    prices_day: date | None = None
    prices_done: list[str] = Field(default_factory=list)
    prices_tries: dict[str, int] = Field(default_factory=dict)
    prices_retry_at: UtcDatetime | None = None
    purge_day: date | None = None


class Memory:
    def __init__(self, store: SettingsStore) -> None:
        self._store = store
        self.saved = Saved()
        if text := store.get_state(KEY):
            self.saved = _load(text)

    def save(self) -> None:
        self._store.set_state(KEY, self.saved.model_dump_json())


class Glances:
    """Listings whose stored first verdict rests on one photo, because they were too dear to alert.
    Such a verdict is sometimes wrong, so it must not decide on an alert. Kept apart from Saved,
    which is written far more often."""

    def __init__(self, store: SettingsStore) -> None:
        self._store = store
        found = json.loads(store.get_state(GLANCES_KEY) or "[]")
        self._keys: dict[str, None] = dict.fromkeys(found)

    def __contains__(self, key: tuple[str, str]) -> bool:
        return ":".join(key) in self._keys

    def add(self, key: tuple[str, str]) -> None:
        self._keys[":".join(key)] = None
        while len(self._keys) > MAX_GLANCES:
            del self._keys[next(iter(self._keys))]
        self._save()

    def discard(self, key: tuple[str, str]) -> None:
        if key in self:
            del self._keys[":".join(key)]
            self._save()

    def _save(self) -> None:
        self._store.set_state(GLANCES_KEY, json.dumps(list(self._keys)))


def _load(text: str) -> Saved:
    """Without the entries that this version does not know, a notice of an old kind for example:
    they must not cost the queue and all the rest."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        _log.error("the saved pipeline state is unreadable; starting afresh")
        return Saved()
    while True:
        try:
            return Saved.model_validate(data)
        except ValidationError as e:
            place, *inner = e.errors()[0]["loc"]
            _log.error("a part of the saved pipeline state is unreadable: %s", place)
            try:
                del data[place][inner[0]]
            except (IndexError, KeyError, TypeError):
                del data[place]
