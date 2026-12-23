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

    def is_seen(self, listing_id: str, watch_id: str) -> bool:
        return self._store.get_record(listing_id, watch_id) is not None

    def photo_hash(self, photo: Photo) -> str:
        return hash_photo(photo.content)

    def check(
        self, listing: ListingDetail, watch_id: str, first_photo_hash: str | None, total_jpy: int
    ) -> DedupResult:
        if self.is_seen(listing.listing_id, watch_id):
            return DedupResult(status=DedupStatus.SEEN)
        # Alerts for any watch count. Lowest total first, so the first match is the one to compare.
        alerted = sorted(
            (
                (r.alerted_total_jpy, r)
                for r in self._store.records_by_seller(listing.seller_hash)
                if r.alerted_total_jpy is not None
            ),
            key=lambda found: (found[0], found[1].listing_id),
        )
        title = normalise_title(listing.title)
        for lowest, r in alerted:
            same_title = title and normalise_title(r.title) == title
            if r.listing_id == listing.listing_id or same_title:
                cheaper = fell_enough(total_jpy, lowest, self._deal)
                status = DedupStatus.RELIST_CHEAPER if cheaper else DedupStatus.RELIST
                return DedupResult(status=status, matched_listing_id=r.listing_id)
        for _, r in alerted:
            if same_photo(r.first_photo_hash, first_photo_hash):
                return DedupResult(
                    status=DedupStatus.POSSIBLE_RELIST, matched_listing_id=r.listing_id
                )
        return DedupResult(status=DedupStatus.NEW)


def create_deduper(store: Store, config: Config) -> Deduper:
    return StoreDeduper(store, config)
