"""What the pipeline must remember across a restart. One JSON document under one state key, so
that every change is a single transaction."""

import logging
from datetime import date

from pydantic import BaseModel, Field, ValidationError

from contracts.interfaces import SettingsStore
from contracts.models import AlertTrigger, Notice, UtcDatetime

KEY = "pipeline"
_log = logging.getLogger(__name__)


class Candidate(BaseModel):
    """A listing that a search showed and that is not finished yet. It leaves the queue only after
    its alert or watch entry is saved, so a crash in between loses nothing."""

    listing_id: str
    pack_id: str
    at: UtcDatetime  # listed_at, else found_at
    found_at: UtcDatetime
    # Set just before save_listing: a saved listing without it was dropped, so it is finished.
    trigger: AlertTrigger | None = None
    attempts: int = 0
    not_before: UtcDatetime | None = None


class Saved(BaseModel):
    searches: dict[str, UtcDatetime] = Field(default_factory=dict)  # last complete success
    queue: dict[str, Candidate] = Field(default_factory=dict)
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
