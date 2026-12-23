"""How the words and names of a pack match listing text. Real code, shared by the filters
package and by the check of `packs/<id>.cases.jsonl`, so that both always agree.

Preparing: listing text, words and names are normalised with NFKC (full-width letters and digits
become ordinary ones), lower-cased, and runs of white space become one space.

Edges: a word or name that starts or ends with a Latin letter does not match inside a longer Latin
word, and one that starts or ends with a digit does not match inside a longer number. "Enso" is
not in "sensor"; "PSP-100" is not in "PSP-1000". Japanese has no such edge: 箱のみ is in 空箱のみ.

WORDS (skip, junk, mods, fake, bundle) match exactly as written, spaces included.
NAMES (model_number, aliases, other_names) ignore spaces, hyphens, underscores and ・ between
characters: "PSP-3000" also matches "PSP 3000" and "psp3000".

Cancelling: a match is dropped if it lies wholly inside an occurrence of an exception phrase.
Other occurrences of the same word still count. There is no other handling of negation: if a
negated wording matters, it must be listed as an exception. On top of that, a skip word ending in
のみ is cancelled when a word from ONLY_IS_ABOUT_A_FLAW follows it with nothing in between:

    箱のみ                     skipped
    箱のみ 傷あり              skipped (the space ends the phrase: a box, with scratches)
    箱のみ傷あり, 箱のみ欠品   kept
    電池カバーのみ欠品         kept, even if a pack adds the skip word カバーのみ
    ダウンロードソフトのみ     kept only if the pack lists it as an exception
    ジャンクではありません     not junk (common exception)

Names: the longest match wins. A name lying inside a longer matched name does not count, whether
the longer one is the pack's or in other_names: "DS LL" is not found in "3DS LL" if the pack lists
"3DS LL" in other_names, nor ゲームボーイ in ゲームボーイカラー.

Which model: the title decides if it names any; otherwise the description does. A variant beats
its own base model. If more than one model is still left, the answer is None. If the title names
only other_names, the listing is WRONG_MODEL. Names in other_names never drop from a description.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from functools import lru_cache

from contracts.models import DropReason, FilterResult, ListingStatus, Model, ModKind
from contracts.packs import ONLY_IS_ABOUT_A_FLAW, Pack, PackCase, Words

_SEPARATORS = r"[\s\-_・‐‑–—]*"
Span = tuple[int, int]


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).lower()).strip()


@lru_cache(maxsize=4096)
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
    return re.compile(
        (f"(?<!{before})" if before else "") + body + (f"(?!{after})" if after else "")
    )


def _spans(text: str, phrase: str, *, is_name: bool = False) -> list[Span]:
    return [m.span() for m in _pattern(phrase, is_name=is_name).finditer(text)]


def _inside(span: Span, others: Iterable[Span]) -> bool:
    return any(a <= span[0] and span[1] <= b for a, b in others)


def _words_in(text: str, words: Sequence[str], cancelled: Sequence[Span]) -> list[str]:
    return [w for w in words if any(not _inside(s, cancelled) for s in _spans(text, w))]


def _skips_in(text: str, words: Sequence[str], cancelled: Sequence[Span]) -> list[str]:
    flaws = tuple(normalise(f) for f in ONLY_IS_ABOUT_A_FLAW)
    return [
        w
        for w in words
        if any(
            not _inside(s, cancelled) and not (w.endswith("のみ") and text.startswith(flaws, s[1]))
            for s in _spans(text, w)
        )
    ]


def _names_in(text: str, pack: Pack, cancelled: Sequence[Span]) -> tuple[set[str], bool]:
    """(model ids named, whether a name from other_names was found)."""
    hits: list[tuple[Span, str | None]] = []
    for m in pack.models:
        for name in (m.model_number, *m.aliases):
            hits += [(s, m.id) for s in _spans(text, name, is_name=True)]
    for name in pack.other_names:
        hits += [(s, None) for s in _spans(text, name, is_name=True)]
    hits = [(s, who) for s, who in hits if not _inside(s, cancelled)]
    longest = [(s, who) for s, who in hits if not any(o != s and _inside(s, (o,)) for o, _ in hits)]
    ids = {who for _, who in longest if who is not None}
    bases = {m.variant_of for m in pack.models if m.id in ids}
    return ids - bases, any(who is None for _, who in longest)


class TextMatch(Model):
    skip: tuple[str, ...]
    fake: tuple[str, ...]
    junk: tuple[str, ...]
    mods_hardware: tuple[str, ...]
    mods_firmware: tuple[str, ...]
    bundle: tuple[str, ...]
    model_id: str | None
    wrong_model: bool


def match_text(pack: Pack, title: str, description: str = "") -> TextMatch:
    """Everything a pack says about one text. Leave `description` empty for a search result."""
    words: Words = pack.all_words()
    head, body = normalise(title), normalise(description)
    head_off = [s for e in words.exceptions for s in _spans(head, e)]
    body_off = [s for e in words.exceptions for s in _spans(body, e)]

    def anywhere(group: Sequence[str]) -> tuple[str, ...]:
        found = _words_in(head, group, head_off) + _words_in(body, group, body_off)
        return tuple(dict.fromkeys(found))

    skip = _skips_in(head, (*words.skip, *words.skip_anywhere), head_off)
    skip += _skips_in(body, words.skip_anywhere, body_off)
    junk = (*anywhere(words.junk), *_words_in(body, words.junk_in_description, body_off))
    ids, others = _names_in(head, pack, head_off)
    wrong_model = others and not ids
    if not ids:
        ids, _ = _names_in(body, pack, body_off)
    return TextMatch(
        skip=tuple(dict.fromkeys(skip)),
        fake=anywhere(words.fake),
        junk=tuple(dict.fromkeys(junk)),
        mods_hardware=anywhere(words.mods_hardware),
        mods_firmware=anywhere(words.mods_firmware),
        bundle=anywhere(words.bundle),
        model_id=next(iter(ids)) if len(ids) == 1 and not wrong_model else None,
        wrong_model=wrong_model,
    )


def reference_result(
    pack: Pack,
    title: str,
    description: str,
    price_jpy: int,
    status: ListingStatus = ListingStatus.ON_SALE,
) -> FilterResult:
    """The answer ListingFilter.check_detail must give (check_summary: description "")."""
    m = match_text(pack, title, description)
    in_range = any(s.price_min_jpy <= price_jpy <= s.price_max_jpy for s in pack.searches)
    reason: DropReason | None = None
    if status is not ListingStatus.ON_SALE:
        reason = DropReason.NOT_ON_SALE
    elif not in_range:
        reason = DropReason.PRICE_RANGE
    elif m.fake:
        reason = DropReason.FAKE_WORD
    elif m.skip:
        reason = DropReason.SKIP_WORD
    elif m.wrong_model:
        reason = DropReason.WRONG_MODEL
    kinds = {ModKind.HARDWARE: m.mods_hardware, ModKind.FIRMWARE: m.mods_firmware}
    return FilterResult(
        pack_id=pack.id,
        drop_reason=reason,
        model_id=m.model_id,
        junk=bool(m.junk),
        mod_kinds=tuple(k for k, found in kinds.items() if found),
        bundle=bool(m.bundle),
        matched_words=tuple(
            dict.fromkeys(
                (*m.fake, *m.skip, *m.junk, *m.mods_hardware, *m.mods_firmware, *m.bundle)
            )
        ),
    )


def check_names(pack: Pack) -> list[str]:
    """Mistakes the schema cannot see: names claimed twice, exceptions that cancel nothing."""
    problems = []
    owner: dict[str, str] = {}
    named = [(n, m.id) for m in pack.models for n in {m.model_number, *m.aliases}]
    for name, who in [*named, *((n, "other_names") for n in pack.other_names)]:
        key = re.sub(_SEPARATORS, "", normalise(name))
        if owner.setdefault(key, who) != who:
            problems.append(f"name {name!r} belongs to both {owner[key]} and {who}")
    words = pack.all_words()
    groups = [getattr(words, field) for field in Words.model_fields if field != "exceptions"]
    for phrase in pack.words.exceptions:
        text = normalise(phrase)
        if not any(_spans(text, w) for group in groups for w in group) and not any(
            _spans(text, n, is_name=True) for n, _ in named
        ):
            problems.append(f"exception {phrase!r} contains no skip, mark or model name")
    return problems


def check_cases(pack: Pack, cases: Iterable[PackCase]) -> list[str]:
    """Run the pack's own cases. One line per case that comes out differently."""
    problems = []
    for case in cases:
        got = reference_result(pack, case.title, case.description, case.price_jpy, case.status)
        want = case.expect
        fields = ["drop_reason"]
        if want.drop_reason is None and got.passed:
            fields += ["model_id", "junk", "mod_kinds", "bundle"]
        wrong = [
            f"{f} is {getattr(got, f)!r}, expected {getattr(want, f)!r}"
            for f in fields
            if getattr(got, f) != getattr(want, f)
        ]
        if wrong:
            problems.append(f"{case.case_id}: {'; '.join(wrong)} (matched {got.matched_words})")
    return problems
