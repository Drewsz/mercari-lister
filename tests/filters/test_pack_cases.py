"""Runs every packs/*.cases.jsonl present through the real filter, on a watch that uses the pack
and asks for nothing else. With no packs it passes."""

from pathlib import Path

from contracts.matching import plain_target
from contracts.packs import FilterExpect, load_cases, load_packs
from contracts.watches import Targets, spec_from_pack
from dealfinder.filters import create_filter
from fakes import invented_fixtures, make_world

PACKS_DIR = Path(__file__).resolve().parents[2] / "packs"


def test_all_pack_cases_present(tmp_path: Path) -> None:
    packs = load_packs(PACKS_DIR)
    store = make_world(tmp_path, watches=False).store
    targets = Targets(packs, store)
    f = create_filter(targets)
    base = invented_fixtures()["good-gba-sp"].listing
    problems = []
    for path in sorted(PACKS_DIR.glob("*.cases.jsonl")):
        pack = packs[path.name.removesuffix(".cases.jsonl")]
        watch_id = store.add_watch(spec_from_pack(pack)).watch_id
        assert targets[watch_id].searches == plain_target(pack).searches
        for case in load_cases(path, pack):
            shared = ("title", "description", "price_jpy", "status", "sale_format", "condition")
            item = base.model_copy(update={k: getattr(case, k) for k in shared})
            got, want = f.check_detail(item, watch_id), case.expect
            fields = FilterExpect.model_fields if want.drop_reason is None else ("drop_reason",)
            wrong = [k for k in fields if getattr(got, k) != getattr(want, k)]
            if want.drop_reason is None and not f.check_summary(item, watch_id).passed:
                wrong.append("dropped before it is opened")
            if wrong:
                problems.append(f"{pack.id}/{case.case_id}: {wrong}")
    assert problems == []
