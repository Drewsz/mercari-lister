"""`python -m contracts.validate`: import rules, packs, cases, fixtures, labels, config example.

Folders that are missing or empty are fine. With pack ids as arguments, those packs must exist and
be complete: `python -m contracts.validate gba-sp`.
"""

import sys
from pathlib import Path

from contracts.config import load_config
from contracts.errors import DealfinderError, PackError
from contracts.fixtures import load_fixtures, load_labels, load_search_pages
from contracts.guards import check_repo
from contracts.matching import check_cases, check_names
from contracts.packs import TRACKED_MODELS, load_cases, load_pack, load_packs

ROOT = Path(__file__).resolve().parent.parent


def validate_pack(packs_dir: Path, pack_id: str) -> int:
    """Returns the number of cases. A pack and its cases always come together."""
    yaml_path, cases_path = packs_dir / f"{pack_id}.yaml", packs_dir / f"{pack_id}.cases.jsonl"
    for path in (yaml_path, cases_path):
        if not path.is_file():
            raise PackError(f"{path} is missing")
    pack = load_pack(yaml_path)
    cases = load_cases(cases_path, pack)
    if problems := [*check_names(pack), *check_cases(pack, cases)]:
        raise PackError("\n  ".join([f"{pack_id}: {len(problems)} problem(s)", *problems]))
    return len(cases)


def validate(root: Path, required: list[str]) -> tuple[list[str], list[str]]:
    """Returns (problems, lines about what was checked)."""
    problems = [str(v) for v in check_repo(root)]
    notes = ["import rules"]

    def attempt(what: str, check: object) -> None:
        try:
            result = check() if callable(check) else None
            notes.append(f"{what}: {result}")
        except DealfinderError as e:
            problems.append(str(e))

    packs_dir = root / "packs"
    ids = {p.stem for p in packs_dir.glob("*.yaml")}
    ids |= {p.name.removesuffix(".cases.jsonl") for p in packs_dir.glob("*.cases.jsonl")}
    if stray := [p.name for p in packs_dir.glob("*.yml")]:
        problems.append(f"packs/: use the .yaml ending: {stray}")
    for pack_id in sorted(ids | set(required)):
        attempt(f"pack {pack_id}, cases", lambda pack_id=pack_id: validate_pack(packs_dir, pack_id))
    if not problems:
        attempt("packs together", lambda: len(load_packs(packs_dir)))
    for folder in ("fakes/fixtures", "fixtures/real"):
        attempt(folder, lambda folder=folder: len(load_fixtures(root / folder)))
        attempt(f"{folder} pages", lambda folder=folder: len(load_search_pages(root / folder)))
    for path in sorted((root / "labels").glob("*.jsonl")):
        pack_id, _, side = path.stem.rpartition("-")
        if pack_id not in TRACKED_MODELS or side not in ("a", "b"):
            problems.append(f"{path}: name must be <pack>-<a|b>.jsonl")
        attempt(f"labels {path.stem}", lambda path=path: len(load_labels(path)))
    example = root / "contracts" / "config.example.toml"
    if example.is_file():
        attempt("config example", lambda: bool(load_config(example, allow_placeholders=True)))
    return problems, notes


def main(argv: list[str]) -> int:
    problems, notes = validate(ROOT, argv)
    for line in problems:
        print(f"FAIL {line}")
    if not problems:
        print("contracts.validate: OK (" + "; ".join(notes) + ")")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
