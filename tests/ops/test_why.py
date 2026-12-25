"""The read-only look at what was set aside, on the real database."""

from datetime import timedelta
from pathlib import Path

from contracts.models import AsideReason, SetAside, WatchSpec
from dealfinder.ops.why import of_listing, of_watch
from dealfinder.store import Lookup, create_store
from fakes import FakeClock, fake_config


def test_why_lists_the_cheapest_first_and_purge_forgets(tmp_path: Path) -> None:
    clock, storage = FakeClock(), fake_config(tmp_path).storage
    store = create_store(storage, clock)
    watch_id = store.add_watch(WatchSpec(name="Lens", phrases=("XQ100",))).watch_id

    def aside(number: str, price: int, reason: AsideReason, detail: str) -> SetAside:
        return SetAside(
            listing_id=number,
            watch_id=watch_id,
            title=f"XQ100 {number}",
            price_jpy=price,
            reason=reason,
            detail=detail,
            limit_jpy=7_000 if reason is AsideReason.TOO_DEAR else None,
            at=clock.now(),
        )

    store.set_aside(
        [
            aside("m2", 9_000, AsideReason.TOO_DEAR, "above the price worth a page"),
            aside("m1", 3_000, AsideReason.FILTER, "skip_word: 箱のみ"),
        ]
    )
    store.set_aside([aside("m2", 8_000, AsideReason.TOO_DEAR, "above the price worth a page")])
    look = Lookup(storage.db_path)
    text = of_watch(look, watch_id, None, 30)
    assert text.index("m1 ") < text.index("m2 ")
    assert "8,000 yen" in text
    assert "9,000" not in text
    assert "compared with 7,000 yen" in text
    assert "m1 " not in of_watch(look, watch_id, AsideReason.TOO_DEAR, 30)
    assert "skip_word" in of_listing(look, "m1")
    assert "no search" in of_listing(look, "m9")
    look.close()

    clock.jump(timedelta(days=31))
    store.purge(clock.now())
    assert store.asides(watch_id=watch_id) == []
    store.close()
