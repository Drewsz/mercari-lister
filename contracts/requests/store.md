# store

1. **Need:** `class StoreError(DealfinderError)` in `errors.py`, "The database failed: disk full,
   locked, damaged". **Why:** `Store` has no named error for this, and callers must not see
   `sqlite3` errors. **Meanwhile:** plain `DealfinderError` while running, `ConfigError` when the
   file cannot be opened, has an unknown schema version or is another program's.
2. **`FakeStore.get_stored`** orders results by stage; the interface says oldest first. The real
   store sorts by `judged_at`. They differ only if a first read is repeated after a second.
3. **`FakeStore.purge`** skips listings whose content is already gone, so a verdict or alert saved
   after an earlier purge keeps its text. The real store goes by age alone. Smallest change: take
   `old` from `_records`, and count only those still in `_content`.
4. **`put_watch` and `create_alert`** raise `NotFound` for an unknown listing in both, but
   `interfaces.py` does not say so. Please add it.
