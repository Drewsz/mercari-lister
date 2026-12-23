"""Only what would repeat an alert, hide a deal or stop the app."""

import io
import struct
import zlib
from pathlib import Path

import pytest
from PIL import Image

from contracts.models import DedupStatus, FilterResult, ListingDetail, ListingRecord, Photo
from dealfinder.dedup import create_deduper
from fakes import World, invented_fixtures, make_world
from fakes.source import draw


def photo(content: bytes) -> Photo:
    return Photo(
        url="https://photos.example.invalid/1.jpg", media_type="image/jpeg", content=content
    )


def jpeg(image: Image.Image, quality: int = 90) -> bytes:
    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=quality)
    return out.getvalue()


@pytest.fixture
def w(tmp_path: Path) -> World:
    return make_world(tmp_path)


def listing(listing_id: str, title: str) -> ListingDetail:
    base = invented_fixtures()["good-gba-sp"].listing
    return base.model_copy(update={"listing_id": listing_id, "title": title})


def save(w: World, item: ListingDetail, photo_hash: str | None, alerted: int | None) -> None:
    """Saved, and alerted at that total if given."""
    record = w.store.save_listing(item, FilterResult(pack_id="gba-sp"), photo_hash, 9999)
    changed: ListingRecord = record.model_copy(update={"alerted_total_jpy": alerted})
    w.store._records[item.listing_id] = changed


def test_only_alerted_listings_suppress_and_ten_percent_is_exact(w: World) -> None:
    deduper = create_deduper(w.store, w.config)
    relist = listing("m3", "【ＧＢＡ　ＳＰ】本体★")
    save(w, listing("m0", "GBA SP 本体"), None, None)
    assert deduper.check(relist, None, 9000).status is DedupStatus.NEW
    save(w, listing("m1", "GBA SP 本体"), None, 10_000)
    save(w, listing("m2", "gba sp本体"), None, 12_000)
    assert deduper.check(relist, None, 9001).status is DedupStatus.RELIST
    cheaper = deduper.check(relist, None, 9000)
    assert (cheaper.status, cheaper.matched_listing_id) == (DedupStatus.RELIST_CHEAPER, "m1")
    assert deduper.check(listing("m1", "x"), None, 1).status is DedupStatus.SEEN
    other_seller = relist.model_copy(update={"seller_hash": "0" * 32})
    assert deduper.check(other_seller, None, 9500).status is DedupStatus.NEW
    assert deduper.check(listing("m4", "GBA SP 本体②"), None, 9500).status is DedupStatus.NEW


def test_reuploaded_photo_matches_and_another_or_blank_one_does_not(w: World) -> None:
    deduper = create_deduper(w.store, w.config)
    picture = Image.open(io.BytesIO(draw("a")))
    save(w, listing("m1", "old"), deduper.photo_hash(photo(jpeg(picture))), 10_000)
    again = deduper.photo_hash(photo(jpeg(picture.resize((190, 170)), quality=45)))
    other = deduper.photo_hash(photo(draw("b")))
    assert deduper.check(listing("m2", "new"), again, 9500).status is DedupStatus.RELIST
    assert deduper.check(listing("m2", "new"), other, 9500).status is DedupStatus.NEW
    blank = deduper.photo_hash(photo(jpeg(Image.new("L", (300, 300), 250))))
    save(w, listing("m3", "blank"), blank, 10_000)
    assert deduper.check(listing("m4", "new"), blank, 9500).status is DedupStatus.NEW


def png_claiming(side: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0)
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\0" * 1000))
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


@pytest.mark.parametrize(
    "content",
    [b"<html>not found</html>", draw("a")[:600], png_claiming(7000), png_claiming(60_000)],
    ids=["html", "truncated", "too-big", "bomb"],
)
def test_bad_image_is_a_value_error(w: World, content: bytes) -> None:
    with pytest.raises(ValueError, match="not a usable image"):
        create_deduper(w.store, w.config).photo_hash(photo(content))
