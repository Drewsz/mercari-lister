"""ListingFilter: contracts.matching applied to listings. It has no rules of its own."""

from contracts import matching
from contracts.interfaces import ListingFilter
from contracts.models import FilterResult, ListingDetail, ListingSummary, SoldClass
from contracts.watches import Targets


class WatchFilter:
    def __init__(self, targets: Targets) -> None:
        self._targets = targets  # looked up on every call: the owner edits watches at any time

    def check_summary(self, listing: ListingSummary, watch_id: str) -> FilterResult:
        return matching.filter_listing(self._targets[watch_id], listing, title_only=True)

    def check_detail(self, listing: ListingDetail, watch_id: str) -> FilterResult:
        return matching.filter_listing(self._targets[watch_id], listing)

    def classify_sold(self, listing: ListingSummary, watch_id: str) -> SoldClass | None:
        return matching.classify_sold(self._targets[watch_id], listing)


def create_filter(targets: Targets) -> ListingFilter:
    return WatchFilter(targets)
