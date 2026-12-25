"""How words and names match. The samples happen to come from several kinds of product."""

import pytest

from contracts.matching import (
    check_names,
    classify_sold,
    extras_in,
    filter_listing,
    looks_like_extra,
    lot_size,
    match_text,
    plain_target,
)
from contracts.models import DropReason, ListingStatus, PriceKind, SaleFormat, WatchSpec
from contracts.packs import Extra, Pack, Target, Words
from contracts.watches import make_target
from fakes import fake_packs, invented_fixtures


def pack(pack_id: str, **words: object) -> Pack:
    return fake_packs()[pack_id].model_copy(update={"words": Words.model_validate(words)})


def target(pack_id: str, **words: object) -> Target:
    return plain_target(pack(pack_id, **words) if words else fake_packs()[pack_id])


@pytest.mark.parametrize(
    ("title", "skipped"),
    [
        ("GBA SP 箱のみ", True),
        ("GBA SP 空箱のみ", True),
        ("GBA SP 箱のみ 傷あり", True),
        ("GBA SP 箱のみ傷みあり", False),
        ("GBA SP 箱のみ欠品", False),
        ("GBA SP 箱のみ欠品 説明書のみ", True),
        ("GBA SP 部品取り", True),
        ("GBA SP 電池カバーのみ欠品", False),
        ("GBA SP 電池カバーのみ", True),
        ("GBA SP 本体と箱のみ", False),
        ("GBA SP 本体・説明書のみ", False),
        ("GBA SP 箱と説明書のみ", True),
    ],
)
def test_skip_words_in_titles(title: str, skipped: bool) -> None:
    assert bool(match_text(target("gba-sp", skip=("カバーのみ",)), title).skip) is skipped


def test_skip_words_in_descriptions() -> None:
    p = target("gba-sp", skip_anywhere=("空箱です",))
    assert not match_text(p, "GBA SP", "充電器は互換品です。箱のみ").skip
    parts = match_text(p, "GBA SP", "部品取りにどうぞ")
    assert not parts.skip
    assert parts.junk
    assert match_text(p, "GBA SP", "空箱です").skip


def test_exceptions_cancel_common_words_only_where_they_stand() -> None:
    p = target("psp", skip=("ソフトのみ",), exceptions=("ダウンロードソフトのみ",))
    assert not match_text(p, "PSP go ダウンロードソフトのみ対応").skip
    assert match_text(p, "PSP go ダウンロードソフトのみ対応 ソフトのみ").skip
    assert match_text(target("psp"), "PSP go ダウンロードソフトのみ対応").skip


@pytest.mark.parametrize(
    ("text", "junk", "bundle", "mods"),
    [
        ("ジャンク", True, False, False),
        ("ジャンクではありません", False, False, False),
        ("ジャンクではありません。付属の充電器はジャンク", True, False, False),
        ("ソフトまとめ", False, True, False),
        ("まとめ買い割引あり", False, False, False),
        ("バックライト", False, False, False),
        ("バックライト化", False, False, True),
        ("ＩＰＳ液晶", False, False, True),
        ("chips", False, False, False),
        ("ジャン\u200bク", True, False, False),
        ("ジャンクではございません", False, False, False),
    ],
)
def test_marks(text: str, junk: bool, bundle: bool, mods: bool) -> None:
    m = match_text(target("gba"), "本体", text)
    assert (bool(m.junk), bool(m.bundle), bool(m.mods)) == (junk, bundle, mods)


def test_the_pack_names_its_kinds_of_mods() -> None:
    p = target("vita", mods={"hardware": ["IPS"], "firmware": ["CFW", "Enso"]})
    assert match_text(p, "PCH-2000 CFW導入済").mods == {"firmware": ("CFW",)}
    assert match_text(p, "PCH-2000 sensor ok").mods == {}


def test_accessories_count_only_without_a_unit() -> None:
    p = target("headphones", accessory=("ケース",))
    assert match_text(p, "WH-1000XM4 ケース 純正").skip
    assert not match_text(p, "WH-1000XM4 本体 ケース").skip
    assert not match_text(p, "WH-1000XM4 ケース付き").skip


@pytest.mark.parametrize(
    ("title", "late"),
    [
        ("WH-1000XM4", False),
        ("WH-1000XM4 ケース", True),
        ("WH-1000XM4 ケース付き", False),
        ("ソニーヘッドホン 本体", False),
        ("ソニーヘッドホン ジャンク", False),
        ("ソニーヘッドホン 箱付き", True),
        ("デジタルカメラ 本体 動作品", True),
    ],
)
def test_what_is_hardly_the_product_is_opened_late(title: str, late: bool) -> None:
    p = fake_packs()["headphones"].model_copy(update={"search_names": ("ソニーヘッドホン",)})
    assert looks_like_extra(plain_target(p), title) is late


def test_family_name_saves_from_wrong_model() -> None:
    p = plain_target(fake_packs()["gba"].model_copy(update={"family_names": ("ゲームボーイ",)}))
    assert match_text(p, "ゲームボーイアドバンスSP").wrong_model
    both = match_text(p, "ゲームボーイ ゲームボーイアドバンスSP")
    assert (both.wrong_model, both.model_id) == (False, None)


def test_only_fixed_prices_pass() -> None:
    listing = invented_fixtures()["good-headphones"].listing
    for sale, reason in [
        (SaleFormat.FIXED_PRICE, None),
        (SaleFormat.AUCTION, DropReason.NOT_FIXED_PRICE),
        (SaleFormat.UNKNOWN, DropReason.NOT_FIXED_PRICE),
    ]:
        item = listing.model_copy(update={"sale_format": sale})
        assert filter_listing(target("headphones"), item).drop_reason is reason


