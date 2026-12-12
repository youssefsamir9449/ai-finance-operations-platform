"""A durable approval store over SQL, with the single-use claim enforced by the database.

Approvals are the authorization for money leaving an account, so losing them on a restart is not a
convenience problem: an approval that vanishes is a payment that cannot be explained, and an approval
that can be consumed twice is a payment that happens twice. This is the store that makes the record
survive a process, and it enforces the two properties the in-memory store can only promise:

* **one row per approval**, on a primary key, so `create_or_get` is atomic across processes;
* **compare-and-set on the version**, so two posting attempts cannot both consume one approval.

Every transition is appended to `approval_transitions` inside the same transaction as the state
change, so the history is a record of what happened rather than something reconstructed afterwards.

The reference implementation is SQLite (standard library, real transactions) and the same DDL is
shipped in `migrations/0002_approvals.sql` for the Postgres deployment. A store that cannot answer
raises `ApprovalStoreUnavailable` rather than returning "no approval": a posting that cannot be
authorized must stop, not proceed on the assumption that nothing was recorded.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Collection, Mapping, cast

from finance_platform.domain.approvals import (
    ApprovalDecision,
    ApprovalNotFound,
    AuthorizationContext,
    ApprovalRecord,
    ApprovalRequest,
    ApprovalState,
    ApprovalStatus,
    ApprovalStoreUnavailable,
    ConcurrentModification,
    InvalidApproval,
    InvalidTransition,
    PostingClaim,
    is_legal_transition,
)
from finance_platform.domain.canonical import ApprovalIdentity
from finance_platform.domain.ids import utcnow
from finance_platform.security.context import ActorKind

#: The schema, kept in step with migrations/0002_approvals.sql. The scalar columns are the ones a
#: query or an operator needs; the documents are stored whole, because an approval is only meaningful
#: as the exact thing that was approved.
SCHEMA = """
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
"""


def _iso(value: datetime | None) -> str:
    return value.isoformat() if value is not None else ""


def _parse(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:  # pragma: no cover - the store only writes ISO timestamps
        return None


def _encode(value: Any) -> Any:
    """JSON-safe form of the approval's documents, without losing a field to a default repr."""
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, ActorKind):
        return {"__actor_kind__": value.value}
    if isinstance(value, ApprovalStatus):
        return {"__status__": value.value}
    if isinstance(value, Mapping):
        return {
            str(key): _encode(item)
            for key, item in cast("Mapping[object, object]", value).items()
        }
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in cast("Collection[object]", value)]
    if hasattr(value, "value") and type(value).__name__.endswith("Enum"):  # any other enum
        return value.value
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        mapping = cast("Mapping[str, Any]", value)
        if set(mapping) == {"__datetime__"}:
            return _parse(mapping["__datetime__"])
        if set(mapping) == {"__actor_kind__"}:
            return ActorKind(mapping["__actor_kind__"])
        if set(mapping) == {"__status__"}:
            return ApprovalStatus(mapping["__status__"])
        return {key: _decode(item) for key, item in mapping.items()}
    if isinstance(value, list):
        return [_decode(item) for item in cast("list[object]", value)]
    return value


def _dumps(value: Any) -> str:
    return json.dumps(_encode(value), sort_keys=True)


def _loads(value: str | None) -> Any:
    return _decode(json.loads(value)) if value else None


def _identity_mapping(identity: ApprovalIdentity) -> dict[str, Any]:
    return {
        "customer_id": identity.customer_id,
        "site": identity.site,
        "legal_entity": identity.legal_entity,
        "company": identity.company,
        "process_id": identity.process_id,
        "workflow_id": identity.workflow_id,
        "doctype": identity.doctype,
        "subject_ref": identity.subject_ref,
        "document_ref": identity.document_ref,
    }


