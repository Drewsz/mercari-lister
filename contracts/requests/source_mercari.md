# Requests from source_mercari

Seen on real pages on 2026-12-23 (one search page, one item page). None of these blocks the work.

1. **SellerRating.** The page shows stars and a review count ("5段階評価中5", "649件のレビュー"), not good and
   bad counts. Smallest change: `SellerRating(stars: float 0-5, reviews: int)`. Until then
   `seller_rating` is always None.
2. **Times.** The item page shows only a relative age ("4分前"), so `listed_at` is rough: minutes, hours
   or days, None from a month on. It may move when the seller edits; not proven either way. No sale
   time has been seen, so `sold_at` is None and pricing falls back to `observed_at`. The sold search
   is sorted by listing time, not sale time. Please say so in the docstrings of `ListingSummary`.
3. **TRADING.** Mercari's own sold filter is `sold_out|trading`, so SOLD includes trading and TRADING is
   never returned. Please note it at `ListingStatus`.
4. **ListingSource.search.** Please note: auctions and Shops products are left out, and on a repeated
   first page the older listings may come from memory, with their own `observed_at`.
5. **Fixture photos.** A recorded listing that the filter drops has no photos (they are not fetched), and
   photos are cut at 10. `photo_urls` is shortened to match and `note` gives the real number.
6. **Retention.** Recorded fixtures hold descriptions and photos. Does the 30-day limit apply to them?
   Nothing deletes them today.
