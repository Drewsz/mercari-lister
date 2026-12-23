"""Hides personal details that follow a pattern in listing text. Names and addresses written in any
other way are missed, so reviewers must read the text too."""

import re

HIDDEN = "[hidden]"
_GAP = r"[\s\-‐‑‒–—―−ー－ｰ]"
_KANJI = r"[一-龥々]"

_PLAIN = re.compile(
    r"[\w.+-]+[@＠][\w-]+\.[\w.-]+"  # e-mail
    r"|(?:LINE|ＬＩＮＥ|ライン)\s*の?\s*(?:ID|ＩＤ|アイディ?ー?)\s*(?:は|[:：])?\s*[@＠]?[\w.\-]{3,}"
    # postcode
    rf"|(?:〒\s*|(?<![\w\-])(?=\d{{3}}{_GAP}\d{{4}}(?![\w\-])))\d{{3}}{_GAP}?\d{{4}}(?!\d)"
    # prefecture, town, number: 〇〇県〇〇市〇〇1-2-3
    rf"|(?:東京都|北海道|大阪府|京都府|{_KANJI}{{2,3}}県)[^\s、。]{{1,20}}?[市区町村郡][^\s、。\d]{{0,20}}"
    rf"\d+(?:{_GAP}\d+|丁目|番地?|号)*"
    # town, number of three parts, without the prefecture
    rf"|{_KANJI}{{1,6}}[市区町村][^\s、。\d]{{1,12}}\d+(?:{_GAP}|丁目)\d+(?:{_GAP}|番地?)\d+号?",
    re.IGNORECASE,
)
_PHONE = re.compile(
    rf"(?<![0-9０-９A-Za-z\-])(?:[+＋]\s*[8８][1１]{_GAP}?(?:[(（][0０][)）])?|[(（]?[0０](?=[(（)）\d]))"
    rf"\d{{1,4}}(?:{_GAP}|[()（）]){{0,2}}\d{{1,4}}(?:{_GAP}|[()（）]){{0,2}}\d{{3,4}}(?!\d)"
)
_BUYER = re.compile(
    r"([^\s、。!！・■□◆★【】「」()（）\[\]]{1,20})"
    r"((?:様|さま)\s*(?:専用|専門|リクエスト|\s|$)|(?:さん|ちゃん)\s*(?:専用|リクエスト))"
)
# Words that end in 様 without naming anybody: 仕様 (version), 模様 (pattern), お客様...
_NOT_NAMES = (
    "仕", "模", "お客", "皆", "王", "神", "殿", "同", "多", "有", "左", "異", "各", "奥", "嬢",
    "姫", "購入者", "落札者", "出品者", "業者", "みな", "お子", "赤", "お母", "お父",
)  # fmt: skip


def hide_text(text: str) -> str:
    text = _PLAIN.sub(HIDDEN, text)
    text = _PHONE.sub(_phone, text)
    return _BUYER.sub(_buyer, text)


def _phone(found: re.Match[str]) -> str:
    digits = sum(c.isdigit() for c in found[0])
    wanted = (11, 12, 13) if found[0][0] in "+＋" else (10, 11)
    return HIDDEN if digits in wanted else found[0]


def _buyer(found: re.Match[str]) -> str:
    return found[0] if found[1].endswith(_NOT_NAMES) else HIDDEN + found[2]
