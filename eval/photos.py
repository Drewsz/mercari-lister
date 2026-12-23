"""Photo files of recorded fixtures."""

from collections.abc import Callable, Mapping
from pathlib import Path

from contracts.fixtures import ListingFixture
from contracts.models import Photo

_MAGIC = ((b"\x89PNG", "image/png"), (b"GIF8", "image/gif"), (b"RIFF", "image/webp"))


def photo_from(url: str, content: bytes) -> Photo:
    kind = next((k for magic, k in _MAGIC if content.startswith(magic)), "image/jpeg")
    return Photo(url=url, media_type=kind, content=content)


def recorded_photo(folders: Mapping[str, Path]) -> Callable[[ListingFixture, int], bytes]:
    def read(f: ListingFixture, index: int) -> bytes:
        file = f.photos[index].file
        if file is None:
            raise ValueError(f"{f.fixture_id}: photo without a file")
        return (folders[f.fixture_id] / file).read_bytes()

    return read
