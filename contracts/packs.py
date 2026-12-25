"""Packs: optional expert knowledge about a kind of product, as data.

A pack is `packs/<id>.yaml` with test cases in `packs/<id>.cases.jsonl`. A watch may refer to one.
Adding a pack for any product needs no change of code, and the app works with no packs at all.
"""

import json
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import Field, HttpUrl, ValidationError, model_validator

from contracts.errors import PackError
from contracts.models import (
    DropReason,
    ItemCondition,
    ListingStatus,
    Model,
    SaleFormat,
    Slug,
    WatchRules,
    Yen,
)

MIN_CASES = 30
MAX_PACK_SEARCHES = 3


class Words(Model):
    """Word lists. How they are matched: contracts/matching.py."""

    skip: tuple[str, ...] = ()  # drop when in the TITLE; in a description these say nothing
    skip_anywhere: tuple[str, ...] = ()  # drop when in title or description
    # Drop when in the TITLE, unless it also has one of UNIT_WORDS: "充電器 純正" is a charger,
    # "本体 充電器" and "充電器付き" are the product.
    accessory: tuple[str, ...] = ()
    fake: tuple[str, ...] = ()  # drop, title or description: text that openly says it is a copy
    junk: tuple[str, ...] = ()  # mark, title or description
    junk_in_description: tuple[str, ...] = ()  # mark, description only
    # Kind of modification -> words that mark it, title or description. The pack names the kinds.
    mods: dict[Slug, tuple[str, ...]] = Field(default_factory=dict)
    bundle: tuple[str, ...] = ()  # mark, title or description
    # Phrases that cancel a match lying inside them: of any word above, common or the pack's own,
    # and of any name.
    exceptions: tuple[str, ...] = ()

    def plus(self, other: "Words") -> "Words":
        """Both together, without repeats."""
        merged: dict[str, Any] = {
            key: tuple(dict.fromkeys((*getattr(self, key), *getattr(other, key))))
            for key in type(self).model_fields
            if key != "mods"
        }
        kinds = dict.fromkeys((*self.mods, *other.mods))
        merged["mods"] = {
            k: tuple(dict.fromkeys((*self.mods.get(k, ()), *other.mods.get(k, ())))) for k in kinds
        }
        return Words(**merged)


# What sellers on this marketplace write about any product. Applies to every watch.
COMMON_WORDS = Words(
    skip=("部品取り", "箱のみ", "ケースのみ", "説明書のみ", "互換品"),
    junk=("ジャンク", "動作未確認", "現状品"),
    junk_in_description=("部品取り",),
    bundle=("まとめ", "2台セット", "3台セット", "4台セット", "5台セット"),
    exceptions=(
        "ジャンクではありません",
        "ジャンクではございません",
        "ジャンクではない",
        "ジャンクじゃない",
        "ジャンク品ではありません",
        "ジャンク品ではございません",
        "ジャンク品ではない",
        "ノンジャンク",
        "互換品バッテリー付",
        "まとめ買い",
        "まとめて購入",
        "おまとめ",
    ),
)
# Junk words that often only mean "no returns". A unit marked by these alone may still be priced
# as working: see PricingEngine.classify.
AS_IS_WORDS = ("ジャンク", "現状品", "現状渡し")
# Words that name a flaw whatever else is said: with one of them a unit is never "as is" only.
FLAW_WORDS = ("難あり", "難有", "訳あり", "訳有", "わけあり", "ワケあり")
# A title with one of these offers the unit itself, whatever Words.accessory it names.
UNIT_WORDS = ("本体", "動作品", "付", "セット", "なし", "無し", "欠品")
# A skip word ending in のみ ("only") is also cancelled when one of these follows it directly:
# 箱のみ欠品 (only the box is missing) and 箱のみ傷みあり describe the product.
ONLY_IS_ABOUT_A_FLAW = (
    "欠", "なし", "無", "傷", "キズ", "痛", "破損", "割れ", "汚", "ダメージ", "付", "ありません",
    "ございません",
)  # fmt: skip


