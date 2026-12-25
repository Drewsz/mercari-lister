"""How words and names match listing text. Real code, shared by the filters package and by the
check of `packs/<id>.cases.jsonl`, so that both always agree.

Preparing: listing text, words and names are normalised: invisible characters removed, NFKC
(full-width letters and digits become ordinary ones), lower case, every dash a plain hyphen, runs
of white space one space. A circled number (①) is kept apart from the digits before it.

Edges: a word or name that starts or ends with a Latin letter does not match inside a longer Latin
word, and one that starts or ends with a digit does not match inside a longer number, nor, for
names, directly before 円. "AB" is not in "cable"; "X-100" is not in "X-1000" or "X 100円".
Japanese has no such edge: 箱のみ is in 空箱のみ.

WORDS match exactly as written, spaces included.
NAMES (model_number, aliases, other_names, family_names, a watch's phrases) ignore spaces,
hyphens, underscores and ・ between characters: "X-3000" also matches "X 3000" and "x3000".

Cancelling: a match is dropped if it lies wholly inside an occurrence of an exception phrase.
Other occurrences of the same word still count. There is no other handling of negation: if a
negated wording matters, it must be listed as an exception. On top of that, a skip word ending in
のみ ("only") is cancelled when a word from ONLY_IS_ABOUT_A_FLAW follows it with nothing in
between, or when 本体 and one of と 、 , ・ & + / stand directly before it:

    箱のみ                     skipped
    箱のみ 傷あり              skipped (the space ends the phrase: a box, with scratches)
    箱のみ傷あり, 箱のみ欠品   kept
    本体と箱のみ               kept (unit and box, nothing else)
    箱と説明書のみ             skipped
    ジャンクではありません     not junk (common exception)

Names: the longest match wins. A name lying inside a longer matched name does not count, whichever
list the longer one is from: with "Z3 LL" in other_names, the alias "3 LL" is not found in it.

Which model: the title decides if it names any; otherwise the description does. A variant beats
its own base model. If more than one model is still left, the answer is None. If the title names
only other_names, the listing is WRONG_MODEL, unless it also has a family name. Names in
other_names never drop from a description.

A watch without a pack has one model, and a text names it if it has every word of one phrase, in
any order, each matched like a name: "Sony WH-1000XM4" fits "WH1000XM4 ヘッドホン SONY". A title
without them is not dropped; its model_id is null and the judge decides.

Sold listings (classify_sold) are held to more, because nobody reads them and each one moves a
usual price. With a pack, the title must offer the unit: it says 本体 or 動作品, or gives a model
number; and if it names something sold beside the product (a cable, a game, a spare part) it
must say 本体 or 動作品 all the same. A lot ("3台") is never a sample.

    X-100 本体 ケーブル付      counts
    X-100 ブラック             counts (the number is said of units)
    X-100 ケーブル             left out
    エックス ブラック          left out, if "エックス" is only an alias: games are named so too
    X-100 本体 2台             left out
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache

from contracts.models import (
    DropReason,
    FilterResult,
    ItemCondition,
    ListingDetail,
    ListingStatus,
    ListingSummary,
    Model,
    PriceKind,
    SaleFormat,
    SellerRating,
    Shipping,
    SoldClass,
)
from contracts.packs import (
    AS_IS_WORDS,
    COMMON_WORDS,
    FLAW_WORDS,
    ONLY_IS_ABOUT_A_FLAW,
    UNIT_WORDS,
    Extra,
    Pack,
    PackCase,
    Target,
    Words,
)

_SEPARATORS = r"[\s\-_・]*"
_INVISIBLE = dict.fromkeys((0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))
_DASHES = str.maketrans(dict.fromkeys("‐‑‒–—―−", "-"))
_CIRCLED = re.compile("([\u2460-\u249b\u24ea-\u24ff\u2776-\u2793])")
_UNIT_AND = re.compile(r"本体 ?[と、,・&+/] ?$")
Span = tuple[int, int]


def normalise(text: str) -> str:
    text = _CIRCLED.sub(r" \1 ", text.translate(_INVISIBLE))
    text = unicodedata.normalize("NFKC", text).lower().translate(_DASHES)
    text = re.sub(r"(?<=[a-z])ー(?=[0-9])", "-", text)  # the long-vowel mark typed as a hyphen
    return re.sub(r"\s+", " ", text).strip()


@lru_cache(maxsize=8192)
def _pattern(phrase: str, *, is_name: bool) -> re.Pattern[str]:
    core = normalise(phrase)
    if is_name:
        core = re.sub(_SEPARATORS, "", core)
    if not core:
        raise ValueError(f"empty word or name: {phrase!r}")
    body = (_SEPARATORS if is_name else "").join(re.escape(c) for c in core)

    def edge(char: str) -> str:
        return "[0-9]" if re.match("[0-9]", char) else "[a-z]" if re.match("[a-z]", char) else ""

    before, after = edge(core[0]), edge(core[-1])
    if is_name and after == "[0-9]":
        after = "[0-9円]"
    return re.compile(
        (f"(?<!{before})" if before else "") + body + (f"(?!{after})" if after else "")
    )


def _spans(text: str, phrase: str, *, is_name: bool = False) -> list[Span]:
    return [m.span() for m in _pattern(phrase, is_name=is_name).finditer(text)]


def _inside(span: Span, others: Iterable[Span]) -> bool:
    return any(a <= span[0] and span[1] <= b for a, b in others)


def _words_in(text: str, words: Sequence[str], cancelled: Sequence[Span]) -> list[str]:
    return [w for w in words if any(not _inside(s, cancelled) for s in _spans(text, w))]


_FLAWS = tuple(normalise(f) for f in ONLY_IS_ABOUT_A_FLAW)


def _skips_in(text: str, words: Sequence[str], cancelled: Sequence[Span]) -> list[str]:
    def counts(word: str, span: Span) -> bool:
        if _inside(span, cancelled):
            return False
        if not word.endswith("のみ"):
            return True
        return not (text.startswith(_FLAWS, span[1]) or _UNIT_AND.search(text[: span[0]]))

    return [w for w in words if any(counts(w, s) for s in _spans(text, w))]


def _names_in(text: str, target: Target, cancelled: Sequence[Span]) -> tuple[set[str], bool]:
    """(model ids named, whether the text names only products from other_names)."""
    if target.phrases:

        def has(word: str) -> bool:
            return any(not _inside(s, cancelled) for s in _spans(text, word, is_name=True))

        words = [[w for w in p.split() if any(map(str.isalnum, w))] for p in target.phrases]
        fits = any(all(has(w) for w in phrase) for phrase in words if phrase)
        return ({target.models[0].id} if fits else set()), False
    names = [(n, m.id) for m in target.models for n in (m.model_number, *m.aliases)]
    names += [(n, "other") for n in target.other_names]
    names += [(n, "family") for n in target.family_names]
    hits = [
        (s, who)
        for name, who in names
        for s in _spans(text, name, is_name=True)
        if not _inside(s, cancelled)
    ]
    longest = {who for s, who in hits if not any(o != s and _inside(s, (o,)) for o, _ in hits)}
    ids = {m.id for m in target.models if m.id in longest}
    bases = {m.variant_of for m in target.models if m.id in ids}
    return ids - bases, "other" in longest and not ids and "family" not in longest


class TextMatch(Model):
    skip: tuple[str, ...]
    fake: tuple[str, ...]
    junk: tuple[str, ...]
    mods: dict[str, tuple[str, ...]]  # kind -> words found; kinds without any are left out
    bundle: tuple[str, ...]
    model_id: str | None
    wrong_model: bool
    as_is: bool = False  # see FilterResult.as_is

    @property
    def words(self) -> tuple[str, ...]:
        mods = [w for found in self.mods.values() for w in found]
        return tuple(dict.fromkeys((*self.fake, *self.skip, *self.junk, *mods, *self.bundle)))


def match_text(target: Target, title: str, description: str = "") -> TextMatch:
    """Everything a target's words and names say about one text. Leave `description` empty for a
    search result."""
    words = COMMON_WORDS.plus(target.words)
    head, body = normalise(title), normalise(description)
    head_off = [s for e in words.exceptions for s in _spans(head, e)]
    body_off = [s for e in words.exceptions for s in _spans(body, e)]

    def anywhere(group: Sequence[str]) -> tuple[str, ...]:
        found = _words_in(head, group, head_off) + _words_in(body, group, body_off)
        return tuple(dict.fromkeys(found))

    # A watch may be for the very thing others skip ("... 箱のみ"): its own search words never skip.
    asked = " / ".join(normalise(p) for p in target.phrases)
    skip_title, skip_anywhere = (
        tuple(w for w in group if normalise(w) not in asked)
        for group in (words.skip, words.skip_anywhere)
    )
    skip = _skips_in(head, (*skip_title, *skip_anywhere, *target.exclude), head_off)
    skip += _skips_in(body, skip_anywhere, body_off)
    if not any(_spans(head, u) for u in UNIT_WORDS):
        skip += _words_in(head, words.accessory, head_off)
    junk = (*anywhere(words.junk), *_words_in(body, words.junk_in_description, body_off))
    ids, wrong_model = _names_in(head, target, head_off)
    if not ids and not wrong_model:
        ids, _ = _names_in(body, target, body_off)
    mods = {kind: found for kind, group in words.mods.items() if (found := anywhere(group))}
    # In the title the seller means it: of the units so headed that were read, all had a fault.
    flawed = any(_spans(text, w) for text in (head, body) for w in FLAW_WORDS)
    headed = bool(_words_in(head, words.junk, head_off))
    return TextMatch(
        as_is=bool(junk) and not flawed and not headed and all(w in AS_IS_WORDS for w in junk),
        skip=tuple(dict.fromkeys(skip)),
        fake=anywhere(words.fake),
        junk=tuple(dict.fromkeys(junk)),
        mods=mods,
        bundle=anywhere(words.bundle),
        model_id=next(iter(ids)) if len(ids) == 1 else None,
        wrong_model=wrong_model,
    )


_EXTRAS = tuple(
    normalise(w)
    for w in (
        "ソフト", "カセット", "攻略", "ケース", "フィルム", "アダプタ", "充電器", "バッテリー",
        "メモリー", "説明書", "カバー", "ポーチ", "ぬいぐるみ", "カード", "フィギュア", "サントラ",
        "CD", "DVD", "コントローラ", "リモコン", "ケーブル", "キーホルダー", "ガイド",
        "電池レス", "FRAM", "シェル", "プレート", "パーツ", "ボタン", "シール", "タッチペン",
        "スティック", "スタンド", "ホルダー", "モジュール", "パネル",
    )
)  # fmt: skip
# "付" and "セット" are said of games too ("箱付き"). These are said of the unit itself.
_THE_UNIT = tuple(normalise(w) for w in ("本体", "動作品"))


def looks_like_extra(target: Target, title: str) -> bool:
    """A title by which this is hardly the product: it names something sold beside it, or no model
    and no unit, or nothing that was searched for. It is only opened later, never dropped: some
    sellers write the title badly. Of 1,114 listings opened by 2026-12-25 this holds back half, and
    with them 11 of the 341 units. Without a pack the watch may be for just such a thing, so
    nothing looks like an extra."""
    if target.phrases:
        return False
    text = normalise(title)
    if _names_in(text, target, ())[0]:
        unit = any(_spans(text, u) for u in UNIT_WORDS)
        return not unit and any(_spans(text, w) for w in _EXTRAS)
    if not any(_spans(text, name, is_name=True) for name in _searched(target)):
        return True
    junk = COMMON_WORDS.plus(target.words).junk
    return not any(_spans(text, w) for w in (*_THE_UNIT, *junk))


def _searched(target: Target) -> set[str]:
    """Its names, and what its searches ask for without the words for a unit."""
    names = (
        " ".join(w for w in s.keywords.split() if normalise(w) not in _THE_UNIT)
        for s in target.searches
    )
    return {n for n in (*names, *target.family_names, *target.search_names) if n}


def _condition_ok(target: Target, condition: ItemCondition) -> bool:
    wanted = target.rules.conditions
    return not wanted or condition is ItemCondition.UNKNOWN or condition in wanted


def _rating_ok(target: Target, rating: SellerRating | None) -> bool:
    """A page that shows no rating passes; a seller without reviews does not."""
    least = target.rules.min_seller_stars
    return least is None or rating is None or (rating.reviews > 0 and rating.stars >= least)


def filter_listing(
    target: Target, listing: ListingSummary, *, title_only: bool = False
) -> FilterResult:
    """The answer the filters package must give. A ListingDetail is judged with its description
    and seller rating, unless `title_only` (check_summary) asks for what a search result shows."""
    detail = listing if isinstance(listing, ListingDetail) and not title_only else None
    m = match_text(target, listing.title, detail.description if detail else "")
    in_range = any(s.price_min_jpy <= listing.price_jpy <= s.price_max_jpy for s in target.searches)
    checks = (
        (listing.status is not ListingStatus.ON_SALE, DropReason.NOT_ON_SALE),
        (listing.sale_format is not SaleFormat.FIXED_PRICE, DropReason.NOT_FIXED_PRICE),
        (not in_range, DropReason.PRICE_RANGE),
        (not _condition_ok(target, listing.condition), DropReason.CONDITION),
        (detail and not _rating_ok(target, detail.seller_rating), DropReason.SELLER_RATING),
        (m.fake, DropReason.FAKE_WORD),
        (m.skip, DropReason.SKIP_WORD),
        (m.wrong_model, DropReason.WRONG_MODEL),
    )
    return FilterResult(
        watch_id=target.watch_id,
        drop_reason=next((reason for failed, reason in checks if failed), None),
        model_id=m.model_id,
        junk=bool(m.junk),
        mods=tuple(m.mods),
        bundle=bool(m.bundle),
        as_is=m.as_is,
        matched_words=m.words,
    )


# Spare parts. With _EXTRAS, what a sold title may name only beside the unit.
_SPARES = tuple(
    normalise(w)
    for w in ("スクリーン", "レンズ", "基板", "交換用", "修理用", "電池蓋", "電池カバーのみ")
)
_LOT = re.compile(r"(?<![0-9])([2-9]|[1-9][0-9]) ?台(?!目)")


def lot_size(title: str) -> int:
    """How many units a title offers, by the counter for machines: "3台" is 3, "2台目" (my second
    one) is 1. Only a hint: the judge counts what is really there."""
    return max((int(n) for n in _LOT.findall(normalise(title))), default=1)


def extras_in(target: Target, title: str) -> tuple[str, ...]:
    """Ids of the target's extras that a title names."""
    text = normalise(title)
    return tuple(e.id for e in target.extras if _names(text, e))