@pytest.mark.parametrize(
    ("pack_id", "title", "model_id", "wrong"),
    [
        ("psp", "PSP-1000 本体", "psp-1000", False),
        ("psp", "psp 1000", "psp-1000", False),
        ("psp", "ＰＳＰ１０００", "psp-1000", False),
        ("psp", "PSP-100 ACアダプター", None, False),
        ("psp", "PSP-10001", None, False),
        ("psp", "PSP−1000", "psp-1000", False),
        ("psp", "PSPー1000", "psp-1000", False),
        ("psp", "PSP-1000① 本体", "psp-1000", False),
        ("psp", "PSP 1000円", None, False),
        ("psp", "PSP-1000 PSP-2000", None, False),
        ("dsi-ll", "DS LL ブラウン", "utl-001", False),
        ("dsi-ll", "3DS LL 本体", None, True),
        ("dsi-ll", "3DSLL 本体", None, True),
        ("dsi-ll", "DSi LL と 3DS LL", "utl-001", False),
        ("gba", "ゲームボーイアドバンス", "agb-001", False),
        ("gba", "ゲームボーイアドバンス SP", None, True),
        ("gb-classic", "ゲームボーイカラー", None, True),
        ("gb-classic", "ゲームボーイ", "dmg-01", False),
        ("gba-sp", "GBA SP AGS-101", "ags-101", False),
        ("gb-micro", "ゲームボーイミクロ ファミコンカラー", "oxy-001-famicom", False),
    ],
)
def test_models(pack_id: str, title: str, model_id: str | None, wrong: bool) -> None:
    m = match_text(target(pack_id), title)
    assert (m.model_id, m.wrong_model) == (model_id, wrong)


def test_title_decides_before_description() -> None:
    p = target("psp")
    assert match_text(p, "PSP-1000", "PSP-3000も出品中").model_id == "psp-1000"
    assert match_text(p, "本体", "型番はPSP-3000").model_id == "psp-3000"


def test_check_names() -> None:
    assert [x for p in fake_packs().values() for x in check_names(p)] == []
    assert check_names(pack("psp", exceptions=("関係ない",)))
    clash = fake_packs()["psp"].model_copy(update={"other_names": ("psp 3000",)})
    assert check_names(clash)


def test_a_watch_for_a_box_is_not_dropped_by_the_common_words() -> None:
    def skipped(phrase: str, title: str) -> bool:
        target = make_target("w1", WatchSpec(name="x", phrases=(phrase,)), None)
        return bool(match_text(target, title).skip)

    assert not skipped("Leica M6 箱のみ", "Leica M6 箱のみ 美品")
    assert skipped("Leica M6", "Leica M6 箱のみ 美品")
    assert skipped("Leica M6 箱のみ", "Leica M6 説明書のみ")


@pytest.mark.parametrize(
    ("description", "as_is"),
    [
        ("動作確認済みです。古い物なのでジャンク扱いでお願いします", True),
        ("完動品ですが現状品としてご理解ください", True),
        ("動作します", False),  # no junk mark at all
        ("ジャンク品です。動作未確認", False),
        ("ジャンク品です。部品取りにどうぞ", False),
        ("動作確認済みですが液晶難ありのためジャンク", False),
        ("訳あり品です。ジャンク扱い", False),
    ],
)
def test_only_words_that_may_mean_no_returns_make_a_junk_mark_as_is(
    description: str, as_is: bool
) -> None:
    listing = invented_fixtures()["good-gba-sp"].listing
    found = filter_listing(
        target("gba-sp"), listing.model_copy(update={"description": description})
    )
    assert found.as_is is as_is
    assert found.junk or not as_is
    headed = listing.model_copy(update={"title": "GBA SP 本体 ジャンク"})
    assert not filter_listing(target("gba-sp"), headed).as_is  # in the title it is meant


@pytest.mark.parametrize(
    ("title", "units"),
    [
        ("X 本体 3台 まとめ", 3),
        ("X ２台セット", 2),
        ("X 12台", 12),
        ("X 2台目です", 1),
        ("X 本体", 1),
    ],
)
def test_lot_size(title: str, units: int) -> None:
    assert lot_size(title) == units


@pytest.mark.parametrize(
    ("title", "counts"),
    [
        ("充電スタンド 純正 動作品", True),
        ("充電スタンド ジャンク", True),
        ("充電スタンド 2台", False),  # a lot
        ("充電スタンド ケーブルなし", False),  # its own skip word: not complete
        ("WH-1000XM4 本体 充電スタンド", False),  # the product is in it: neither's price
        ("充電スタンド 箱のみ", False),
    ],
)
def test_an_extra_has_a_usual_price_of_its_own(title: str, counts: bool) -> None:
    stand = Extra(
        id="stand",
        name="charging stand",
        names=("充電スタンド",),
        sold_keywords="充電スタンド",
        skip=("ケーブルなし",),
        cites=("src-a",),
    )
    with_stand = plain_target(fake_packs()["headphones"].model_copy(update={"extras": (stand,)}))
    listing = invented_fixtures()["good-headphones"].listing
    sold = listing.model_copy(update={"title": title, "status": ListingStatus.SOLD})
    found = classify_sold(with_stand, sold)
    assert (found is not None and found.model_id == "stand") is counts
    if "ジャンク" in title:
        assert found is not None
        assert found.kind is PriceKind.JUNK
    assert extras_in(with_stand, title) == ("stand",)
