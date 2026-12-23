-- The spend ledger (storage.ledger_path), a file of its own shared by all checkouts and processes.
-- Implemented by judge/ledger.py only. Same conventions as schema.sql.
-- Counted spend of a row = COALESCE(actual_micro_usd, estimate_micro_usd).
PRAGMA user_version = 1;

CREATE TABLE spend (
    entry_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope              TEXT NOT NULL CHECK (scope IN ('running', 'build')),
    jst_day            TEXT NOT NULL, -- YYYY-MM-DD of created_at in JST; the running cap's window
    purpose            TEXT NOT NULL,
    ai_model           TEXT NOT NULL,
    listing_id         TEXT,
    estimate_micro_usd INTEGER NOT NULL CHECK (estimate_micro_usd >= 0),
    actual_micro_usd   INTEGER CHECK (actual_micro_usd >= 0), -- NULL = still reserved
    usage_json         TEXT, -- AIUsage
    created_at         TEXT NOT NULL,
    settled_at         TEXT,
    CHECK ((actual_micro_usd IS NULL) = (settled_at IS NULL))
) STRICT;
CREATE INDEX spend_by_scope ON spend (scope, jst_day);
