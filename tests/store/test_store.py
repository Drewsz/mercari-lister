"""No repeated alert, no lost watch edit, nothing left in the files after a purge."""

import shutil
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from contracts.errors import ConfigError, StaleWatch, StoreError
from contracts.interfaces import Store
from contracts.models import (
    AlertDraft,
    AlertState,
    AlertTrigger,
    Classification,
    DealDecision,
    DealReason,
    FeedbackKind,
    FilterResult,
    JudgeResult,
    Outcome,
    PriceKind,
    ReadStage,
    RereadEntry,
    WatchSpec,
    WatchState,
)
from dealfinder.store import create_store
from fakes import FakeClock, fake_config, invented_fixtures

FIXTURE = invented_fixtures()["good-gba-sp"]


def open_store(folder: Path, clock: FakeClock) -> Store:
    storage = fake_config(folder).storage.model_copy(update={"db_path": folder / "app.db"})
    return create_store(storage, clock)


def crash(folder: Path, name: str) -> Path:
    """What a killed process leaves behind: the files as they are, never closed."""
    copy = folder.parent / name
    shutil.copytree(folder, copy)
    return copy


def save(
    store: Store, clock: FakeClock, listing_id: str, total: int = 5000, watch_id: str = "w1"
) -> AlertDraft:
    """A listing with SECRET in every place that must be wiped."""
    assert FIXTURE.expect is not None
    assert FIXTURE.expect.verdict is not None
    secret = f"SECRET-{listing_id}"
    detail = FIXTURE.listing.model_copy(
        update={
            "listing_id": listing_id,
            "title": f"{secret} 様専用",
            "description": f"{secret} 説明 " * 40,
            "photo_urls": (f"https://example.com/{secret}.jpg",),
        }
    )
    store.save_listing(detail, FilterResult(watch_id=watch_id), "hash", total)
    verdict = FIXTURE.expect.verdict.model_copy(update={"reasons": (secret,)})
    store.save_result(
        JudgeResult(
            listing_id=listing_id,
            watch_id=watch_id,
            stage=ReadStage.FIRST,
            verdict=verdict,
            ai_model="m",
            judged_at=clock.now(),
            cost_micro_usd=1,
        )
    )
    return AlertDraft(
        listing_id=listing_id,
        watch_id=watch_id,
        watch_name="n",
        trigger=AlertTrigger.NEW_LISTING,
        title=detail.title,
        url=detail.url,
        photo_url=detail.photo_urls[0],
        model_id="ags-001",
        model_name="GBA SP",
        decision=DealDecision(
            outcome=Outcome.ALERT,
            classification=Classification(rejected=False, model_id="ags-001", mods=(secret,)),
            total_jpy=total,
            usual=None,
            owner_max_jpy=6000,
            reasons=(DealReason.BELOW_MAX,),
            risks=(secret,),
        ),
        price_jpy=total,
        shipping=detail.shipping,
        judged=True,
        event_at=clock.now(),
        created_at=clock.now(),
    )


def test_a_restart_never_repeats_an_alert(tmp_path: Path) -> None:
    clock, live = FakeClock(), tmp_path / "live"
    store = open_store(live, clock)
    draft = save(store, clock, "m1")
    first = store.create_alert(draft)

    store = open_store(crash(live, "pending"), clock)
    assert store.create_alert(draft) == first
    assert store.pending_alerts() == [first]

    store.mark_sending(first.alert_id, late=True)
    store = open_store(crash(tmp_path / "pending", "sending"), clock)
    assert store.pending_alerts() == []
    assert store.create_alert(draft).state is AlertState.SENDING
    assert [a.alert_id for a in store.unknown_delivery_alerts()] == [first.alert_id]
    with pytest.raises(ValueError, match="sending"):
        store.mark_sending(first.alert_id, late=True)

    store.mark_sent(first.alert_id, 7, clock.now())
    store = open_store(crash(tmp_path / "sending", "sent"), clock)
    assert store.create_alert(draft).state is AlertState.SENT
    assert store.pending_alerts() == store.unknown_delivery_alerts() == []
    record = store.get_record("m1", "w1")
    assert record is not None
    assert (record.alerted_total_jpy, record.alerted_at) == (5000, clock.now())

    other_watch = save(store, clock, "m1", watch_id="w2")
    assert store.create_alert(other_watch).alert_id == first.alert_id

    cheaper = store.create_alert(save(store, clock, "m1", total=4000))
    assert (cheaper.state, cheaper.alert_id != first.alert_id) == (AlertState.PENDING, True)
    store.cancel_alert(cheaper.alert_id)
    assert store.pending_alerts() == []
    with pytest.raises(ValueError, match="cancelled"):
        store.mark_sending(cheaper.alert_id, late=False)


def test_unknown_delivery_holds_back_all_but_a_cheaper_alert(tmp_path: Path) -> None:
    clock = FakeClock()
    store = open_store(tmp_path, clock)
    stuck = store.create_alert(save(store, clock, "m1"))
    store.mark_sending(stuck.alert_id, late=False)
    for total in (5000, 6000):
        assert store.create_alert(save(store, clock, "m1", total)).alert_id == stuck.alert_id
    cheaper = store.create_alert(save(store, clock, "m1", 4000))
    assert store.pending_alerts() == [cheaper]
    store.mark_pending(stuck.alert_id)  # not delivered after all: the cheaper one replaces it
    assert store.pending_alerts() == [cheaper]
    assert store.unknown_delivery_alerts() == []

    save(store, clock, "m2")
    assert store.unalerted("w1") == ["m2"]
    for listing_id in ("m1", "m2", "absent"):
        store.forget(listing_id, "w1")
    assert store.get_record("m1", "w1") is not None
    assert store.get_record("m2", "w1") is None


