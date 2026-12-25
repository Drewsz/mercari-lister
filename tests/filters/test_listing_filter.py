"""The matching rules are tested in tests/contracts. Here: edits, and what reaches a median."""

from pathlib import Path

import pytest

from contracts.interfaces import ListingFilter
from contracts.models import DropReason, ListingDetail, ListingStatus, PriceKind, SoldClass
from dealfinder.filters import create_filter
from fakes import World, invented_fixtures, make_world


@pytest.fixture
def w(tmp_path: Path) -> World:
    return make_world(tmp_path)


@pytest.fixture
def f(w: World) -> ListingFilter:
    return create_filter(w.targets)


def listing(title: str, **changes: object) -> ListingDetail:
    base = invented_fixtures()["good-gba-sp"].listing
    return base.model_copy(update={"title": title, "description": "", **changes})


def test_every_invented_fixture(w: World, f: ListingFilter) -> None:
    for name, fixture in invented_fixtures().items():
        assert fixture.expect is not None
        got = f.check_detail(fixture.listing, w.watch_ids[fixture.group])
        want = fixture.expect.filter
        assert got.drop_reason == want.drop_reason, name
        if got.passed:
            model = got.watch_id if want.model_id == fixture.group else want.model_id
            found = (got.model_id, got.junk, got.mods, got.bundle)
            assert found == (model, want.junk, want.mods, want.bundle), name


def test_an_edit_counts_at_once(w: World, f: ListingFilter) -> None:
    lens = w.watch_ids["lens"]
    item = listing("Canon EF 50mm F1.8 並品", price_jpy=8000)
    assert f.check_summary(item, lens).passed
    watch = w.targets.watch(lens)
    assert watch is not None
    spec = watch.spec.model_copy(update={"exclude": ("並品",)})
    w.store.update_watch(lens, spec, watch.revision)
    assert f.check_summary(item, lens).drop_reason is DropReason.SKIP_WORD
    assert f.check_detail(item, lens).drop_reason is DropReason.SKIP_WORD


def test_an_unknown_watch_is_a_key_error(f: ListingFilter) -> None:
    for call in (f.check_summary, f.check_detail, f.classify_sold):
        with pytest.raises(KeyError):
            call(listing("GBA SP"), "w999")


def test_summary_does_not_read_the_description(w: World, f: ListingFilter) -> None:
    item = listing("GBA SP", description="ジャンク")
    assert not f.check_summary(item, w.watch_ids["gba-sp"]).junk
    assert f.check_detail(item, w.watch_ids["gba-sp"]).junk


@pytest.mark.parametrize(
    ("group", "title", "counts_as"),
    [
        ("gb-micro", "ゲームボーイミクロ 本体", ("oxy-001", PriceKind.NORMAL)),
        ("gb-micro", "ゲームボーイミクロ 本体 ジャンク", ("oxy-001", PriceKind.JUNK)),
        (
            "gb-micro",
            "ゲームボーイミクロ 本体 ファミコンカラー",
            ("oxy-001-famicom", PriceKind.NORMAL),
        ),
        # The title must offer the unit: games and accessories carry the product's name too.
        ("gb-micro", "ゲームボーイミクロ ブラック", None),
        ("gb-micro", "OXY-001 ブラック", ("oxy-001", PriceKind.NORMAL)),
        ("gb-micro", "OXY-001 充電器", None),
        ("gb-micro", "OXY-001 本体 充電器付き", ("oxy-001", PriceKind.NORMAL)),
        ("gb-micro", "ゲームボーイミクロ 本体 3台", None),  # a lot
        ("gba-sp", "GBA SP AGS−101", None),  # a variant without its own price, odd dash
        ("gba-sp", "GBA SP まとめ", None),
        ("gba-sp", "GBA SP 2台セット", None),
        ("gba-sp", "GBA SP IPS液晶", None),
        ("gba-sp", "GBA SP 箱のみ", None),
        ("psp", "PSP-1000 PSP-2000", None),
    ],
)
def test_what_reaches_a_median(
    w: World, f: ListingFilter, group: str, title: str, counts_as: tuple[str, PriceKind] | None
) -> None:
    want = counts_as and SoldClass(model_id=counts_as[0], kind=counts_as[1])
    sold = listing(title, status=ListingStatus.SOLD)
    assert f.classify_sold(sold, w.watch_ids[group]) == want
    assert f.classify_sold(listing(title), w.watch_ids[group]) is None  # still on sale
