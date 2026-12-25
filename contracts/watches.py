"""The owner's watches made ready for work, always up to date.

`Targets` reads the watches from the store and turns each into a Target: the pack's knowledge, if
the watch uses one, with the owner's wishes laid over it; otherwise what little the watch says.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from contracts.interfaces import WatchStore
from contracts.models import Watch, WatchRules, WatchSpec, WatchState
from contracts.packs import Knowledge, Pack, PackSearch, ProductModel, Target
from contracts.rules import Demand

LOWEST_JPY = 1
HIGHEST_JPY = 9_999_999


def _range(spec: WatchSpec, low: int, high: int) -> tuple[int, int]:
    """The owner's limits win; a pack's limit that contradicts them gives way."""
    if spec.price_min_jpy is not None:
        low = spec.price_min_jpy
        high = high if high > low else HIGHEST_JPY
    if spec.price_max_jpy is not None:
        high = spec.price_max_jpy
        low = low if low < high else 0
    return low, high


def _search(keywords: str, limits: tuple[int, int]) -> PackSearch:
    return PackSearch(keywords=keywords, price_min_jpy=limits[0], price_max_jpy=limits[1])


def _searches(spec: WatchSpec, pack: Pack | None) -> tuple[PackSearch, ...]:
    if pack is None:
        low, high = LOWEST_JPY, HIGHEST_JPY
    else:
        low = min(s.price_min_jpy for s in pack.searches)
        high = max(s.price_max_jpy for s in pack.searches)
        if not spec.phrases:
            return tuple(
                _search(s.keywords, _range(spec, s.price_min_jpy, s.price_max_jpy))
                for s in pack.searches
            )
    return tuple(_search(p, _range(spec, low, high)) for p in spec.phrases)


def make_target(watch_id: str, spec: WatchSpec, pack: Pack | None) -> Target:
    """`pack` is the one spec.pack_id names, None if it names none. ValueError if the watch asks
    for models the pack does not have."""
    if pack is not None:
        # Not muted_models: the Mute button of an old alert may name a model of an earlier pack.
        asked = {*spec.models, *(x.model_id for x in spec.model_limits)}
        if unknown := asked - {m.id for m in pack.models}:
            raise ValueError(f"{pack.id} has no model {', '.join(sorted(unknown))}")
        knowledge = {k: getattr(pack, k) for k in Knowledge.model_fields}
    else:
        only = ProductModel(
            id=watch_id,
            model_number=spec.phrases[0],
            name=spec.name,
            sold_keywords=spec.phrases[0],
        )
        knowledge = {"product": spec.name, "models": (only,)}
    return Target(
        **knowledge,
        watch_id=watch_id,
        pack_id=pack.id if pack else None,
        name=spec.name,
        searches=_searches(spec, pack),
        phrases=() if pack else spec.phrases,
        exclude=spec.exclude,
        rules=WatchRules(**{k: getattr(spec, k) for k in WatchRules.model_fields}),
    )


def spec_from_words(text: str) -> WatchSpec:
    """A watch without AI and without a pack: the text is both the name and the search.
    ValueError if unusable."""
    return WatchSpec(name=text, phrases=(text,))


def spec_from_pack(pack: Pack) -> WatchSpec:
    return WatchSpec(name=pack.name[:80], pack_id=pack.id)


@dataclass(frozen=True)
class PriceJob:
    """One sold page to read a day. Watches that share a model share the job."""

    model_id: str
    sold_keywords: str
    watch_id: str  # any of them: pass it to ListingFilter.classify_sold
    refresh: tuple[str, ...]  # the models to call PricingEngine.refresh for


class Targets(Mapping[str, Target]):
    """Watch id -> Target, for the watches that are not deleted, PAUSED ones included.

    It follows the store: after an edit the next lookup gives the new target. So keep this object
    and look targets up when you need them; do not copy it or index it at start-up. A deleted or
    unusable watch raises KeyError."""

    def __init__(self, packs: Mapping[str, Pack], store: WatchStore) -> None:
        self.packs = dict(packs)  # fixed while the app runs; may be empty
        self._store = store
        self._revision: int | None = None
        self._watches: dict[str, Watch] = {}
        self._targets: dict[str, Target] = {}
        self._problems: dict[str, str] = {}

    def _sync(self) -> None:
        revision = self._store.watches_revision()
        if revision == self._revision:
            return
        watches = {w.watch_id: w for w in self._store.watches()}
        targets, problems = {}, {}
        for watch_id, watch in watches.items():
            if watch.state is WatchState.DELETED:
                continue
            try:
                targets[watch_id] = self.preview(watch_id, watch.spec)
            except ValueError as e:
                problems[watch_id] = str(e)
        self._watches, self._targets, self._problems = watches, targets, problems
        self._revision = revision

    def __getitem__(self, watch_id: str) -> Target:
        self._sync()
        return self._targets[watch_id]

    def __iter__(self) -> Iterator[str]:
        self._sync()
        return iter(tuple(self._targets))

    def __len__(self) -> int:
        self._sync()
        return len(self._targets)

    def preview(self, watch_id: str, spec: WatchSpec) -> Target:
        """The target this spec would give. ValueError if it cannot work; call it before saving."""
        pack = self.packs.get(spec.pack_id) if spec.pack_id else None
        if spec.pack_id and pack is None:
            raise ValueError(f"there is no pack {spec.pack_id}")
        return make_target(watch_id, spec, pack)

    def watch(self, watch_id: str) -> Watch | None:
        """Deleted and unusable ones too."""
        self._sync()
        return self._watches.get(watch_id)

    def problems(self) -> dict[str, str]:
        """Watch id -> why it cannot work, e.g. its pack file is gone. Show these to the owner."""
        self._sync()
        return dict(self._problems)

    def is_active(self, watch_id: str) -> bool:
        self._sync()
        return watch_id in self._targets and self._watches[watch_id].state is WatchState.ACTIVE

    def active(self) -> list[Target]:
        """What to work for. Empty = no Mercari traffic at all."""
        self._sync()
        return [t for i, t in self._targets.items() if self.is_active(i)]

    def demands(self) -> list[Demand]:
        """For contracts.rules.poll_plan and share_of."""
        return [
            Demand(t.watch_id, self._watches[t.watch_id].spec.priority, len(t.searches))
            for t in self.active()
        ]

    def demands_with(self, watch_id: str | None, spec: WatchSpec) -> list[Demand]:
        """demands() as if this watch had this spec and were active; None = a new watch. Compare
        the plans, and refuse if the searches together exceed pace.max_active_searches."""
        name = watch_id or "new"
        extra = Demand(name, spec.priority, len(self.preview(name, spec).searches))
        return [*(d for d in self.demands() if d.watch_id != watch_id), extra]

    def price_jobs(self) -> list[PriceJob]:
        """For the active watches, one per base model that some watch can alert on, and one per
        extra of their packs (Extra.id stands in model_id)."""
        jobs: dict[str, PriceJob] = {}
        for t in self.active():
            for base in (m for m in t.models if m.sold_keywords):
                family = [m for m in t.models if base.id in (m.id, m.variant_of)]
                if (
                    not any(wanted(t.rules, m.id, t.price_model(m.id)) for m in family)
                    or base.id in jobs
                ):
                    continue
                priced = tuple(m.id for m in family if m.pricing != "base")
                jobs[base.id] = PriceJob(base.id, base.sold_keywords or "", t.watch_id, priced)
        for t in self.active():  # after the models: their prices matter more
            for extra in t.extras:
                if extra.id not in jobs:
                    jobs[extra.id] = PriceJob(
                        extra.id, extra.sold_keywords, t.watch_id, (extra.id,)
                    )
        return list(jobs.values())


def wanted(rules: WatchRules, model_id: str, price_model: str | None = None) -> bool:
    """`price_model` is Target.price_model(model_id): muting it mutes the model too."""
    muted = {model_id, price_model} & set(rules.muted_models)
    return not muted and (not rules.models or model_id in rules.models)


def searches_of(demands: Sequence[Demand]) -> int:
    return sum(d.searches for d in demands)


def seed_watches(store: WatchStore, packs: Mapping[str, Pack]) -> int:
    """First start only: one ACTIVE watch for each pack. Later packs are offered in the bot's add
    menu instead. A store that ever had a watch, deleted ones included, is left alone."""
    if store.watches():
        return 0
    for pack in packs.values():
        store.add_watch(spec_from_pack(pack))
    return len(packs)
