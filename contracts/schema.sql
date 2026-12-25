-- The app's database (storage.db_path). Implemented by the store package only.
-- Datetimes: ISO 8601 text in UTC with fixed width, 'YYYY-MM-DDTHH:MM:SS.ffffff+00:00', so that
-- text order is time order. Booleans: 0 or 1. Yen: INTEGER. JSON columns hold model_dump_json().
-- Set on every connection: PRAGMA foreign_keys = ON; PRAGMA journal_mode = WAL.
PRAGMA user_version = 3;

-- Opened listings, one row for each watch that opened it. Kept for relist matching; nothing here
-- identifies a seller.
CREATE TABLE listings (
    listing_id        TEXT NOT NULL,
    watch_id          TEXT NOT NULL,
    seller_hash       TEXT NOT NULL CHECK (length(seller_hash) = 32),
    title             TEXT NOT NULL,
    first_photo_hash  TEXT,
    last_total_jpy    INTEGER NOT NULL CHECK (last_total_jpy >= 0),
    listed_at         TEXT,
    first_seen_at     TEXT NOT NULL,
    alerted_total_jpy INTEGER,
    alerted_at        TEXT,
    PRIMARY KEY (listing_id, watch_id)
) STRICT;
CREATE INDEX listings_by_seller ON listings (seller_hash, first_seen_at DESC);
CREATE INDEX listings_by_first_seen ON listings (first_seen_at);

-- Descriptions and photo URLs (inside detail_json). Rows are DELETED after 30 days.
CREATE TABLE listing_content (
    listing_id         TEXT NOT NULL,
    watch_id           TEXT NOT NULL,
    detail_json        TEXT NOT NULL, -- ListingDetail
    filter_result_json TEXT NOT NULL, -- FilterResult
    PRIMARY KEY (listing_id, watch_id),
    FOREIGN KEY (listing_id, watch_id) REFERENCES listings (listing_id, watch_id) ON DELETE CASCADE
) STRICT;

-- Verdicts can quote the description, so they are DELETED after 30 days too.
CREATE TABLE judge_results (
    listing_id  TEXT NOT NULL,
    watch_id    TEXT NOT NULL,
    stage       TEXT NOT NULL CHECK (stage IN ('first', 'second')),
    result_json TEXT NOT NULL, -- JudgeResult
    judged_at   TEXT NOT NULL,
    PRIMARY KEY (listing_id, watch_id, stage),
    FOREIGN KEY (listing_id, watch_id) REFERENCES listings (listing_id, watch_id) ON DELETE CASCADE
) STRICT;

-- The re-read list (RereadEntry).
CREATE TABLE rereads (
    listing_id     TEXT NOT NULL,
    watch_id       TEXT NOT NULL,
    model_id       TEXT NOT NULL,
    last_total_jpy INTEGER NOT NULL,
    added_at       TEXT NOT NULL,
    next_read_at   TEXT NOT NULL,
    PRIMARY KEY (listing_id, watch_id),
    FOREIGN KEY (listing_id, watch_id) REFERENCES listings (listing_id, watch_id) ON DELETE CASCADE
) STRICT;
CREATE INDEX rereads_due ON rereads (next_read_at);

CREATE TABLE sold_samples (
    listing_id TEXT NOT NULL,
    model_id   TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('normal', 'junk')),
    total_jpy  INTEGER NOT NULL CHECK (total_jpy >= 0),
    seen_sold_at TEXT NOT NULL,
    -- Seller text, kept so that a usual price can be checked by eye. Emptied ('') after 30 days.
    -- NULL = read before version 3, by rules that took accessories for units: see UsualPrice.
    title      TEXT,
    PRIMARY KEY (listing_id, model_id)
) STRICT;
CREATE INDEX sold_samples_window ON sold_samples (model_id, kind, seen_sold_at DESC);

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
    listing_id TEXT NOT NULL,
    watch_id   TEXT NOT NULL,
    model_id   TEXT NOT NULL,
    total_jpy  INTEGER NOT NULL,
    draft_json TEXT NOT NULL, -- AlertDraft; purge blanks photo_url, risks and the wording of mods
    state      TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'sending', 'sent', 'cancelled')),
    late       INTEGER NOT NULL DEFAULT 0 CHECK (late IN (0, 1)),
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    message_id INTEGER,
    FOREIGN KEY (listing_id, watch_id) REFERENCES listings (listing_id, watch_id)
) STRICT;
CREATE INDEX alerts_by_listing ON alerts (listing_id);
CREATE INDEX alerts_by_state ON alerts (state, created_at);
-- One alert at a time may be waiting for a listing, whichever watch it is for.
CREATE UNIQUE INDEX alerts_one_open ON alerts (listing_id) WHERE state = 'pending';

-- slot 'rating' holds good or bad (the last press wins); slot 'mute' holds mute.
CREATE TABLE feedback (
    alert_id INTEGER NOT NULL REFERENCES alerts (alert_id),
    slot     TEXT NOT NULL CHECK (slot IN ('rating', 'mute')),
    kind     TEXT NOT NULL CHECK (kind IN ('good', 'bad', 'mute')),
    at       TEXT NOT NULL,
    PRIMARY KEY (alert_id, slot),
    CHECK ((slot = 'mute') = (kind = 'mute'))
) STRICT;

CREATE TABLE global_settings (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    junk_on        INTEGER NOT NULL DEFAULT 1 CHECK (junk_on IN (0, 1)),
    modded_on      INTEGER NOT NULL DEFAULT 1 CHECK (modded_on IN (0, 1)),
    paused         INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    blocked_reason TEXT,
    quiet_start_hour_jst INTEGER CHECK (quiet_start_hour_jst BETWEEN 0 AND 23),
    quiet_end_hour_jst   INTEGER CHECK (quiet_end_hour_jst BETWEEN 0 AND 23),
    poll_minutes         INTEGER CHECK (poll_minutes >= 1)
) STRICT;
INSERT INTO global_settings (id) VALUES (1);

-- The owner's watches. Rows are never deleted, so ids are never reused: the next is 'w' and the
-- highest number so far plus 1.
CREATE TABLE watches (
    watch_id   TEXT PRIMARY KEY,
    state      TEXT NOT NULL CHECK (state IN ('active', 'paused', 'deleted')),
    spec_json  TEXT NOT NULL, -- WatchSpec
    revision   INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

-- One row, raised by 1 in the same transaction as any change to watches.
CREATE TABLE watches_revision (
    id       INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
) STRICT;
INSERT INTO watches_revision (id, revision) VALUES (1, 1);

-- SettingsStore.get_state / set_state.
CREATE TABLE app_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;
