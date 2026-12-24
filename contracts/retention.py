"""The 30-day rule for recorded listings and everything made from them. Offline. Used by the
recording and review commands and by eval.

`expire(base, now)` is the one call, `base` being the repo folder. Every record and review command
makes it first. It works on plain JSON and carries on after a bad file, so that one broken listing
never keeps the others from being deleted.
"""

import json
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

KEEP = timedelta(days=30)
LISTING_FOLDERS = ("data/recording", "fixtures/real")
LEFTOVERS = (".jpg", ".png", ".webp", ".gif", ".html", ".tmp")
EVALUATION = ("answers-*.jsonl", "to-settle.md", "*.tmp")  # not the record of held-out uses


@dataclass
class Expired:
    emptied: int = 0  # listings: description, photos and links gone; id, title and price kept
    deleted: int = 0  # other files
    notes: int = 0  # label notes blanked
    problems: list[str] = field(default_factory=list)  # files that could not be handled

    def __str__(self) -> str:
        text = f"{self.emptied} listings emptied, {self.deleted} files deleted, {self.notes} notes"
        return "\n  ".join([text, *self.problems])


def expire(base: Path, now: datetime) -> Expired:
    done = Expired()
    known: dict[str, bool] = {}  # listing id -> is it old
    for name in LISTING_FOLDERS:
        for path in _files(base / name):
            with _Guard(done, path):
                if path.suffix == ".json" and path.parent.name != "review":
                    _expire_json(path, now, done, known)
                elif path.suffix in LEFTOVERS and _old(path, now):
                    path.unlink()
                    done.deleted += 1
    for pattern in EVALUATION:
        for path in sorted((base / "data/eval").glob(pattern)):
            with _Guard(done, path):
                if _old(path, now):
                    path.unlink()
                    done.deleted += 1
    for path in _files(base / "labels"):
        if path.suffix == ".jsonl":
            with _Guard(done, path):
                done.notes += _blank_notes(path, known, _old(path, now))
    return done


def delete_all(base: Path) -> list[str]:
    """Everything recorded, the salt, and what evaluation made of it. Labels lose their notes. Kept:
    reports and the record of held-out uses."""
    gone = []
    for name in LISTING_FOLDERS:
        if (base / name).exists():
            shutil.rmtree(base / name)
            gone.append(name)
    for pattern in EVALUATION:
        for path in sorted((base / "data/eval").glob(pattern)):
            path.unlink()
            gone.append(str(path.relative_to(base)))
    for path in _files(base / "labels"):
        if path.suffix == ".jsonl" and _blank_notes(path, {}, True):
            gone.append(f"notes in {path.relative_to(base)}")
    return gone


def empty_listing(path: Path) -> bool:
    """Deletes a recorded listing's photos and empties its file. Returns whether it changed. The
    file stays, so that the listing is not fetched again."""
    data = json.loads(path.read_text(encoding="utf-8"))
    listing = data["listing"]
    changed = bool(data["photos"] or listing["description"] or listing.get("comments"))
    if changed:
        data["photos"] = []
        listing |= {"description": "", "photo_urls": [], "thumbnail_url": None, "comments": []}
        write(path, _json(data))
    for photo in path.parent.glob(f"{path.stem}-*"):
        photo.unlink()
    return changed


def write(path: Path, content: bytes) -> None:
    """All or nothing, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.touch(mode=0o600)
    temporary.write_bytes(content)
    temporary.replace(path)


def _expire_json(path: Path, now: datetime, done: Expired, known: dict[str, bool]) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        is_page = path.name.endswith(".page.json")
        read_at = data["fetched_at"] if is_page else data["listing"]["observed_at"]
        old = now - datetime.fromisoformat(read_at) > KEEP
    except (ValueError, KeyError, TypeError):
        if not _old(path, now):
            raise
        path.unlink()  # cannot be emptied, so it must go
        for photo in path.parent.glob(f"{path.stem}-*"):
            photo.unlink()
        done.deleted += 1
        return
    if not is_page:
        known[path.stem] = known.get(path.stem, False) or old
    if old and is_page:
        path.unlink()
        done.deleted += 1
    elif old:
        done.emptied += empty_listing(path)


def _blank_notes(path: Path, known: dict[str, bool], file_is_old: bool) -> int:
    """For listings that are old; without a listing the age of the label file decides."""
    lines = path.read_text(encoding="utf-8").splitlines()
    blanked = 0
    for number, line in enumerate(lines):
        if line.strip():
            label = json.loads(line)
            if label.get("note") and known.get(str(label.get("fixture_id")), file_is_old):
                lines[number] = json.dumps(label | {"note": ""}, ensure_ascii=False)
                blanked += 1
    if blanked:
        write(path, ("\n".join(lines) + "\n").encode())
    return blanked


def _files(folder: Path) -> Iterator[Path]:
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            yield path


def _old(path: Path, now: datetime) -> bool:
    """By creation where the system knows it: appending to a file does not make it young."""
    stat = path.stat()
    created = min(stat.st_mtime, getattr(stat, "st_birthtime", stat.st_mtime))
    return now - datetime.fromtimestamp(created, UTC) > KEEP


def _json(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=1) + os.linesep).encode()


class _Guard:
    """Notes a problem with one file and carries on."""

    def __init__(self, done: Expired, path: Path) -> None:
        self._done = done
        self._path = path

    def __enter__(self) -> None: ...

    def __exit__(self, kind: object, error: BaseException | None, trace: object) -> bool:
        if isinstance(error, FileNotFoundError):  # already deleted together with its listing
            return True
        if isinstance(error, OSError | ValueError | KeyError | TypeError | AttributeError):
            self._done.problems.append(f"{self._path}: {type(error).__name__}")
            return True
        return False
