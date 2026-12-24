"""Hides personal details in recorded photos before they become fixtures. Offline.

For a labelling agent (NAME is your label file's side, a or b):

    python -m dealfinder.source_mercari.review pending PACK --reviewer NAME
        lists the listings you have not reviewed, with the path and size of each photo
    python -m dealfinder.source_mercari.review mark PACK m123 --reviewer NAME \\
        --hide m123-2.jpg:10,20,55,30 --drop m123-3.jpg \\
        --hide-text "words from the title or description"
        after you have LOOKED AT EVERY PHOTO of m123 and READ its title and description. Without
        options: nothing to hide. Patterns like phone numbers are hidden in text anyway.
        A box is left,top,right,bottom in percent of the picture, so scaling does not matter.
        Make it generous. Marking again replaces your earlier answer.
    python -m dealfinder.source_mercari.review release PACK
        run once, by the integrator, when all reviewers are done
    python -m dealfinder.source_mercari.review expire
        applies the 30-day rule (retention.py). Every command here does this first
    python -m dealfinder.source_mercari.review delete-all --yes
        after the final evaluation: deletes all recorded data and its salt

Hide: names, addresses, phone numbers, e-mail and account names, postcodes, shipping labels, bar and
QR codes on them, receipts, signatures, faces (reflections too), house or street views, number
plates, and names written on the item or its box. Do not hide model or serial numbers unless they
carry a name: the judge needs them. If in doubt about a whole photo, drop it.

Release blacks out what ANY reviewer marked, redraws each photo without location or camera data,
writes to fixtures/real/, and deletes the originals. Nothing is detected automatically.
"""

import argparse
import io
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps
from pydantic import Field

from contracts.clock import SystemClock
from contracts.fixtures import FixturePhoto, load_fixture
from contracts.models import Model, SearchPage
from contracts.retention import delete_all, empty_listing, expire, write
from dealfinder.source_mercari.mask import HIDDEN, hide_text
from dealfinder.source_mercari.record import listing_files

Box = tuple[float, float, float, float]  # left, top, right, bottom in percent


class Review(Model):
    hide: dict[str, tuple[Box, ...]] = Field(default_factory=dict)
    drop: tuple[str, ...] = ()
    hide_text: tuple[str, ...] = ()  # exact words from the title or description


def mark(pack_dir: Path, listing_id: str, reviewer: str, review: Review) -> None:
    fixture = load_fixture(pack_dir / f"{listing_id}.json")
    photos = {str(p.file) for p in fixture.photos}
    if wrong := (set(review.hide) | set(review.drop)) - photos:
        raise ValueError(f"not photos of {listing_id}: {sorted(wrong)}")
    for left, top, right, bottom in (b for boxes in review.hide.values() for b in boxes):
        if not (0 <= left < right <= 100 and 0 <= top < bottom <= 100):
            raise ValueError("a box is left,top,right,bottom in percent, 0 to 100")
    if not re.fullmatch(r"[a-z0-9]+", reviewer):
        raise ValueError("reviewer: lower-case letters and digits")
    write(pack_dir / "review" / f"{listing_id}.{reviewer}.json", review.model_dump_json().encode())


def pending(pack_dir: Path, reviewer: str) -> list[Path]:
    return [
        path
        for path in listing_files(pack_dir)
        if load_fixture(path).photos
        and not (pack_dir / "review" / f"{path.stem}.{reviewer}.json").exists()
    ]


