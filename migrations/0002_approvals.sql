-- Durable approvals: one row per approval, one append-only row per transition.
--
-- A12 asks for the store that makes an approval survive a process and makes its single-use claim
-- atomic across processes. Both properties are the database's here: the primary key on
-- `approval_id` is what makes create-or-get atomic, and the compare-and-set in the store's
-- `compare_and_set` is what makes one winner out of concurrent claims.
--
-- The documents (request, decision, claim) are stored whole: an approval is only meaningful as the
-- exact thing that was approved, so the snapshot, the payload hash and the canonical version are
-- kept as they were recorded rather than reconstructed from columns.

CREATE TABLE IF NOT EXISTS approvals (
    approval_id       TEXT PRIMARY KEY,
    status            TEXT NOT NULL,
    version           INTEGER NOT NULL,
    customer_id       TEXT NOT NULL,
    site              TEXT NOT NULL,
    legal_entity      TEXT NOT NULL,
    company           TEXT NOT NULL,
    process_id        TEXT NOT NULL,
    workflow_id       TEXT NOT NULL,
    doctype           TEXT NOT NULL,
    subject_ref       TEXT NOT NULL,
    document_ref      TEXT NOT NULL DEFAULT '',
    payload_hash      TEXT NOT NULL,
    canonical_version TEXT NOT NULL,
    amount            TEXT NOT NULL,
    requested_by      TEXT NOT NULL,
    required_role     TEXT NOT NULL DEFAULT '',
    generation        INTEGER NOT NULL DEFAULT 0,
    detail            TEXT NOT NULL DEFAULT '',
    superseded_by     TEXT,
    operation_id      TEXT NOT NULL DEFAULT '',
    request_doc       TEXT NOT NULL,
    record_doc        TEXT,
    claim_doc         TEXT,
    created_at        TEXT NOT NULL,
    expires_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS approvals_status ON approvals (status);
CREATE INDEX IF NOT EXISTS approvals_customer ON approvals (customer_id, process_id);

CREATE TABLE IF NOT EXISTS approval_transitions (
    approval_id  TEXT NOT NULL,
    version      INTEGER NOT NULL,
    from_status  TEXT NOT NULL,
    to_status    TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    changes      TEXT NOT NULL DEFAULT '{}',
    changed_at   TEXT NOT NULL,
    PRIMARY KEY (approval_id, version)
);
