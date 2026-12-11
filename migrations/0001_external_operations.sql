-- Durable idempotency records for external writes.
--
-- Applied by SqlIdempotencyStore on first use in the SQLite deployment, and by the Postgres
-- deployment's migration runner as the reference DDL. The primary key is the guarantee: one row per
-- logical external write, so a replay cannot create a second remote document and a different payload
-- under the same key is a conflict rather than a write.

CREATE TABLE IF NOT EXISTS external_operations (
    idempotency_key     TEXT PRIMARY KEY,
    operation           TEXT NOT NULL,
    payload_fingerprint TEXT NOT NULL,
    state               TEXT NOT NULL,
    remote_ref          TEXT NOT NULL DEFAULT '',
    detail              TEXT NOT NULL DEFAULT '',
    attempts            INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS external_operations_state
    ON external_operations (state);
