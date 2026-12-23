"""Runs every packs/*.cases.jsonl present through the real filter. With no packs it passes."""

import json
from pathlib import Path

from contracts.models import ListingStatus
from contracts.packs import Pack, PackCase, load_cases, load_pack
from dealfinder.filters import create_filter
from fakes import fake_packs, invented_fixtures

PACKS_DIR = Path(__file__).resolve().parents[2] / "packs"


def problems_in(pack: Pack, cases: list[PackCase]) -> list[str]:
    f = create_filter({pack.id: pack})
    base = invented_fixtures()["good-gba-sp"].listing
    problems = []
    for case in cases:
        fields = {"title", "description", "price_jpy", "status", "condition"}
        listing = base.model_copy(update={k: getattr(case, k) for k in fields})
        got, want = f.check_detail(listing, pack.id), case.expect
        checked = ["drop_reason"]
        if want.drop_reason is None:
            checked += ["model_id", "junk", "mod_kinds", "bundle"]
            if not f.check_summary(listing, pack.id).passed:
                problems.append(f"{pack.id}/{case.case_id}: dropped before it is opened")
        problems += [
            f"{pack.id}/{case.case_id}: {name} is {getattr(got, name)!r}"
            for name in checked
            if getattr(got, name) != getattr(want, name)
        ]
        # The same words on a sold page: nothing marked or unpriced may reach a median.
        sold = listing.model_copy(update={"status": ListingStatus.SOLD})
        found = f.classify_sold(sold, pack.id)
        if found and (pack.price_model(found.model_id) != found.model_id):
            problems.append(
                f"{pack.id}/{case.case_id}: sold as {found.model_id}, a base-priced one"
            )
    return problems


def problems_under(packs_dir: Path) -> list[str]:
    problems = []
    for path in sorted(packs_dir.glob("*.cases.jsonl")):
        pack = load_pack(packs_dir / f"{path.name.removesuffix('.cases.jsonl')}.yaml")
        problems += problems_in(pack, load_cases(path, pack))
    return problems


def test_all_pack_cases_present() -> None:
    assert problems_under(PACKS_DIR) == []


def test_no_packs_is_fine(tmp_path: Path) -> None:
    assert problems_under(tmp_path) == []
    assert problems_under(tmp_path / "absent") == []


def test_a_wrong_case_is_reported(tmp_path: Path) -> None:
    """The runner above really finds mistakes: 15 passing, 14 dropped, one wrong."""
    pack = fake_packs()["gba-sp"]
    (tmp_path / "gba-sp.yaml").write_text(pack.model_dump_json(), encoding="utf-8")
    good = {"title": "GBA SP", "price_jpy": 8000, "expect": {"model_id": "ags-001"}}
    box = {"title": "GBA SP 箱のみ", "price_jpy": 8000, "expect": {"drop_reason": "skip_word"}}
    wrong = {"title": "GBA SP 箱のみ", "price_jpy": 8000, "expect": {"model_id": "ags-001"}}
    rows = [good] * 15 + [box] * 14 + [wrong]
    lines = [json.dumps({"case_id": f"c{n}", **row}) for n, row in enumerate(rows)]
    (tmp_path / "gba-sp.cases.jsonl").write_text("\n".join(lines), encoding="utf-8")
    problems = problems_under(tmp_path)
    assert len(problems) == 2
    assert all(p.startswith("gba-sp/c29: ") for p in problems)
