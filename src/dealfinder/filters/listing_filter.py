"""ListingFilter: contracts.matching applied to listings. It has no word rules of its own."""

from collections.abc import Mapping

from contracts.interfaces import ListingFilter
from contracts.matching import match_text, reference_result
from contracts.models import (
    FilterResult,
    ListingDetail,
    ListingStatus,
    ListingSummary,
    PriceKind,
    SoldClass,
)
from contracts.packs import Pack


class PackFilter:
    def __init__(self, packs: Mapping[str, Pack]) -> None:
        self._packs = dict(packs)

    def check_summary(self, listing: ListingSummary, pack_id: str) -> FilterResult:
        # Title only, even if given a ListingDetail. What the title alone drops, the description
        # could not have saved, so nothing is lost by not opening it.
        return reference_result(
            self._packs[pack_id], listing.title, "", listing.price_jpy, listing.status
        )

    def check_detail(self, listing: ListingDetail, pack_id: str) -> FilterResult:
        return reference_result(
            self._packs[pack_id],
            listing.title,
            listing.description,
            listing.price_jpy,
            listing.status,
        )

    def classify_sold(self, listing: ListingSummary, pack_id: str) -> SoldClass | None:
        # The poll's price range is not applied: cutting off cheap or dear sales would bias the
        # median.
        pack = self._packs[pack_id]
        if listing.status is not ListingStatus.SOLD:
            return None
        m = match_text(pack, listing.title)
        if m.fake or m.skip or m.wrong_model:
            return None
        if m.bundle or m.mods_hardware or m.mods_firmware:
            return None
        if m.model_id is None or pack.price_model(m.model_id) != m.model_id:
            return None
        return SoldClass(model_id=m.model_id, kind=PriceKind.JUNK if m.junk else PriceKind.NORMAL)


def create_filter(packs: Mapping[str, Pack]) -> ListingFilter:
    return PackFilter(packs)