class SqlApprovalStore:
    """Durable approvals in one SQLite database file, with Postgres DDL alongside."""

    durable = True

    def __init__(self, path: str | Path, *, timeout: float = 5.0) -> None:
        self.path = str(path)
        self._timeout = timeout
        self._initialise()

    # -- plumbing --------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        """Open the store, or raise the storage contract's own error.

        Every operation opens its own connection, so a connection that cannot be established is a
        failure of every one of them. Normalising it here - rather than in each caller - is what keeps
        a missing directory, a permission error or a locked file from escaping as a raw `sqlite3`
        error that callers do not handle. The original exception is chained.
        """
        try:
            connection = sqlite3.connect(self.path, timeout=self._timeout, isolation_level=None)
        except sqlite3.Error as exc:
            raise ApprovalStoreUnavailable(
                f"the approval store could not be opened: {exc}"
            ) from exc
        connection.row_factory = sqlite3.Row
        return connection

    def _initialise(self) -> None:
        try:
            with self._connect() as connection:
                connection.executescript(SCHEMA)
        except sqlite3.Error as exc:  # pragma: no cover - a broken filesystem
            raise ApprovalStoreUnavailable(f"the approval store could not be opened: {exc}")

    # -- the store contract ----------------------------------------------
    def create(self, state: ApprovalState) -> ApprovalState:
        created, _ = self._insert(state, or_get=False)
        return created

    def create_or_get(self, state: ApprovalState) -> tuple[ApprovalState, bool]:
        return self._insert(state, or_get=True)

    def get(self, approval_id: str) -> ApprovalState | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise ApprovalStoreUnavailable(f"the approval could not be read: {exc}") from exc
        finally:
            connection.close()
        return _state(row) if row is not None else None

    def compare_and_set(
        self,
        approval_id: str,
        *,
        expected_version: int,
        expected: frozenset[ApprovalStatus],
        new_status: ApprovalStatus,
        changes: Mapping[str, Any],
    ) -> ApprovalState:
        """Move the approval, if and only if it is still where the caller thinks it is.

        The read and the write happen in one `BEGIN IMMEDIATE` transaction, so the version check is
        not a race: two posting attempts that both read version 3 cannot both write version 4. The
        transition table is checked here as well as in the in-memory store, because a store that
        trusts its caller to check the lifecycle is a store that will one day be called wrongly.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                connection.execute("COMMIT")
                raise ApprovalNotFound(f"no approval {approval_id}")
            current = _state(row)
            if current.version != expected_version or current.status not in expected:
                connection.execute("COMMIT")
                raise ConcurrentModification(
                    f"approval {approval_id} changed: expected "
                    f"{sorted(status.value for status in expected)} at version "
                    f"{expected_version}, found {current.status.value} at version "
                    f"{current.version}"
                )
            if not is_legal_transition(current.status, new_status):
                connection.execute("COMMIT")
                raise InvalidTransition(
                    f"{current.status.value} -> {new_status.value} is not a legal transition"
                )
            updated = _apply(current, new_status, changes)
            self._write(connection, updated)
            connection.execute(
                "INSERT INTO approval_transitions "
                "(approval_id, version, from_status, to_status, detail, changes, changed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    approval_id,
                    updated.version,
                    current.status.value,
                    new_status.value,
                    str(changes.get("detail") or ""),
                    _dumps(_audit_changes(changes)),
                    _now(),
                ),
            )
            connection.execute("COMMIT")
        except (ApprovalNotFound, ConcurrentModification, InvalidTransition):
            raise
        except sqlite3.Error as exc:
            raise ApprovalStoreUnavailable(f"the approval transition failed: {exc}") from exc
        finally:
            connection.close()
        return updated

    def history(self, approval_id: str) -> list[dict[str, Any]]:
        """The append-only record of what happened to this approval, oldest first."""
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM approval_transitions WHERE approval_id = ? ORDER BY version",
                (approval_id,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise ApprovalStoreUnavailable(f"the approval history could not be read: {exc}") from exc
        finally:
            connection.close()
        return [
            {
                "version": int(row["version"]),
                "from": str(row["from_status"]),
                "to": str(row["to_status"]),
                "detail": str(row["detail"]),
                "changes": json.loads(row["changes"] or "{}"),
                "changed_at": str(row["changed_at"]),
            }
            for row in rows
        ]

    def claim_for_operation(self, operation_id: str) -> str | None:
        """The approval that holds a posting claim for this operation, if one does."""
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT approval_id FROM approvals WHERE operation_id = ? AND status = ?",
                (operation_id, ApprovalStatus.POSTING_CLAIMED.value),
            ).fetchone()
        except sqlite3.Error as exc:
            raise ApprovalStoreUnavailable(f"the claim could not be read: {exc}") from exc
        finally:
            connection.close()
        return str(row["approval_id"]) if row is not None else None

    # -- internals -------------------------------------------------------
    def _insert(self, state: ApprovalState, *, or_get: bool) -> tuple[ApprovalState, bool]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM approvals WHERE approval_id = ?", (state.approval_id,)
            ).fetchone()
            if existing is not None:
                connection.execute("COMMIT")
                if or_get:
                    return _state(existing), False
                raise InvalidApproval(f"approval {state.approval_id} already exists")
            self._write(connection, state)
            connection.execute(
                "INSERT INTO approval_transitions "
                "(approval_id, version, from_status, to_status, detail, changes, changed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    state.approval_id,
                    state.version,
                    "",
                    state.status.value,
                    "created",
                    "{}",
                    _now(),
                ),
            )
            connection.execute("COMMIT")
        except (InvalidApproval, ApprovalStoreUnavailable):
            raise
        except sqlite3.IntegrityError:
            # The primary key did the work: another writer created it between our read and insert.
            connection.execute("ROLLBACK")
            if or_get:
                existing = self.get(state.approval_id)
                if existing is not None:
                    return existing, False
            raise InvalidApproval(f"approval {state.approval_id} already exists")
        except sqlite3.Error as exc:
            raise ApprovalStoreUnavailable(f"the approval could not be stored: {exc}") from exc
        finally:
            connection.close()
        return state, True

    def _write(self, connection: sqlite3.Connection, state: ApprovalState) -> None:
        identity = state.request.identity
        claim = state.claim
        connection.execute(
            "INSERT INTO approvals ("
            "approval_id, status, version, customer_id, site, legal_entity, company, process_id, "
            "workflow_id, doctype, subject_ref, document_ref, payload_hash, canonical_version, "
            "amount, requested_by, required_role, generation, detail, superseded_by, operation_id, "
            "request_doc, record_doc, claim_doc, created_at, expires_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "?, ?, ?) "
            "ON CONFLICT(approval_id) DO UPDATE SET "
            "status = excluded.status, version = excluded.version, detail = excluded.detail, "
            "superseded_by = excluded.superseded_by, operation_id = excluded.operation_id, "
            "record_doc = excluded.record_doc, claim_doc = excluded.claim_doc, "
            "updated_at = excluded.updated_at",
            (
                state.approval_id,
                state.status.value,
                state.version,
                identity.customer_id,
                identity.site,
                identity.legal_entity,
                identity.company,
                identity.process_id,
                identity.workflow_id,
                identity.doctype,
                identity.subject_ref,
                identity.document_ref,
                state.request.payload_hash,
                state.request.canonical_version,
                state.request.amount,
                state.request.requested_by,
                state.request.required_role or "",
                state.request.generation,
                state.detail,
                state.superseded_by,
                claim.operation_id if claim is not None else "",
                _dumps(_request_document(state.request)),
                _dumps(_record_document(state.record)) if state.record is not None else None,
                _dumps(_claim_document(claim)) if claim is not None else None,
                _iso(state.request.created_at),
                _iso(state.request.expires_at),
                _now(),
            ),
        )


