"""What the pipeline must remember across a restart. One JSON document under one state key, so
that every change is a single transaction."""

import logging
from collections import Counter
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field, ValidationError

from contracts.interfaces import SettingsStore
from contracts.models import AlertTrigger, Notice, UtcDatetime

KEY = "pipeline"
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
    backlog: bool = False  # on sale before the watch looked: opened last, for half the share
    possible_relist: bool = False
    closed: bool = False  # not opened so far: its watch is over its share
    attempts: int = 0
    not_before: UtcDatetime | None = None

    @property
    def key(self) -> str:
        return f"{self.listing_id}:{self.watch_id}"


class Review(StrEnum):
    """After an edit: what to do with the listings that did not alert."""

    MUTES = "mutes"  # only the muted models changed: decide again
    RULES = "rules"  # and those never judged count as new
    WORDS = "words"  # perhaps another product: all count as new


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
    specs: dict[str, dict[str, object]] = Field(default_factory=dict)  # watch -> rules dealt with
    review: dict[str, Review] = Field(default_factory=dict)  # watches whose finds are gone through
    # (listing, watch) on the re-read list, to be decided again after an edit.
    recheck: list[tuple[str, str]] = Field(default_factory=list)
    shares_day: date | None = None
    opened: Counter[str] = Field(default_factory=Counter)  # by watch
    opened_backlog: Counter[str] = Field(default_factory=Counter)  # part of `opened`
    second_reads: Counter[str] = Field(default_factory=Counter)
    broad: list[str] = Field(default_factory=list)  # watches to name in the next notice
    broad_since: UtcDatetime | None = None
    broad_day: date | None = None  # of the last notice
    notices: list[Notice] = Field(default_factory=list)  # not delivered yet
    block_told: bool = False
    outage_told: bool = False
    searches_told: list[str] = Field(default_factory=list)  # failing on their own, owner told
    text_only_day: date | None = None
    error_day: date | None = None
    started_told_at: UtcDatetime | None = None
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
            try:
                self.saved = Saved.model_validate_json(text)
            except ValidationError:
                _log.error("the saved pipeline state is unreadable; starting afresh")

    def save(self) -> None:
        self._store.set_state(KEY, self.saved.model_dump_json())
