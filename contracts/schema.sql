-- The app's database (storage.db_path). Implemented by the store package only.
-- Datetimes: ISO 8601 text in UTC with fixed width, 'YYYY-MM-DDTHH:MM:SS.ffffff+00:00', so that
-- text order is time order. Booleans: 0 or 1. Yen: INTEGER. JSON columns hold model_dump_json().
-- Set on every connection: PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL.
PRAGMA user_version = 1;

-- Opened listings. Kept for relist matching; nothing here identifies a seller.
CREATE TABLE listings (
    listing_id        TEXT PRIMARY KEY,
    pack_id           TEXT NOT NULL,
    seller_hash       TEXT NOT NULL CHECK (length(seller_hash) = 32),
    title             TEXT NOT NULL,
    first_photo_hash  TEXT,
    last_total_jpy    INTEGER NOT NULL CHECK (last_total_jpy >= 0),
    listed_at         TEXT,
    first_seen_at     TEXT NOT NULL,
    alerted_total_jpy INTEGER,
    alerted_at        TEXT
) STRICT;
CREATE INDEX listings_by_seller ON listings (seller_hash, first_seen_at DESC);
CREATE INDEX listings_by_first_seen ON listings (first_seen_at);

-- Descriptions and photo URLs (inside detail_json). Rows are DELETED after 30 days.
CREATE TABLE listing_content (
    listing_id         TEXT PRIMARY KEY REFERENCES listings (listing_id) ON DELETE CASCADE,
    detail_json        TEXT NOT NULL, -- ListingDetail
    filter_result_json TEXT NOT NULL  -- FilterResult
) STRICT;

-- Verdicts can quote the description, so they are DELETED after 30 days too.
CREATE TABLE judge_results (
    listing_id  TEXT NOT NULL REFERENCES listings (listing_id) ON DELETE CASCADE,
    stage       TEXT NOT NULL CHECK (stage IN ('first', 'second')),
    result_json TEXT NOT NULL, -- JudgeResult
    judged_at   TEXT NOT NULL,
    PRIMARY KEY (listing_id, stage)
) STRICT;

CREATE TABLE watchlist (
    listing_id     TEXT PRIMARY KEY REFERENCES listings (listing_id) ON DELETE CASCADE,
    model_id       TEXT NOT NULL,
    last_total_jpy INTEGER NOT NULL,
    added_at       TEXT NOT NULL,
    next_read_at   TEXT NOT NULL
) STRICT;
CREATE INDEX watchlist_due ON watchlist (next_read_at);

CREATE TABLE sold_samples (
    listing_id TEXT NOT NULL,
    model_id   TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('normal', 'junk')),
    total_jpy  INTEGER NOT NULL CHECK (total_jpy >= 0),
    sold_at    TEXT NOT NULL,
    PRIMARY KEY (listing_id, model_id)
) STRICT;
CREATE INDEX sold_samples_window ON sold_samples (model_id, kind, sold_at DESC);

CREATE TABLE usual_prices (
    model_id     TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('normal', 'junk')),
    median_jpy   INTEGER, -- NULL = not enough data
    sample_count INTEGER NOT NULL,
    computed_at  TEXT NOT NULL,
    PRIMARY KEY (model_id, kind)
) STRICT;

CREATE TABLE alerts (
    alert_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL REFERENCES listings (listing_id),
    model_id   TEXT NOT NULL,
    total_jpy  INTEGER NOT NULL,
    draft_json TEXT NOT NULL, -- AlertDraft; purge blanks photo_url and decision.risks in it
    state      TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sending', 'sent')),
    late       INTEGER NOT NULL DEFAULT 0 CHECK (late IN (0, 1)),
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    message_id INTEGER
) STRICT;
CREATE INDEX alerts_by_listing ON alerts (listing_id);
CREATE INDEX alerts_by_state ON alerts (state, created_at);
-- One alert at a time may be on its way for a listing.
CREATE UNIQUE INDEX alerts_one_open ON alerts (listing_id) WHERE state IN ('pending', 'sending');

-- slot 'rating' holds good or bad (the last press wins); slot 'mute' holds mute.
CREATE TABLE feedback (
    alert_id INTEGER NOT NULL REFERENCES alerts (alert_id),
    slot     TEXT NOT NULL CHECK (slot IN ('rating', 'mute')),
    kind     TEXT NOT NULL CHECK (kind IN ('good', 'bad', 'mute')),
    at       TEXT NOT NULL,
    PRIMARY KEY (alert_id, slot),
    CHECK ((slot = 'mute') = (kind = 'mute'))
) STRICT;

CREATE TABLE model_settings (
    model_id       TEXT PRIMARY KEY,
    muted          INTEGER NOT NULL DEFAULT 0 CHECK (muted IN (0, 1)),
    max_normal_jpy INTEGER,
    max_junk_jpy   INTEGER
) STRICT;

CREATE TABLE global_settings (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    junk_on        INTEGER NOT NULL DEFAULT 1 CHECK (junk_on IN (0, 1)),
    modded_on      INTEGER NOT NULL DEFAULT 1 CHECK (modded_on IN (0, 1)),
    paused         INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    blocked_reason TEXT
) STRICT;
INSERT INTO global_settings (id) VALUES (1);

-- SettingsStore.get_state / set_state.
CREATE TABLE app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;
