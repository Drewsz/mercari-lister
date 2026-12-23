"""Convert files of format 1 (before watches) to format 2, in place. Safe to repeat.

    python scripts/convert_to_v2.py packs/*.yaml packs/*.cases.jsonl
    python scripts/convert_to_v2.py fixtures/real

Takes packs, their cases, recorded listings (<id>.json) and search pages (<name>.page.json);
a folder means everything in it. All packs of format 1 describe game consoles, so the words that
used to be common to every pack move into each of them here. YAML comments are kept.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

# Were common to all packs; no longer part of the core.
MOVED = {"skip": ["ソフトのみ"], "hardware": ["外装交換", "シェル交換", "IPS", "バックライト化"]}
ITEM_KINDS = {"console": "product", "box_only": "packaging", "parts": "part", "software": "other"}


def _add_words(block: list[str], words: list[str]) -> list[str]:
    """Put words at the front of a YAML list, written as [a, b] or as "- a" lines."""
    text = "\n".join(block)
    missing = [
        w for w in words if not re.search(rf'[\[,\-]\s*"?{re.escape(w)}"?\s*(,|\]|\n|$)', text)
    ]
    if not missing:
        return block
    head = block[0]
    if "[" in head:
        empty = re.search(r"\[\s*\]", head)
        added = ", ".join(missing) + ("" if empty else ", ")
        return [re.sub(r"\[\s*", f"[{added}", head, count=1).rstrip(), *block[1:]]
    indent = next(x[: x.index("-")] for x in block[1:] if x.lstrip().startswith("-"))
    return [head, *(f"{indent}- {w}" for w in missing), *block[1:]]


def convert_pack(text: str) -> str:
    if not re.search(r"^format: 1$", text, re.M):
        return text
    name = re.search(r"^name: *(.+?)(?: +#.*)?$", text, re.M)
    if not name:
        raise SystemExit("a pack without a name")
    text = re.sub(r"^format: 1$", "format: 2", text, count=1, flags=re.M)
    product = json.dumps(f"{name[1].strip(chr(34))} game console", ensure_ascii=False)
    extra = f"{name[0]}\nproduct: {product}   # told to the judge\ncan_be_tested: true"
    text = text.replace(name[0], extra, 1)
    text = re.sub(r"^reshell_signs:", "alteration_signs:", text, count=1, flags=re.M)

    lines = text.split("\n")
    start = lines.index("words:") + 1
    end = next(i for i in range(start, len(lines)) if re.match(r"[a-z]", lines[i]))
    blocks: list[tuple[str, list[str]]] = []
    for line in lines[start:end]:
        start_of = re.match(r"  ([a-z_]+):", line)
        if start_of or not blocks:
            blocks.append((start_of[1] if start_of else "", []))
        blocks[-1][1].append(line)
    names = [k for k, _ in blocks]
    if "skip" not in names:
        blocks.insert(0, ("skip", ["  skip: []"]))
    if "mods_hardware" not in names:
        blocks.append(("mods_hardware", ["  mods_hardware: []"]))
    out: list[str] = []
    mods_done = False
    for key, block in blocks:
        if key == "skip":
            out += _add_words(block, MOVED["skip"])
        elif key.startswith("mods_") and not mods_done:
            mods_done = True
            out.append("  mods:")
            for kind in ("hardware", "firmware"):
                for other, found in blocks:
                    if other == f"mods_{kind}":
                        words = _add_words(found, MOVED.get(kind, []))
                        words[0] = words[0].replace(f"mods_{kind}", kind)
                        out += ["  " + x if x.strip() else x for x in words]
        elif not key.startswith("mods_"):
            out += block
    return "\n".join([*lines[:start], *out, *lines[end:]])


def _listing(old: dict[str, Any]) -> dict[str, Any]:
    new = {k: v for k, v in old.items() if k != "sold_at"}
    new.setdefault("sale_format", "fixed_price")  # the source has always left out the others
    rating = new.get("seller_rating")
    if rating and "good" in rating:
        reviews = rating["good"] + rating["bad"]
        stars = round(5 * rating["good"] / reviews, 1) if reviews else 0
        new["seller_rating"] = {"stars": stars, "reviews": reviews}
    return new


def _verdict(old: dict[str, Any]) -> dict[str, Any]:
    new = {k: v for k, v in old.items() if k not in ("reshell", "mods", "firmware_modded")}
    changes = [*old["mods"], *(["changed software"] if old["firmware_modded"] else [])]
    new["item_kind"] = ITEM_KINDS.get(old["item_kind"], old["item_kind"])
    new["altered"] = "yes" if changes else old["reshell"]
    return new | {"alterations": changes, "must_haves": "none_asked", "unmet": []}


def convert_fixture(data: dict[str, Any]) -> dict[str, Any]:
    if data["format"] != 1:
        return data
    new = {("group" if k == "pack_id" else k): v for k, v in data.items()}
    new |= {"format": 2, "listing": _listing(data["listing"])}
    if expect := data.get("expect"):
        old = expect["filter_result"]
        found = {k: old[k] for k in ("drop_reason", "model_id", "junk", "bundle") if k in old}
        found["mods"] = old.get("mod_kinds", [])
        new["expect"] = {
            "label": expect["label"],
            "bad_kind": expect.get("bad_kind"),
            "filter": {"drop_reason": old["drop_reason"]} if old.get("drop_reason") else found,
            "verdict": _verdict(expect["verdict"]) if expect.get("verdict") else None,
        }
    return new


def convert(path: Path) -> bool:
    """Returns whether the file changed."""
    old = path.read_text(encoding="utf-8")
    if path.suffix == ".yaml":
        new = convert_pack(old)
    elif path.name.endswith(".cases.jsonl"):
        new = old.replace('"mod_kinds"', '"mods"')
    elif path.suffix == ".json":
        data = json.loads(old)
        if path.name.endswith(".page.json"):
            changed = data | {"listings": [_listing(x) for x in data["listings"]]}
        else:
            changed = convert_fixture(data)
        if changed == data:
            return False
        new = json.dumps(changed, ensure_ascii=False, indent=2) + "\n"
    else:
        raise SystemExit(f"{path}: not a pack, cases or fixture file")
    if new == old:
        return False
    path.write_text(new, encoding="utf-8")
    return True


def main(args: list[str]) -> None:
    paths = []
    for arg in map(Path, args):
        paths += sorted(arg.rglob("*.json")) if arg.is_dir() else [arg]
    changed = sum(map(convert, paths))
    print(f"{changed} of {len(paths)} files converted")


if __name__ == "__main__":
    main(sys.argv[1:])
