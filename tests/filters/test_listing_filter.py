"""The same tests run against the real filter and the fake one."""

from collections.abc import Callable

import pytest
from hypothesis import given
from hypothesis import strategies as st

from contracts.interfaces import ListingFilter
from contracts.matching import reference_result
from contracts.models import (
    DropReason,
    ListingDetail,
    ListingStatus,
    ModKind,
    PriceKind,
    SoldClass,
)
from contracts.packs import Pack, Words
from dealfinder.filters import create_filter
from fakes import FakeFilter, fake_packs, invented_fixtures

BASE = invented_fixtures()["good-gba-sp"].listing
WORDS = Words(
    skip=("充電器のみ",),
    skip_anywhere=("空箱です",),
    fake=("レプリカ",),
    mods_firmware=("CFW",),
    bundle=("ソフト付き",),
    exceptions=("レプリカではありません",),
)
PACKS: dict[str, Pack] = {k: p.model_copy(update={"words": WORDS}) for k, p in fake_packs().items()}


def listing(
    title: str,
    description: str = "",
    price: int = 8000,
    status: ListingStatus = ListingStatus.ON_SALE,
) -> ListingDetail:
    return BASE.model_copy(
        update={"title": title, "description": description, "price_jpy": price, "status": status}
    )


def sold(title: str, price: int = 8000) -> ListingDetail:
    return listing(title, price=price, status=ListingStatus.SOLD)


@pytest.fixture(params=[create_filter, FakeFilter], ids=["real", "fake"])
def f(request: pytest.FixtureRequest) -> ListingFilter:
    make: Callable[[dict[str, Pack]], ListingFilter] = request.param
    return make(PACKS)


def test_unknown_pack_is_a_key_error(f: ListingFilter) -> None:
    for call in (f.check_summary, f.check_detail, f.classify_sold):
        with pytest.raises(KeyError):
            call(listing("GBA SP"), "no-such-pack")


def test_every_invented_fixture(f: ListingFilter) -> None:
    plain = type(f)(fake_packs())  # type: ignore[call-arg]
    for name, fixture in invented_fixtures().items():
        assert fixture.expect is not None
        got = plain.check_detail(fixture.listing, fixture.pack_id)
        assert got == fixture.expect.filter_result, name


# --- Order of drop reasons --------------------------------------------------------------------


def test_drop_reasons_in_order(f: ListingFilter) -> None:
    """Start with everything wrong at once and repair one thing at a time."""
    everything, no_fake = "3DS LL レプリカ 箱のみ", "3DS LL 箱のみ"
    steps = [
        (listing(everything, price=1, status=ListingStatus.SOLD), DropReason.NOT_ON_SALE),
        (listing(everything, price=1), DropReason.PRICE_RANGE),
        (listing(everything), DropReason.FAKE_WORD),
        (listing(no_fake), DropReason.SKIP_WORD),
        (listing("3DS LL 本体"), DropReason.WRONG_MODEL),
        (listing("DSi LL 本体"), None),
    ]
    for item, reason in steps:
        assert f.check_summary(item, "dsi-ll").drop_reason is reason
        assert f.check_detail(item, "dsi-ll").drop_reason is reason


def test_a_listing_being_bought_is_not_on_sale(f: ListingFilter) -> None:
    item = listing("GBA SP", status=ListingStatus.TRADING)
    assert f.check_summary(item, "gba-sp").drop_reason is DropReason.NOT_ON_SALE


def test_price_range_includes_its_ends_and_spans_all_searches() -> None:
    low = PACKS["psp"].searches[0].model_copy(update={"price_min_jpy": 1000, "price_max_jpy": 2000})
    high = low.model_copy(update={"price_min_jpy": 5000, "price_max_jpy": 6000})
    f = create_filter({"psp": PACKS["psp"].model_copy(update={"searches": (low, high)})})
    passes = {
        price: f.check_summary(listing("PSP-3000", price=price), "psp").passed
        for price in (999, 1000, 2000, 2001, 4999, 5000, 6000, 6001)
    }
    assert [p for p, ok in passes.items() if ok] == [1000, 2000, 5000, 6000]


def test_marks_and_model_survive_a_drop(f: ListingFilter) -> None:
    got = f.check_detail(listing("GBA SP ジャンク IPS CFW まとめ", price=1), "gba-sp")
    assert got.drop_reason is DropReason.PRICE_RANGE
    assert (got.model_id, got.junk, got.bundle) == ("ags-001", True, True)
    assert got.mod_kinds == (ModKind.HARDWARE, ModKind.FIRMWARE)
    assert got.matched_words == ("ジャンク", "IPS", "CFW", "まとめ")


# --- check_summary drops only what is certain -------------------------------------------------


@pytest.mark.parametrize(
    ("title", "description", "on_detail"),
    [
        ("GBA SP", "空箱です", DropReason.SKIP_WORD),
        ("GBA SP", "レプリカです", DropReason.FAKE_WORD),
        ("本体", "GBA SPです", None),  # the title names nothing: open it and see
        ("GBA SP 箱のみ欠品", "", None),
        ("GBA SP レプリカではありません", "", None),
        ("GBA SP ジャンク 外装交換 まとめ", "", None),  # marks never drop
    ],
)
def test_summary_lets_the_uncertain_through(
    f: ListingFilter, title: str, description: str, on_detail: DropReason | None
) -> None:
    item = listing(title, description)
    assert f.check_summary(item, "gba-sp").passed  # a ListingDetail's description is not read
    assert f.check_detail(item, "gba-sp").drop_reason is on_detail


