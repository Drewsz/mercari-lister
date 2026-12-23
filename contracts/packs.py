"""Console packs: `packs/<id>.yaml` and `packs/<id>.cases.jsonl`. See README for an example."""

import json
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import Field, HttpUrl, ValidationError, model_validator

from contracts.errors import PackError
from contracts.models import DropReason, ItemCondition, ListingStatus, Model, ModKind, Slug, Yen

# The fixed base models. A pack must define exactly these, and may add variants of them.
TRACKED_MODELS: dict[str, tuple[str, ...]] = {
    "gb-classic": ("dmg-01", "mgb-001", "mgb-101"),
    "gbc": ("cgb-001",),
    "gba": ("agb-001",),
    "gba-sp": ("ags-001",),
    "gb-micro": ("oxy-001",),
    "gamecube": ("dol-001", "dol-101"),
    "dsi-ll": ("utl-001",),
    "vita": ("pch-1000", "pch-1100", "pch-2000"),
    "psp": ("psp-1000", "psp-2000", "psp-3000", "psp-n1000"),
}
# Poll searches per pack. They add up to the 12 the request arithmetic is built on.
MAX_SEARCHES: dict[str, int] = {
    pack_id: 2 if pack_id in ("gb-classic", "vita", "psp") else 1 for pack_id in TRACKED_MODELS
}
MIN_CASES = 30


class Words(Model):
    """Word lists. How they are matched: contracts/matching.py."""

    skip: tuple[str, ...] = ()  # drop when in the TITLE; in a description these say nothing
    skip_anywhere: tuple[str, ...] = ()  # drop when in title or description
    fake: tuple[str, ...] = ()  # drop, title or description: text that openly says it is a copy
    junk: tuple[str, ...] = ()  # mark, title or description
    junk_in_description: tuple[str, ...] = ()  # mark, description only
    mods_hardware: tuple[str, ...] = ()  # mark, title or description: shell, screen, backlight
    mods_firmware: tuple[str, ...] = ()  # mark, title or description: CFW, HENkaku...
    bundle: tuple[str, ...] = ()  # mark, title or description
    # Phrases that cancel a match lying inside them: of any word above, common or the pack's own,
    # and of any model name. E.g. "ダウンロードソフトのみ" cancels the common "ソフトのみ".
    exceptions: tuple[str, ...] = ()


# Apply to every pack. A pack lists only its additions, and cancels with `exceptions`.
COMMON_WORDS = Words(
    skip=("部品取り", "箱のみ", "ソフトのみ", "ケースのみ", "説明書のみ", "互換品"),
    junk=("ジャンク", "動作未確認", "現状品"),
    junk_in_description=("部品取り",),
    mods_hardware=("外装交換", "シェル交換", "IPS", "バックライト化"),
    bundle=("まとめ",),
    exceptions=(
        "ジャンクではありません",
        "ジャンクではない",
        "ジャンク品ではありません",
        "ジャンク品ではない",
        "ノンジャンク",
        "まとめ買い",
        "まとめて購入",
        "おまとめ",
    ),
)
# A skip word ending in のみ ("only") is also cancelled when one of these follows it directly:
# 箱のみ欠品 (only the box is missing) and 箱のみ傷みあり describe a console.
ONLY_IS_ABOUT_A_FLAW = (
    "欠", "なし", "無", "傷", "キズ", "痛", "破損", "割れ", "汚", "ダメージ", "付", "ありません",
    "ございません",
)  # fmt: skip


class Source(Model):
    id: Slug
    url: HttpUrl
    note: str  # what this source shows


Cites = Annotated[tuple[Slug, ...], Field(min_length=1)]  # ids from Pack.sources