def _names(text: str, extra: Extra) -> bool:
    return any(_spans(text, name, is_name=True) for name in extra.names)


def _offers_unit(target: Target, text: str) -> bool:
    """The rule for sold titles in the docstring of this module."""
    if any(_spans(text, u) for u in _THE_UNIT):
        return True
    if any(_spans(text, w) for w in (*_EXTRAS, *_SPARES)):
        return False
    return any(_spans(text, m.model_number, is_name=True) for m in target.models)


def classify_sold(target: Target, listing: ListingSummary) -> SoldClass | None:
    """What a sold listing counts as for usual prices; None = leave it out. The price range is not
    applied (it would bias the median), nor anything else the owner asks for: the price belongs to
    the model, and other watches may share it. Only a watch without a pack uses `exclude` here,
    because nothing else describes its product; and only with a pack must the title offer the
    unit, because such a watch may be for anything. A title that names one of Target.extras and no
    model is a sample for that extra's own usual price."""
    if (
        listing.status is not ListingStatus.SOLD
        or listing.sale_format is not SaleFormat.FIXED_PRICE
        or lot_size(listing.title) > 1
    ):
        return None
    if target.pack_id is not None:
        target = target.model_copy(update={"exclude": ()})
    m = match_text(target, listing.title)
    if m.model_id is None:
        return _sold_extra(target, listing.title)
    if m.fake or m.skip or m.wrong_model or m.bundle or m.mods:
        return None
    if extras_in(target, listing.title):  # worth more than the unit alone
        return None
    if target.price_model(m.model_id) != m.model_id:
        return None
    if target.pack_id is not None and not _offers_unit(target, normalise(listing.title)):
        return None
    return SoldClass(model_id=m.model_id, kind=PriceKind.JUNK if m.junk else PriceKind.NORMAL)


