import pytest

from contracts.matching import check_names, match_text
from contracts.models import ModKind
from contracts.packs import Pack, Words
from fakes import fake_packs


def pack(pack_id: str, **words: tuple[str, ...]) -> Pack:
    return fake_packs()[pack_id].model_copy(update={"words": Words(**words)})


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
    ],
)
def test_skip_words_in_titles(title: str, skipped: bool) -> None:
    assert bool(match_text(pack("gba-sp", skip=("カバーのみ",)), title).skip) is skipped


def test_skip_words_in_descriptions() -> None:
    p = pack("gba-sp", skip_anywhere=("空箱です",))
    assert not match_text(p, "GBA SP", "充電器は互換品です。箱のみ").skip
    parts = match_text(p, "GBA SP", "部品取りにどうぞ")
    assert not parts.skip
    assert parts.junk
    assert match_text(p, "GBA SP", "空箱です").skip


def test_exceptions_cancel_common_words_only_where_they_stand() -> None:
    p = pack("psp", exceptions=("ダウンロードソフトのみ",))
    assert not match_text(p, "PSP go ダウンロードソフトのみ対応").skip
    assert match_text(p, "PSP go ダウンロードソフトのみ対応 ソフトのみ").skip
    assert match_text(pack("psp"), "PSP go ダウンロードソフトのみ対応").skip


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
    ],
)
def test_marks(text: str, junk: bool, bundle: bool, mods: bool) -> None:
    m = match_text(pack("gba"), "本体", text)
    assert (bool(m.junk), bool(m.bundle), bool(m.mods_hardware)) == (junk, bundle, mods)


def test_firmware_is_not_hardware() -> None:
    from contracts.matching import reference_result

    p = pack("vita", mods_firmware=("CFW", "Enso"))
    assert reference_result(p, "PCH-2000 CFW導入済", "", 9000).mod_kinds == (ModKind.FIRMWARE,)
    assert reference_result(p, "PCH-2000 sensor ok", "", 9000).mod_kinds == ()


@pytest.mark.parametrize(
    ("pack_id", "title", "model_id", "wrong"),
    [
        ("psp", "PSP-1000 本体", "psp-1000", False),
        ("psp", "psp 1000", "psp-1000", False),
        ("psp", "ＰＳＰ１０００", "psp-1000", False),
        ("psp", "PSP-100 ACアダプター", None, False),
        ("psp", "PSP-10001", None, False),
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
    m = match_text(fake_packs()[pack_id], title)
    assert (m.model_id, m.wrong_model) == (model_id, wrong)


def test_title_decides_before_description() -> None:
    p = fake_packs()["psp"]
    assert match_text(p, "PSP-1000", "PSP-3000も出品中").model_id == "psp-1000"
    assert match_text(p, "本体", "型番はPSP-3000").model_id == "psp-3000"


def test_check_names() -> None:
    assert [x for p in fake_packs().values() for x in check_names(p)] == []
    assert check_names(pack("psp", exceptions=("関係ない",)))
    clash = fake_packs()["psp"].model_copy(update={"other_names": ("psp 3000",)})
    assert check_names(clash)
