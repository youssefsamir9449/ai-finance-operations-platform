"""A durable idempotency store over SQL, with the unique key enforced by the database.

The reference implementation is SQLite (standard library only, one file, real transactions), and the
same DDL is shipped in `migrations/0001_external_operations.sql` for the Postgres deployment. What
matters is not the engine but the properties: one row per logical operation, a primary key on the
idempotency key, an atomic claim, and a stored remote reference that survives a process restart.

A store that cannot answer must not fall back to an unprotected create, so every failure here raises
`IdempotencyStoreUnavailable` rather than returning "no record".
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from finance_platform.domain.idempotency import (
    IdempotencyConflict,
    IdempotencyRecord,
    IdempotencyStoreUnavailable,
    OperationInProgress,
    OperationState,
)

#: The schema, kept in step with migrations/0001_external_operations.sql.
SCHEMA = """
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
"""


class SqlIdempotencyStore:
    """Durable, concurrency-safe idempotency records in one SQLite database file."""

    def __init__(self, path: str | Path, *, timeout: float = 5.0) -> None:
        self.path = str(path)
        self._timeout = timeout
        self._initialise()

    # -- plumbing --------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=self._timeout, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialise(self) -> None:
        try:
            with self._connect() as connection:
                connection.executescript(SCHEMA)
        except sqlite3.Error as exc:  # pragma: no cover - a broken filesystem
            raise IdempotencyStoreUnavailable(f"the idempotency store could not be opened: {exc}")

    # -- IdempotencyStore ------------------------------------------------
    def claim(
        self, *, key: str, operation: str, fingerprint: str
    ) -> tuple[IdempotencyRecord, bool]:
        """Claim the key in one write transaction.

        `BEGIN IMMEDIATE` takes the write lock before the read, so two processes racing on the same
        key cannot both see "no record": the second one sees the first one's row and is refused.
        """
        now = datetime.now(tz=timezone.utc).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM external_operations WHERE idempotency_key = ?", (key,)
            ).fetchone()
            if row is not None:
                record = _record(row)
                if record.operation != operation or record.fingerprint != fingerprint:
                    connection.execute("ROLLBACK")
                    raise IdempotencyConflict(
                        f"{key} was already used for a different operation or payload "
                        f"({record.operation}); refusing to treat it as the same write"
                    )
                connection.execute("COMMIT")
                return record, False
            connection.execute(
                "INSERT INTO external_operations "
                "(idempotency_key, operation, payload_fingerprint, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, operation, fingerprint, OperationState.PENDING.value, now, now),
            )
            row = connection.execute(
                "SELECT * FROM external_operations WHERE idempotency_key = ?", (key,)
            ).fetchone()
            connection.execute("COMMIT")
        except IdempotencyConflict:
            raise
        except sqlite3.IntegrityError as exc:
            # The primary key did the work: another writer claimed it between our read and insert.
            raise concurrent_claim_error(self, key, operation, fingerprint, exc) from exc
        except sqlite3.Error as exc:
            raise IdempotencyStoreUnavailable(f"the idempotency claim failed: {exc}") from exc
        finally:
            connection.close()
        if row is None:  # pragma: no cover - the row was just written
            raise IdempotencyStoreUnavailable(f"the claim for {key} was not stored")
        return _record(row), True

    def complete(self, key: str, *, remote_ref: str) -> IdempotencyRecord | None:
        return self.transition(
            key,
            expected=(OperationState.PENDING, OperationState.UNCERTAIN),
            state=OperationState.SUCCEEDED,
            remote_ref=remote_ref,
        )

    def fail(self, key: str, *, detail: str) -> IdempotencyRecord | None:
        return self.transition(
            key, expected=(OperationState.PENDING,), state=OperationState.FAILED, detail=detail
        )

    def mark_uncertain(self, key: str, *, detail: str) -> IdempotencyRecord | None:
        return self.transition(
            key,
            expected=(OperationState.PENDING,),
            state=OperationState.UNCERTAIN,
            detail=detail,
        )

    def attempt(self, key: str) -> IdempotencyRecord | None:
        """Count a recovery attempt while the claim is still `pending`, in one write transaction.

        The conditional update increments only while the row is pending, but it leaves that state
        unchanged. It does not reserve ownership or provide an exclusive takeover: concurrent callers
        may each increment the counter while the row remains pending. The writer still treats an
        expired claim as reconciliation-only and never uses this counter update as permission to create.
        """
        now = datetime.now(tz=timezone.utc).isoformat()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE external_operations SET attempts = attempts + 1, updated_at = ? "
                "WHERE idempotency_key = ? AND state = ?",
                (now, key, OperationState.PENDING.value),
            )
            row = connection.execute(
                "SELECT * FROM external_operations WHERE idempotency_key = ?", (key,)
            ).fetchone()
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            raise IdempotencyStoreUnavailable(f"the attempt could not be recorded: {exc}") from exc
        finally:
            connection.close()
        if cursor.rowcount == 0 or row is None:
            return None
        return _record(row)

    def get(self, key: str) -> IdempotencyRecord | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM external_operations WHERE idempotency_key = ?", (key,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise IdempotencyStoreUnavailable(f"the idempotency record could not be read: {exc}")
        finally:
            connection.close()
        return _record(row) if row is not None else None

    def transition(
        self,
        key: str,
        *,
        expected: tuple[OperationState, ...],
        state: OperationState,
        detail: str = "",
        remote_ref: str | None = None,
    ) -> IdempotencyRecord | None:
        """Compare-and-set: the WHERE clause carries the states this attempt is allowed to move from."""
        if not expected:  # pragma: no cover - the writer always names its expected states
            raise IdempotencyStoreUnavailable("a transition must name the states it may move from")
        placeholders = ", ".join("?" for _ in expected)
        assignments = ["state = ?", "updated_at = ?"]
        values: list[object] = [state.value, datetime.now(tz=timezone.utc).isoformat()]
        if detail:
            assignments.append("detail = ?")
            values.append(detail)
        if remote_ref is not None:
            assignments.append("remote_ref = ?")
            values.append(remote_ref)
        values.append(key)
        values.extend(item.value for item in expected)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"UPDATE external_operations SET {', '.join(assignments)} "
                f"WHERE idempotency_key = ? AND state IN ({placeholders})",
                tuple(values),
            )
            row = connection.execute(
                "SELECT * FROM external_operations WHERE idempotency_key = ?", (key,)
            ).fetchone()
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            raise IdempotencyStoreUnavailable(f"the idempotency transition failed: {exc}") from exc
        finally:
            connection.close()
        if cursor.rowcount == 0 or row is None:
            return None
        return _record(row)

def concurrent_claim_error(
    store: "SqlIdempotencyStore",
    key: str,
    operation: str,
    fingerprint: str,
    exc: Exception,
) -> Exception:
    """Classify a lost claim race using both parts of the requested operation identity.

    The primary-key winner is an in-progress retry only when both its operation and fingerprint
    match. A mismatch in either value is a conflict; a winner that cannot be read is a store failure.
    """
    try:
        winner = store.get(key)
    except IdempotencyStoreUnavailable as read_error:
        return read_error
    if winner is None:
        return IdempotencyStoreUnavailable(
            f"{key} was claimed concurrently and the claim cannot be read: {exc}"
        )
    if winner.operation != operation or winner.fingerprint != fingerprint:
        return IdempotencyConflict(
            f"{key} was already used for a different operation or payload "
            f"({winner.operation}); refusing to treat it as the same write"
        )
    return OperationInProgress(
        f"{key} was claimed concurrently by another attempt (now {winner.state.value}); creating "
        "again could duplicate the document"
    )


def _record(row: sqlite3.Row) -> IdempotencyRecord:
    return IdempotencyRecord(
        key=str(row["idempotency_key"]),
        operation=str(row["operation"]),
        fingerprint=str(row["payload_fingerprint"]),
        state=OperationState(str(row["state"])),
        remote_ref=str(row["remote_ref"] or ""),
        detail=str(row["detail"] or ""),
        attempts=int(row["attempts"] or 0),
        created_at=_parse(row["created_at"]),
        updated_at=_parse(row["updated_at"]),
    )


def _parse(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:  # pragma: no cover - the store only writes ISO timestamps
        return None


__all__ = ["SCHEMA", "SqlIdempotencyStore", "concurrent_claim_error"]