class Source(Model):
    id: Slug
    url: HttpUrl
    note: str  # what this source shows


Cites = Annotated[tuple[Slug, ...], Field(min_length=1)]  # ids from Pack.sources


class ProductModel(Model):
    """One model of a product: a base model, or a variant of one (a limited edition, an import).

    An edition worth the same as the plain unit needs no variant: put its number in the base
    model's aliases."""

    id: Slug  # unique across all packs; also what usual prices are filed under
    model_number: str  # matched like an alias
    name: str  # shown in alerts, not matched
    aliases: tuple[str, ...] = ()  # names sellers use for exactly this model
    variant_of: Slug | None = None  # None = base model; else a base model of this pack
    pricing: Literal["base", "own"] | None = None  # variants only, and required there:
    # "base" = compare with the base model's usual price; "own" = never do that. An "own" variant
    # gets no search of its own, only what turns up on the base model's sold page, so expect
    # "not enough data" and alerts only under the owner's max price.
    sold_keywords: str | None = None  # base models only, and required there: daily sold search
    flag: str | None = None  # a risk line for every alert, e.g. "Import"
    check_yourself: bool = False  # also mark every alert "check yourself"

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.variant_of is None and (not self.sold_keywords or self.pricing):
            raise ValueError(f"{self.id}: a base model needs sold_keywords and no pricing")
        if self.variant_of is not None and (self.sold_keywords or not self.pricing):
            raise ValueError(f"{self.id}: a variant needs pricing and no sold_keywords")
        return self


class PackModel(ProductModel):
    cites: Cites


class Extra(Model):
    """Something worth money that may come with the product, such as a costly add-on. Its usual
    price comes from its own sold search; a listing that includes a working one is worth a share
    of it more (contracts.rules.EXTRA_PERCENT). Sold alone it is an accessory and never alerts."""

    id: Slug  # unique among all models and extras; its usual price is filed under it
    name: str  # English; told to the judge and shown in alerts
    names: Annotated[tuple[str, ...], Field(min_length=1)]  # how sellers name it; matched as names
    sold_keywords: str = Field(min_length=1)  # the one daily sold search
    counts_if: str = ""  # for the judge: what it needs to be worth its price, e.g. "with its disc"
    # A sold title with one of these is not this extra alone and complete: left out of its price.
    skip: tuple[str, ...] = ()
    cites: Cites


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
    """What a complete unit has. Items beyond both lists make it a bundle."""

    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


class Knowledge(Model):
    """What is known about a product. A pack fills it in; a watch without a pack has hardly any."""

    product: str  # what it is, in English, e.g. "wireless headphones". For the judge
    models: Annotated[tuple[ProductModel, ...], Field(min_length=1)]
    other_names: tuple[str, ...] = ()  # products that are NOT this one but share its wording
    # Names too vague to say which model it is. One in the title saves it from WRONG_MODEL.
    family_names: tuple[str, ...] = ()
    # Other spellings of the product, beside the words of `searches`. A title with none of them and
    # no model is opened last. They decide nothing else.
    search_names: tuple[str, ...] = ()
    words: Words = Words()
    seller_wording: tuple[Wording, ...] = ()
    faults: tuple[Fault, ...] = ()
    fake_signs: tuple[Sign, ...] = ()
    alteration_signs: tuple[Sign, ...] = ()  # changed by someone other than the maker
    model_signs: tuple[Sign, ...] = ()  # how to tell the models apart; not a fault, not a mod
    complete: Complete = Complete()
    extras: tuple[Extra, ...] = ()  # add-ons worth money; a watch without a pack has none
    # Whether a unit can be switched on. If so, "not applicable" is no answer to "does it work".
    # None = the judge decides.
    can_be_tested: bool | None = None

    def model(self, model_id: str) -> ProductModel | None:
        return next((m for m in self.models if m.id == model_id), None)

    def addon(self, extra_id: str) -> Extra | None:
        return next((e for e in self.extras if e.id == extra_id), None)

    def price_model(self, model_id: str) -> str:
        """The model whose usual price and max price apply. KeyError if not one of these."""
        found = self.model(model_id)
        if found is None:
            raise KeyError(model_id)
        return found.variant_of if found.variant_of and found.pricing == "base" else found.id