def _audit_changes(changes: Mapping[str, Any]) -> dict[str, Any]:
    """The transition's changes, with the nested records written as their own documents."""
    audit: dict[str, Any] = {}
    for key, value in changes.items():
        if key == "record" and value is not None:
            audit[key] = _record_document(value)
        elif key == "claim" and value is not None:
            audit[key] = _claim_document(value)
        else:
            audit[key] = value
    return audit


def _now() -> str:
    return utcnow().isoformat()


def _request_document(request: ApprovalRequest) -> dict[str, Any]:
    return {
        "approval_id": request.approval_id,
        "identity": _identity_mapping(request.identity),
        "payload_hash": request.payload_hash,
        "snapshot": dict(request.snapshot),
        "canonical_version": request.canonical_version,
        "amount": request.amount,
        "requested_by": request.requested_by,
        "required_role": request.required_role,
        "policy": dict(request.policy),
        "created_at": request.created_at,
        "expires_at": request.expires_at,
        "authorization": dict(request.authorization.as_mapping()),
        "context_hash": request.context_hash,
        "generation": request.generation,
    }


def _record_document(record: ApprovalRecord) -> dict[str, Any]:
    return {
        "approval_id": record.approval_id,
        "decision": record.decision.value,
        "approver_id": record.approver_id,
        "approver_kind": record.approver_kind,
        "decided_at": record.decided_at,
        "payload_hash_seen": record.payload_hash_seen,
        "acknowledged_warnings": list(record.acknowledged_warnings),
        "comment": record.comment,
        "authorization": dict(record.authorization),
        "decision_ref": record.decision_ref,
    }