class PackModel(Model):
    """A base model (one of TRACKED_MODELS) or a variant of one: a limited edition, an import.

    An edition worth the same as the plain unit needs no variant: put its number (PCHJ-...) in the
    base model's aliases."""

    id: Slug  # unique across all packs
    model_number: str  # matched like an alias
    name: str  # shown in alerts, not matched
    aliases: tuple[str, ...] = ()  # names sellers use for exactly this model
    variant_of: Slug | None = None  # None = base model; else a base model of this pack
    pricing: Literal["base", "own"] | None = None  # variants only, and required there:
    # "base" = compare with the base model's usual price; "own" = never do that. An "own" variant
    # gets no search of its own, only what turns up on the base model's sold page, so expect
    # "not enough data" and alerts only under the owner's max price.
    sold_keywords: str | None = None  # base models only, and required there: daily sold search
    flag: str | None = None  # a risk line for every alert, e.g. "Import (backlit screen)"
    check_yourself: bool = False  # also mark every alert "check yourself"
    cites: Cites

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.variant_of is None and (not self.sold_keywords or self.pricing):
            raise ValueError(f"{self.id}: a base model needs sold_keywords and no pricing")
        if self.variant_of is not None and (self.sold_keywords or not self.pricing):
            raise ValueError(f"{self.id}: a variant needs pricing and no sold_keywords")
        return self


class PackSearch(Model):
    """One poll search. Free filters use the same price range again."""

    keywords: str = Field(min_length=1)
    price_min_jpy: Yen
    price_max_jpy: Yen

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.price_min_jpy >= self.price_max_jpy:
            raise ValueError("price_min_jpy must be below price_max_jpy")
        return self


class Sign(Model):
    """Something to look for. Goes into the judge's prompt as trusted text."""

    sign: str
    where: Literal["text", "photo", "both"]
    cites: Cites


class Fault(Sign):
    severity: Literal["minor", "major"]


class Wording(Model):
    phrase: str  # Japanese, as sellers write it
    meaning: str  # English


class Complete(Model):
    """What a complete console unit has. Items beyond both lists make it a bundle."""

    required: Annotated[tuple[str, ...], Field(min_length=1)]  # e.g. console, battery cover
    optional: tuple[str, ...] = ()  # e.g. box, manual, charger