_PIECES = st.lists(
    st.sampled_from(
        [
            "DSi LL", "DS LL", "3DS LL", "2DS LL", "箱のみ", "欠品", "傷あり", "充電器のみ",
            "空箱です", "レプリカ", "ではありません", "ジャンク", "まとめ", "買い", "CFW", "IPS",
            "本体", " ", "\n", "✨", "ＤＳｉ", "部品取り",
        ]
    ),
    max_size=8,
).map("".join)  # fmt: skip


@given(title=_PIECES, description=_PIECES, price=st.sampled_from([1, 8000]))
def test_a_summary_drop_is_always_a_detail_drop(title: str, description: str, price: int) -> None:
    f, item = create_filter(PACKS), listing(title, description, price)
    summary, detail = f.check_summary(item, "dsi-ll"), f.check_detail(item, "dsi-ll")
    assert detail == reference_result(PACKS["dsi-ll"], title, description, price)
    if not summary.passed:
        assert not detail.passed


# --- classify_sold ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pack_id", "title", "model_id", "kind"),
    [
        ("gb-micro", "ゲームボーイミクロ 本体", "oxy-001", PriceKind.NORMAL),
        ("gb-micro", "ゲームボーイミクロ ジャンク", "oxy-001", PriceKind.JUNK),
        # An edition counts for itself, wherever its name stands in the title.
        (
            "gb-micro",
            "ゲームボーイミクロ 本体 ファミコンカラー",
            "oxy-001-famicom",
            PriceKind.NORMAL,
        ),
        ("gb-micro", "ファミコンバージョン OXY-001 ジャンク", "oxy-001-famicom", PriceKind.JUNK),
        # Sold for a model other than the one searched for.
        ("psp", "PSP-2000 本体", "psp-2000", PriceKind.NORMAL),
    ],
)
def test_sold_counts_for_the_model_named(
    f: ListingFilter, pack_id: str, title: str, model_id: str, kind: PriceKind
) -> None:
    assert f.classify_sold(sold(title), pack_id) == SoldClass(model_id=model_id, kind=kind)


@pytest.mark.parametrize(
    ("pack_id", "title"),
    [
        ("gba-sp", "GBA SP まとめ"),
        ("gba-sp", "GBA SP ソフト付き"),
        ("gba-sp", "GBA SP 外装交換"),
        ("gba-sp", "GBA SP ＩＰＳ液晶"),
        ("gba-sp", "GBA SP ジャンク IPS"),
        ("vita", "PCH-2000 CFW導入済み"),
        ("gba-sp", "GBA SP AGS-101"),  # variant without a price of its own
        ("gba-sp", "GBA SP 箱のみ"),
        ("gba-sp", "GBA SP レプリカ"),
        ("dsi-ll", "3DS LL 本体"),
        ("psp", "PSP-1000 PSP-2000"),
        ("psp", "ゲーム機 本体"),
        ("psp", ""),
    ],
)
def test_sold_left_out(f: ListingFilter, pack_id: str, title: str) -> None:
    assert f.classify_sold(sold(title), pack_id) is None


def test_only_completed_sales_count(f: ListingFilter) -> None:
    for status in (ListingStatus.ON_SALE, ListingStatus.TRADING):
        assert f.classify_sold(listing("GBA SP", status=status), "gba-sp") is None


def test_sold_ignores_the_poll_price_range_and_the_description(f: ListingFilter) -> None:
    for price in (100, 90_000):
        assert f.classify_sold(sold("GBA SP", price), "gba-sp") is not None
    item = sold("GBA SP").model_copy(update={"description": "ジャンク IPS まとめ"})
    found = f.classify_sold(item, "gba-sp")
    assert found == SoldClass(model_id="ags-001", kind=PriceKind.NORMAL)


# --- Awkward text -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "ＧＢＡ　ＳＰ　本体",
        "✨GBA SP✨本体❗️",
        "🎮GBA\nSP\r\n本体🎮",
        "\u3000\tGBA   SP\n",
        "gba-sp本体",
        "【美品】ｹﾞｰﾑﾎﾞｰｲｱﾄﾞﾊﾞﾝｽSP",  # half-width kana
        "ケ\u3099ームホ\u3099ーイアト\u3099ハ\u3099ンスSP",  # accents as separate characters
    ],
)
def test_awkward_titles_name_the_model(f: ListingFilter, title: str) -> None:
    got = f.check_summary(listing(title), "gba-sp")
    assert (got.passed, got.model_id, got.matched_words) == (True, "ags-001", ())


@pytest.mark.parametrize("title", ["GBA SP🎁箱のみ🎁", "GBA SP\n箱のみ\n傷あり", "GBA SP ｹｰｽのみ"])
def test_awkward_titles_still_drop(f: ListingFilter, title: str) -> None:
    assert f.check_summary(listing(title), "gba-sp").drop_reason is DropReason.SKIP_WORD


@pytest.mark.parametrize("filler", ["とても綺麗です。\n", "✨", " \n\u3000", "g-", "箱のみ欠品 "])
def test_very_long_descriptions_are_read_to_the_end(f: ListingFilter, filler: str) -> None:
    got = f.check_detail(listing("本体", filler * 20_000 + "\nGBA SP ｼﾞｬﾝｸ"), "gba-sp")
    assert (got.passed, got.model_id, got.junk) == (True, "ags-001", True)


@pytest.mark.parametrize("title", ["", " \n", "\x00", "\ud83c", "((([*+?\\"])
def test_empty_or_broken_titles_pass_without_a_model(f: ListingFilter, title: str) -> None:
    # Built without validation: a lone surrogate cannot come from the source, but must not crash.
    got = f.check_summary(listing(title), "gba-sp")
    assert (got.passed, got.model_id) == (True, None)
