"""The relist rule of contracts.interfaces.Deduper."""

import re
import unicodedata

from contracts.config import Config
from contracts.interfaces import Deduper, Store
from contracts.models import DedupResult, DedupStatus, ListingDetail, Photo
from contracts.rules import fell_enough
from dealfinder.dedup.photo import hash_photo, same_photo


def normalise_title(title: str) -> str:
    """Letters and digits only, full-width and upper-case folded, so that added spaces, brackets
    or stars change nothing. Numbers stay: 本体① and 本体② are two items."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", title).casefold())


class StoreDeduper:
    def __init__(self, store: Store, config: Config) -> None:
        self._store = store
        self._deal = config.deal

    def is_seen(self, listing_id: str) -> bool:
        return self._store.get_record(listing_id) is not None

    def photo_hash(self, photo: Photo) -> str:
        return hash_photo(photo.content)

    def check(
        self, listing: ListingDetail, first_photo_hash: str | None, total_jpy: int
    ) -> DedupResult:
        if self.is_seen(listing.listing_id):
            return DedupResult(status=DedupStatus.SEEN)
        title = normalise_title(listing.title)
        alerted = sorted(
            (r.alerted_total_jpy, r.listing_id, r)
            for r in self._store.records_by_seller(listing.seller_hash)
            if r.alerted_total_jpy is not None
        )
        # Lowest total first, so the first match is the one to compare with.
        for lowest, match, record in alerted:
            same_title = title and normalise_title(record.title) == title
            if same_title or same_photo(record.first_photo_hash, first_photo_hash):
                cheaper = fell_enough(total_jpy, lowest, self._deal)
                status = DedupStatus.RELIST_CHEAPER if cheaper else DedupStatus.RELIST
                return DedupResult(status=status, matched_listing_id=match)
        return DedupResult(status=DedupStatus.NEW)


def create_deduper(store: Store, config: Config) -> Deduper:
    return StoreDeduper(store, config)