class Pack(Model):
    format: Literal[1]
    id: Slug
    name: str
    models: Annotated[tuple[PackModel, ...], Field(min_length=1)]
    searches: Annotated[tuple[PackSearch, ...], Field(min_length=1)]
    words: Words = Words()
    other_names: tuple[str, ...] = ()  # consoles that are NOT this pack's, e.g. "3DS LL"
    seller_wording: tuple[Wording, ...] = ()
    faults: Annotated[tuple[Fault, ...], Field(min_length=1)]
    fake_signs: tuple[Sign, ...]  # may be empty, but must be stated
    reshell_signs: tuple[Sign, ...]
    complete: Complete
    sources: Annotated[tuple[Source, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.id not in TRACKED_MODELS:
            raise ValueError(f"unknown pack id {self.id}")
        base = {m.id for m in self.models if m.variant_of is None}
        if base != set(TRACKED_MODELS[self.id]):
            raise ValueError(f"base models must be exactly {TRACKED_MODELS[self.id]}")
        ids = [m.id for m in self.models]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate model id")
        for m in self.models:
            if m.variant_of and m.variant_of not in base:
                raise ValueError(f"{m.id}: variant_of must name a base model of this pack")
        if len(self.searches) > MAX_SEARCHES[self.id]:
            raise ValueError(f"at most {MAX_SEARCHES[self.id]} searches for this pack")
        known = {s.id for s in self.sources}
        signs: Sequence[Sign] = (*self.faults, *self.fake_signs, *self.reshell_signs)
        cited = {c for m in self.models for c in m.cites} | {c for s in signs for c in s.cites}
        if missing := cited - known:
            raise ValueError(f"cites unknown sources: {sorted(missing)}")
        return self

    def model(self, model_id: str) -> PackModel | None:
        return next((m for m in self.models if m.id == model_id), None)

    def price_model(self, model_id: str) -> str:
        """The model whose usual price and max price apply. KeyError if not in this pack."""
        found = self.model(model_id)
        if found is None:
            raise KeyError(model_id)
        return found.variant_of if found.variant_of and found.pricing == "base" else found.id

    def all_words(self) -> Words:
        """COMMON_WORDS plus this pack's own, without repeats."""
        merged = {
            key: tuple(dict.fromkeys((*getattr(COMMON_WORDS, key), *getattr(self.words, key))))
            for key in Words.model_fields
        }
        return Words(**merged)


class CaseExpect(Model):
    """What ListingFilter.check_detail must give. When `drop_reason` is set, only that is
    checked; when it is null, all fields are, so `model_id: null` means "cannot tell"."""

    drop_reason: DropReason | None = None
    model_id: Slug | None = None
    junk: bool = False
    mod_kinds: tuple[ModKind, ...] = ()
    bundle: bool = False


class PackCase(Model):
    """One line of `packs/<id>.cases.jsonl`: an invented listing and what the filter must say."""

    case_id: Slug
    title: str
    description: str = ""
    price_jpy: Yen
    status: ListingStatus = ListingStatus.ON_SALE
    condition: ItemCondition = ItemCondition.UNKNOWN
    expect: CaseExpect
    note: str = ""


def explain(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in error.errors()
    )


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe loader that refuses repeated keys; plain YAML silently keeps the last one."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        keys = [self.construct_object(k, deep=True) for k, _ in node.value]
        if repeated := [k for k, n in Counter(map(str, keys)).items() if n > 1]:
            raise yaml.constructor.ConstructorError(None, None, f"repeated key {repeated[0]}")
        return super().construct_mapping(node, deep)


def load_pack(path: Path) -> Pack:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)  # noqa: S506
        pack = Pack.model_validate(data)
    except yaml.YAMLError as e:
        raise PackError(f"{path}: {e}") from None
    except ValidationError as e:
        raise PackError(f"{path}: {explain(e)}") from None
    if path.name != f"{pack.id}.yaml":
        raise PackError(f"{path}: file name must be {pack.id}.yaml")
    return pack


def load_packs(packs_dir: Path) -> dict[str, Pack]:
    """All packs by id. A missing or empty folder gives an empty dict."""
    packs = [load_pack(p) for p in sorted(packs_dir.glob("*.yaml"))]
    owners: dict[str, str] = {}
    for pack in packs:
        for m in pack.models:
            if m.id in owners:
                raise PackError(f"model id {m.id} is in both {owners[m.id]} and {pack.id}")
            owners[m.id] = pack.id
    return {p.id: p for p in packs}


def read_jsonl(path: Path) -> Iterator[tuple[int, str]]:
    """Line number and text of each non-blank line."""
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            yield number, line


def load_cases(path: Path, pack: Pack) -> list[PackCase]:
    cases: list[PackCase] = []
    for number, line in read_jsonl(path):
        try:
            case = PackCase.model_validate(json.loads(line))
        except json.JSONDecodeError as e:
            raise PackError(f"{path}:{number}: {e}") from None
        except ValidationError as e:
            raise PackError(f"{path}:{number}: {explain(e)}") from None
        if case.expect.model_id and pack.model(case.expect.model_id) is None:
            raise PackError(f"{path}:{number}: model {case.expect.model_id} is not in the pack")
        cases.append(case)
    ids = [c.case_id for c in cases]
    if len(ids) != len(set(ids)):
        raise PackError(f"{path}: duplicate case_id")
    if len(cases) < MIN_CASES:
        raise PackError(f"{path}: {len(cases)} cases, need at least {MIN_CASES}")
    dropped = sum(c.expect.drop_reason is not None for c in cases)
    if dropped < 5 or len(cases) - dropped < 5:
        raise PackError(f"{path}: need at least 5 passing and 5 dropped cases")
    return cases