def _sold_extra(target: Target, title: str) -> SoldClass | None:
    """The pack's skip words are about the product, and some of them say "this add-on only": here
    the extra's own list takes their place."""
    text = normalise(title)
    named = [e for e in target.extras if _names(text, e)]
    if len(named) != 1:
        return None
    its = target.words
    own = Words(skip=named[0].skip, fake=its.fake, junk=its.junk, exceptions=its.exceptions)
    m = match_text(target.model_copy(update={"words": own}), title)
    if m.fake or m.skip or m.bundle or m.wrong_model:
        return None
    return SoldClass(model_id=named[0].id, kind=PriceKind.JUNK if m.junk else PriceKind.NORMAL)


def plain_target(pack: Pack) -> Target:
    """A watch on this pack that asks for nothing else."""
    shared = {k: getattr(pack, k) for k in Target.model_fields if k in Pack.model_fields}
    return Target(**shared, watch_id=pack.id, pack_id=pack.id)


def check_names(pack: Pack) -> list[str]:
    """Mistakes the schema cannot see: names claimed twice, exceptions that cancel nothing."""
    problems = []
    owner: dict[str, str] = {}
    named = [(n, m.id) for m in pack.models for n in dict.fromkeys((m.model_number, *m.aliases))]
    named += [(n, "other_names") for n in pack.other_names]
    named += [(n, "family_names") for n in pack.family_names]
    for name, who in named:
        key = re.sub(_SEPARATORS, "", normalise(name))
        if owner.setdefault(key, who) != who:
            problems.append(f"name {name!r} belongs to both {owner[key]} and {who}")
    words = COMMON_WORDS.plus(pack.words)
    lists = [getattr(words, k) for k in Words.model_fields if k not in ("exceptions", "mods")]
    everything = [w for group in (*lists, *words.mods.values()) for w in group]
    for phrase in pack.words.exceptions:
        text = normalise(phrase)
        if not any(_spans(text, w) for w in everything) and not any(
            _spans(text, n, is_name=True) for n, _ in named
        ):
            problems.append(f"exception {phrase!r} contains no word or name")
    return problems


def check_cases(pack: Pack, cases: Iterable[PackCase]) -> list[str]:
    """Run the pack's own cases. One line per case that comes out differently."""
    target = plain_target(pack)
    problems = []
    for case in cases:
        got = filter_listing(target, _as_listing(case))
        want = case.expect
        fields = ["drop_reason"]
        if want.drop_reason is None and got.passed:
            fields += ["model_id", "junk", "mods", "bundle"]
        wrong = [
            f"{f} is {getattr(got, f)!r}, expected {getattr(want, f)!r}"
            for f in fields
            if getattr(got, f) != getattr(want, f)
        ]
        if wrong:
            problems.append(f"{case.case_id}: {'; '.join(wrong)} (matched {got.matched_words})")
    return problems


def _as_listing(case: PackCase) -> ListingDetail:
    shared: Mapping[str, object] = {
        k: getattr(case, k)
        for k in ("title", "description", "price_jpy", "status", "sale_format", "condition")
    }
    return ListingDetail.model_validate(
        {
            **shared,
            "listing_id": "case",
            "url": "",
            "shipping": Shipping.UNKNOWN,
            "photo_urls": (),
            "seller_hash": "0" * 32,
            "observed_at": "2026-01-01T00:00:00Z",
        }
    )