def release(pack_dir: Path, target: Path, reviewers: int = 2) -> tuple[int, int]:
    """Returns (listings released now, listings that still need a reviewer)."""
    released = waiting = 0
    for path in listing_files(pack_dir):
        if (target / path.name).exists():
            empty_listing(path)
            continue
        fixture = load_fixture(path)
        if fixture.listing.thumbnail_url is None:  # emptied: too old, or its release was removed
            continue
        files = sorted((pack_dir / "review").glob(f"{path.stem}.*.json"))
        if fixture.photos and len(files) < reviewers:
            waiting += 1
            continue
        reviews = [Review.model_validate_json(f.read_bytes()) for f in files]
        photos = []
        for photo in fixture.photos:
            name = str(photo.file)
            if any(name in r.drop for r in reviews):
                continue
            boxes = [box for r in reviews for box in r.hide.get(name, ())]
            new_name = f"{Path(name).stem}.jpg"
            write(target / new_name, redraw((pack_dir / name).read_bytes(), boxes))
            photos.append(FixturePhoto(url=photo.url, file=new_name))
        words = [w for r in reviews for w in r.hide_text]
        listing = fixture.listing.model_copy(
            update={
                "title": _hide(fixture.listing.title, words),
                "description": _hide(fixture.listing.description, words),
                "comments": tuple(
                    c.model_copy(update={"text": _hide(c.text, words)})
                    for c in fixture.listing.comments
                ),
                "photo_urls": tuple(p.url for p in photos),
            }
        )
        clean = fixture.model_copy(update={"photos": tuple(photos), "listing": listing})
        write(target / path.name, clean.model_dump_json(indent=1).encode())
        empty_listing(path)
        released += 1
    for path in pack_dir.glob("*.page.json"):
        page = SearchPage.model_validate_json(path.read_bytes())
        titles = [x.model_copy(update={"title": hide_text(x.title)}) for x in page.listings]
        clean_page = page.model_copy(update={"listings": tuple(titles)})
        write(target / path.name, clean_page.model_dump_json(indent=1).encode())
    return released, waiting


def _hide(text: str, words: Sequence[str]) -> str:
    for word in words:
        text = text.replace(word, HIDDEN)
    return hide_text(text)


def redraw(content: bytes, boxes: Sequence[Box]) -> bytes:
    """A new JPEG with the boxes filled black (a blur can sometimes be undone), no metadata."""
    with Image.open(io.BytesIO(content)) as original:
        upright = ImageOps.exif_transpose(original).convert("RGB")
    image = Image.new("RGB", upright.size)
    image.paste(upright)
    draw = ImageDraw.Draw(image)
    w, h = image.width / 100, image.height / 100
    for left, top, right, bottom in boxes:
        draw.rectangle((left * w, top * h, right * w, bottom * h), fill="black")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=90)
    return out.getvalue()


def _hide_option(text: str) -> tuple[str, Box]:
    name, _, numbers = text.rpartition(":")
    left, top, right, bottom = (float(n) for n in numbers.split(","))
    return name, (left, top, right, bottom)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("step", choices=("pending", "mark", "release", "expire", "delete-all"))
    parser.add_argument("pack", nargs="?", default="")
    parser.add_argument("listing", nargs="?", default="")
    parser.add_argument("--reviewer", default="")
    parser.add_argument("--hide", action="append", default=[], type=_hide_option)
    parser.add_argument("--drop", action="append", default=[])
    parser.add_argument("--hide-text", action="append", default=[])
    parser.add_argument("--yes", action="store_true", help="delete-all: really do it")
    parser.add_argument("--reviewers", type=int, default=2, help="release: how many must agree")
    parser.add_argument("--recording", type=Path, default=Path("data/recording"))
    parser.add_argument("--target", type=Path, default=Path("fixtures/real"))
    args = parser.parse_args()
    base = args.recording.resolve().parent.parent
    sys.stderr.write(f"30-day rule: {expire(base, SystemClock().now())}\n")
    if args.step == "expire":
        return 0
    if args.step == "delete-all":
        if not args.yes:
            parser.error("this cannot be undone; add --yes")
        sys.stdout.write("deleted: " + ", ".join(delete_all(base)) + "\n")
        return 0
    if not args.pack:
        parser.error("name a pack")
    folder = args.recording / args.pack
    if args.step == "release":
        done, waiting = release(folder, args.target / args.pack, args.reviewers)
        sys.stdout.write(f"{done} released, {waiting} waiting for review\n")
    elif args.step == "mark":
        hide: dict[str, tuple[Box, ...]] = {}
        for name, box in args.hide:
            hide[name] = (*hide.get(name, ()), box)
        review = Review(hide=hide, drop=tuple(args.drop), hide_text=tuple(args.hide_text))
        mark(folder, args.listing, args.reviewer, review)
    else:
        for path in pending(folder, args.reviewer):
            sys.stdout.write(f"{path}\n")
            for photo in load_fixture(path).photos:
                file = folder / str(photo.file)
                with Image.open(file) as image:
                    sys.stdout.write(f"  {file} {image.width}x{image.height}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