def _claim_document(claim: PostingClaim) -> dict[str, Any]:
    return {
        "operation_id": claim.operation_id,
        "document_ref": claim.document_ref,
        "claimed_by": claim.claimed_by,
        "claimed_at": claim.claimed_at,
    }


def _apply(
    current: ApprovalState, new_status: ApprovalStatus, changes: Mapping[str, Any]
) -> ApprovalState:
    """The state after a transition, with only the fields the transition is allowed to carry."""
    allowed = {"record", "claim", "superseded_by", "detail"}
    unknown = set(changes) - allowed
    if unknown:
        raise InvalidTransition(f"a transition does not change {sorted(unknown)}")
    return ApprovalState(
        request=current.request,
        status=new_status,
        record=changes.get("record", current.record),
        claim=changes.get("claim", current.claim),
        superseded_by=changes.get("superseded_by", current.superseded_by),
        detail=str(changes.get("detail", current.detail) or ""),
        version=current.version + 1,
    )


def _state(row: sqlite3.Row) -> ApprovalState:
    request_doc = cast("Mapping[str, Any]", _loads(row["request_doc"]) or {})
    identity_doc = cast("Mapping[str, Any]", request_doc.get("identity") or {})
    authorization_doc = cast("Mapping[str, Any]", request_doc.get("authorization") or {})
    authorization = AuthorizationContext(
        requested_by=str(authorization_doc.get("requested_by") or ""),
        amount=str(authorization_doc.get("amount") or "0"),
        required_role=authorization_doc.get("required_role") or None,
        policy=authorization_doc.get("policy") or {},
        metadata=authorization_doc.get("metadata") or {},
    )
    request = ApprovalRequest(
        approval_id=str(request_doc["approval_id"]),
        identity=ApprovalIdentity(**identity_doc),
        payload_hash=str(request_doc["payload_hash"]),
        snapshot=request_doc.get("snapshot") or {},
        canonical_version=str(request_doc["canonical_version"]),
        amount=str(request_doc["amount"]),
        requested_by=str(request_doc["requested_by"]),
        required_role=request_doc.get("required_role") or None,
        policy=request_doc.get("policy") or {},
        created_at=_parse(request_doc["created_at"]) or _now_datetime(),
        expires_at=_parse(request_doc["expires_at"]) or _now_datetime(),
        authorization=authorization,
        context_hash=str(request_doc.get("context_hash") or ""),
        generation=int(request_doc.get("generation") or 0),
    )
    record_doc = _loads(row["record_doc"])
    record = (
        ApprovalRecord(
            approval_id=str(record_doc["approval_id"]),
            decision=ApprovalDecision(str(record_doc["decision"])),
            approver_id=str(record_doc["approver_id"]),
            approver_kind=ActorKind(record_doc["approver_kind"]),
            decided_at=_parse(record_doc["decided_at"]) or _now_datetime(),
            payload_hash_seen=str(record_doc["payload_hash_seen"]),
            acknowledged_warnings=tuple(record_doc.get("acknowledged_warnings") or ()),
            comment=record_doc.get("comment"),
            authorization=record_doc.get("authorization") or {},
            decision_ref=str(record_doc.get("decision_ref") or ""),
        )
        if record_doc
        else None
    )
    claim_doc = _loads(row["claim_doc"])
    claim = (
        PostingClaim(
            operation_id=str(claim_doc["operation_id"]),
            document_ref=str(claim_doc["document_ref"]),
            claimed_by=str(claim_doc["claimed_by"]),
            claimed_at=_parse(claim_doc["claimed_at"]) or _now_datetime(),
        )
        if claim_doc
        else None
    )
    return ApprovalState(
        request=request,
        status=ApprovalStatus(str(row["status"])),
        record=record,
        claim=claim,
        superseded_by=row["superseded_by"],
        detail=str(row["detail"] or ""),
        version=int(row["version"]),
    )


def _now_datetime() -> datetime:
    return utcnow()


__all__ = ["SCHEMA", "SqlApprovalStore"]