class Pack(Knowledge):
    """A pack file. Unknown and repeated keys are errors."""

    format: Literal[2]
    id: Slug
    name: str
    models: Annotated[tuple[PackModel, ...], Field(min_length=1)]
    searches: Annotated[tuple[PackSearch, ...], Field(min_length=1, max_length=MAX_PACK_SEARCHES)]
    # These must be stated, even if empty, so that nobody forgets to look.
    faults: Annotated[tuple[Fault, ...], Field(min_length=1)]
    fake_signs: tuple[Sign, ...]
    alteration_signs: tuple[Sign, ...]
    complete: Complete
    can_be_tested: bool
    sources: Annotated[tuple[Source, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _check(self) -> Self:
        base = {m.id for m in self.models if m.variant_of is None}
        ids = [m.id for m in self.models] + [e.id for e in self.extras]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate model or extra id")
        if any(i[0] == "w" and i[1:].isdigit() for i in (self.id, *ids)):
            raise ValueError("ids like w1 are kept for watches")
        for m in self.models:
            if m.variant_of and m.variant_of not in base:
                raise ValueError(f"{m.id}: variant_of must name a base model of this pack")
        known = {s.id for s in self.sources}
        signs = (*self.faults, *self.fake_signs, *self.alteration_signs, *self.model_signs)
        cited = {c for m in self.models for c in m.cites} | {c for s in signs for c in s.cites}
        cited |= {c for e in self.extras for c in e.cites}
        if missing := cited - known:
            raise ValueError(f"cites unknown sources: {sorted(missing)}")
        return self


class Target(Knowledge):
    """A watch made ready for work: its pack's knowledge, if any, with the owner's wishes. Made by
    contracts/watches.py; filters, pricing and judge see this and never ask where it came from."""

    watch_id: Slug
    pack_id: Slug | None
    name: str  # the owner's name for the watch
    searches: tuple[PackSearch, ...]
    phrases: tuple[str, ...] = ()  # only without a pack: how a text names the one model
    exclude: tuple[str, ...] = ()  # the owner's words, matched like Words.skip
    rules: WatchRules = WatchRules()

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.pack_id is None) != bool(self.phrases):
            raise ValueError("phrases are given exactly when there is no pack")
        return self


class FilterExpect(Model):
    """What ListingFilter.check_detail must give. When `drop_reason` is set, only that is
    checked; when it is null, all fields are, so `model_id: null` means "cannot tell"."""

    drop_reason: DropReason | None = None
    model_id: Slug | None = None
    junk: bool = False
    mods: tuple[Slug, ...] = ()
    bundle: bool = False


class PackCase(Model):
    """One line of `packs/<id>.cases.jsonl`: an invented listing and what the filter must say of
    it for a watch that uses the pack and asks for nothing else."""

    case_id: Slug
    title: str
    description: str = ""
    price_jpy: Yen
    status: ListingStatus = ListingStatus.ON_SALE
    sale_format: SaleFormat = SaleFormat.FIXED_PRICE
    condition: ItemCondition = ItemCondition.UNKNOWN
    expect: FilterExpect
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
    packs = {p.id: p for p in map(load_pack, sorted(packs_dir.glob("*.yaml")))}
    check_model_ids(packs)
    return packs


def check_model_ids(packs: Mapping[str, Pack]) -> None:
    owners: dict[str, str] = {}
    for pack in packs.values():
        for i in (*(m.id for m in pack.models), *(e.id for e in pack.extras)):
            if i in owners:
                raise PackError(f"model id {i} is in both {owners[i]} and {pack.id}")
            owners[i] = pack.id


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
