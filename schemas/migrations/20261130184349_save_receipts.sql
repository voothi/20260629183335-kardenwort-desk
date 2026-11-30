CREATE TABLE IF NOT EXISTS save_receipts (
    request_id TEXT PRIMARY KEY,
    session_zid TEXT NOT NULL,
    digest TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_save_receipts_expiry ON save_receipts(expires_at);
CREATE TABLE IF NOT EXISTS save_receipt_clock (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    last_seen INTEGER NOT NULL
);