def test_purge_leaves_nothing_in_the_files(tmp_path: Path) -> None:
    clock, live = FakeClock(), tmp_path / "live"

    def on_disk(folder: Path) -> bytes:
        return b"".join(p.read_bytes() for p in folder.iterdir())

    store = open_store(live, clock)
    for i in range(150):
        alert = store.create_alert(save(store, clock, f"old{i}"))
    store.put_reread(
        RereadEntry(
            listing_id="old1",
            watch_id="w1",
            model_id="ags-001",
            last_total_jpy=1,
            added_at=clock.now(),
            next_read_at=clock.now(),
        ),
        200,
    )
    clock.jump(timedelta(days=30, seconds=1))
    save(store, clock, "young")
    assert b"SECRET-old" in on_disk(live)

    assert store.purge(clock.now()).listings_stripped == 150
    assert b"SECRET-old" not in on_disk(live)
    assert b"SECRET-young" in on_disk(live)
    assert store.get_stored("old1", "w1") is None
    assert store.get_stored("young", "w1") is not None
    assert store.reread_count() == 0
    record, young = store.get_record("old1", "w1"), store.get_record("young", "w1")
    assert record is not None
    assert young is not None
    assert (record.title, young.title) == ("", "SECRET-young 様専用")
    kept = store.get_alert(alert.alert_id)
    assert kept is not None
    assert (kept.photo_url, kept.decision.risks, kept.title) == (None, (), "")
    assert store.purge(clock.now()).listings_stripped == 0


def test_a_watch_edit_is_all_or_nothing_and_ids_are_not_reused(tmp_path: Path) -> None:
    clock = FakeClock()
    store = open_store(tmp_path, clock)
    spec = WatchSpec(name="a", phrases=("a",))
    assert [store.add_watch(spec).watch_id for _ in range(10)][-1] == "w10"
    store.set_watch_state("w10", WatchState.DELETED)
    assert store.add_watch(spec).watch_id == "w11"

    before, revision = store.watches(), store.watches_revision()
    alert = store.create_alert(save(store, clock, "m1"))
    edited = spec.model_copy(update={"max_total_jpy": 5000})
    other = sqlite3.connect(tmp_path / "app.db")
    other.execute(
        "CREATE TRIGGER broken BEFORE UPDATE ON watches_revision"
        " BEGIN SELECT RAISE(ROLLBACK, 'disk trouble'); END"
    )
    with pytest.raises((StoreError, ValueError)):
        store.update_watch("w1", edited, 1)
    with pytest.raises((StoreError, ValueError)):
        store.add_feedback(alert.alert_id, FeedbackKind.MUTE, clock.now())
    assert (store.watches(), store.watches_revision()) == (before, revision)
    assert store.feedback_for(alert.alert_id) == []

    other.execute("DROP TRIGGER broken")
    other.close()
    assert store.update_watch("w1", edited, 1).revision == 2
    assert store.watches_revision() == revision + 1
    with pytest.raises(StaleWatch):
        store.update_watch("w1", spec, 1)
    store.add_feedback(alert.alert_id, FeedbackKind.MUTE, clock.now())
    assert store.watches()[0].state is WatchState.PAUSED
    assert store.watches_revision() == revision + 2


def test_an_unknown_database_is_refused_untouched(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "app.db")
    db.executescript("CREATE TABLE listings (x); PRAGMA user_version = 1;")
    db.close()
    before = (tmp_path / "app.db").read_bytes()
    with pytest.raises(ConfigError, match="version 1"):
        open_store(tmp_path, FakeClock())
    assert (tmp_path / "app.db").read_bytes() == before


def test_a_version_2_database_is_converted_and_sold_titles_follow_the_30_days(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    open_store(tmp_path, clock).close()
    seen = clock.now().isoformat(timespec="microseconds")
    db = sqlite3.connect(tmp_path / "app.db")
    db.executescript("ALTER TABLE sold_samples DROP COLUMN title; PRAGMA user_version = 2;")
    db.execute("INSERT INTO sold_samples VALUES ('m1', 'ags-001', 'normal', 5000, ?)", (seen,))
    db.execute("INSERT INTO sold_samples VALUES ('m2', 'ags-001', 'normal', 900, ?)", (seen,))
    db.commit()
    db.close()

    store = open_store(tmp_path, clock)
    old = store.sold_since("ags-001", PriceKind.NORMAL, clock.now())
    assert [(s.listing_id, s.total_jpy, s.title) for s in old] == [
        ("m1", 5000, None),
        ("m2", 900, None),
    ]
    # Read again: the one that still counts gets its title, the other goes.
    again = old[0].model_copy(update={"title": "SECRET-sold 本体", "total_jpy": 1})
    assert store.add_sold([again]) == 0
    assert store.drop_sold(["m2", "m3"], ["ags-001", "ags-101"]) == 1
    (kept,) = store.sold_since("ags-001", PriceKind.NORMAL, clock.now())
    assert (kept.total_jpy, kept.title) == (5000, "SECRET-sold 本体")

    clock.jump(timedelta(days=30, seconds=1))
    assert store.purge(clock.now()).sold_samples_deleted == 0
    (kept,) = store.sold_since("ags-001", PriceKind.NORMAL, clock.now() - timedelta(days=60))
    assert kept.title == ""  # emptied, and not None: it was checked and still counts
    assert b"SECRET-sold" not in b"".join(p.read_bytes() for p in tmp_path.iterdir())
