"""Durable idempotency for external writes.

Query-before-create is not idempotency. It narrows a race and it loses to a crash between the remote
create and the local confirmation, to two processes reading at the same moment, and to a retry that
arrives before the first write's response was stored. This module is the durable record the adapters
use instead:

* every logical external write has a stable key and a payload fingerprint;
* the record is claimed atomically in a store that enforces uniqueness on the key;
* a replay with the same key and the same payload returns the recorded remote reference instead of
  writing again;
* a replay with the same key and a different payload is a conflict, not a second write;
* a write whose remote outcome is unknown is recorded as `uncertain` and is **not** retried blindly:
  it is reconciled against the remote side, or it blocks until a human can reconcile it.

What this cannot do on its own is stop a duplicate on the remote side after a crash, because the
remote never saw the local record. That is why the writer asks the remote to carry the key too
(see `RemoteKeySupport`) and refuses to create again when the remote cannot be asked.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Mapping, Protocol

from finance_platform.domain.ids import utcnow
from finance_platform.integrations.base import ExternalServiceError


class IdempotencyError(Exception):
    """Base class for idempotency refusals."""


class IdempotencyConflict(IdempotencyError):
    """The key was already used for a different payload. Never a second write."""


class OperationInProgress(IdempotencyError):
    """Another attempt holds this key. Creating again could duplicate the remote document."""


class UncertainOperation(IdempotencyError):
    """A previous attempt's remote outcome is unknown and could not be reconciled."""


class IdempotencyStoreUnavailable(IdempotencyError):
    """The durable record could not be read or written, so no external write may happen."""


class OperationState(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class IdempotencyRecord:
    key: str
    operation: str
    fingerprint: str
    state: OperationState
    remote_ref: str = ""
    detail: str = ""
    attempts: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def stale(self) -> bool:
        return self.state is OperationState.PENDING


class IdempotencyStore(Protocol):
    """The durable record. Implementations must enforce uniqueness on `key` themselves."""

    def claim(
        self, *, key: str, operation: str, fingerprint: str
    ) -> tuple[IdempotencyRecord, bool]:
        """Atomically claim the key. Returns (record, created_now).

        Raises `IdempotencyConflict` when the key exists with a different fingerprint.
        """
        ...

    def complete(self, key: str, *, remote_ref: str) -> IdempotencyRecord | None:
        """PENDING or UNCERTAIN -> SUCCEEDED. None when the record had already moved on."""
        ...

    def fail(self, key: str, *, detail: str) -> IdempotencyRecord | None:
        """PENDING -> FAILED. None when the record had already moved on."""
        ...

    def mark_uncertain(self, key: str, *, detail: str) -> IdempotencyRecord | None:
        """PENDING -> UNCERTAIN. None when the record had already moved on."""
        ...

    def transition(
        self,
        key: str,
        *,
        expected: tuple[OperationState, ...],
        state: OperationState,
        detail: str = "",
        remote_ref: str | None = None,
    ) -> IdempotencyRecord | None:
        """Move the record only if it is still in one of `expected` states.

        Returns None when the record was not in an expected state, which is how a stale attempt
        learns that another worker already finished the operation: it must not overwrite a terminal
        state, and it must not invalidate an operation that is still in progress.
        """
        ...

    def get(self, key: str) -> IdempotencyRecord | None: ...


@dataclass
class InMemoryIdempotencyStore:
    """Test double. It enforces the same contract, and it is not durable: never deploy it."""

    records: dict[str, IdempotencyRecord] = field(default_factory=dict)

    def claim(
        self, *, key: str, operation: str, fingerprint: str
    ) -> tuple[IdempotencyRecord, bool]:
        existing = self.records.get(key)
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise IdempotencyConflict(
                    f"{key} was already used for a different payload "
                    f"({existing.operation}); refusing to treat it as the same write"
                )
            return existing, False
        now = utcnow()
        record = IdempotencyRecord(
            key=key,
            operation=operation,
            fingerprint=fingerprint,
            state=OperationState.PENDING,
            attempts=1,
            created_at=now,
            updated_at=now,
        )
        self.records[key] = record
        return record, True

    def _replace(self, key: str, **changes: Any) -> IdempotencyRecord:
        record = self.records.get(key)
        if record is None:
            raise IdempotencyStoreUnavailable(f"no idempotency record for {key}")
        updated = IdempotencyRecord(
            key=record.key,
            operation=record.operation,
            fingerprint=record.fingerprint,
            state=changes.get("state", record.state),
            remote_ref=changes.get("remote_ref", record.remote_ref),
            detail=changes.get("detail", record.detail),
            attempts=record.attempts,
            created_at=record.created_at,
            updated_at=utcnow(),
        )
        self.records[key] = updated
        return updated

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

    def get(self, key: str) -> IdempotencyRecord | None:
        return self.records.get(key)

    def transition(
        self,
        key: str,
        *,
        expected: tuple[OperationState, ...],
        state: OperationState,
        detail: str = "",
        remote_ref: str | None = None,
    ) -> IdempotencyRecord | None:
        if not expected:
            raise IdempotencyStoreUnavailable("a transition must name the states it may move from")
        record = self.records.get(key)
        if record is None or record.state not in expected:
            return None
        return self._replace(
            key,
            state=state,
            detail=detail or record.detail,
            remote_ref=record.remote_ref if remote_ref is None else remote_ref,
        )


@dataclass(frozen=True)
class WriteResult:
    """What one logical external write established."""

    remote_ref: str
    created: bool
    reused: bool = False
    detail: str = ""


def fingerprint_of(payload: Mapping[str, Any]) -> str:
    """A stable fingerprint of the request payload, independent of key order."""
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class IdempotentWriter:
    """Turns a create call into one durable, replay-safe logical operation."""

    store: IdempotencyStore
    #: How long a claim may stay `pending` before it is treated as an interrupted attempt.
    claim_ttl: timedelta = timedelta(minutes=15)
    clock: Callable[[], datetime] = utcnow

    def write(
        self,
        *,
        key: str,
        operation: str,
        payload: Mapping[str, Any],
        create: Callable[[], str],
        fingerprint_payload: Mapping[str, Any] | None = None,
        find_existing: Callable[[], str | None] | None = None,
        reconcile: Callable[[], str | None] | None = None,
    ) -> WriteResult:
        """Perform one logical write, or explain why it must not be performed again.

        `create` returns the remote document name. `find_existing` is the local pre-read, used only
        to adopt a document that already exists. `reconcile` looks the operation up on the remote
        side by its key; it is the only way out of an `uncertain` record.

        `fingerprint_payload` is what the conflict check compares, and it defaults to the payload
        itself. An identity-keyed "ensure" passes its identity instead, because there the key *is*
        the logical operation: a Deal whose stage moved on is the same opportunity, not a different
        write under a reused key.
        """
        if not key or not key.strip():
            raise IdempotencyError("an external write requires a stable idempotency key")
        fingerprint = fingerprint_of(
            payload if fingerprint_payload is None else fingerprint_payload
        )
        record, created_now = self.store.claim(
            key=key, operation=operation, fingerprint=fingerprint
        )

        if record.state is OperationState.SUCCEEDED:
            return WriteResult(
                remote_ref=record.remote_ref,
                created=False,
                reused=True,
                detail="already recorded for this key",
            )
        if record.state is OperationState.FAILED:
            raise UncertainOperation(
                f"{key} was recorded as failed ({record.detail}); a new attempt needs a new key"
            )

        if record.state is OperationState.PENDING and not created_now and not self._expired(record):
            raise OperationInProgress(
                f"{key} is held by another attempt; creating again could duplicate the document"
            )

        if record.state is OperationState.UNCERTAIN or (
            record.state is OperationState.PENDING and not created_now
        ):
            # An expired claim is not permission to create again: the earlier attempt may have
            # created the document and died before recording it. Reconciliation is the only way
            # forward, and a reconciliation that does not find the document is not proof that it was
            # never created, so the operation stays blocked instead of being retried.
            found = self._reconcile(key, reconcile)
            if found is not None:
                self._transition(
                    key,
                    expected=(OperationState.PENDING, OperationState.UNCERTAIN),
                    state=OperationState.SUCCEEDED,
                    remote_ref=found,
                    detail="reconciled against the remote side",
                )
                return WriteResult(
                    remote_ref=found,
                    created=False,
                    reused=True,
                    detail="reconciled against the remote side",
                )
            if record.state is OperationState.PENDING:
                self._transition(
                    key,
                    expected=(OperationState.PENDING,),
                    state=OperationState.UNCERTAIN,
                    detail=(
                        "an earlier attempt claimed this key and did not record an outcome; "
                        "reconciliation found nothing, which does not prove the write did not happen"
                    ),
                )
                raise UncertainOperation(
                    f"{key} was claimed by an earlier attempt that did not finish, and reconciliation "
                    "could not establish its outcome; creating again could duplicate the document"
                )
            raise UncertainOperation(
                f"{key} has an unknown remote outcome and could not be reconciled "
                f"({record.detail}); creating again could duplicate the document"
            )

        if find_existing is not None:
            existing = find_existing()
            if existing:
                self._settle(
                    key,
                    expected=(OperationState.PENDING,),
                    state=OperationState.SUCCEEDED,
                    remote_ref=existing,
                    detail="adopted the document the remote side already holds",
                )
                return WriteResult(
                    remote_ref=existing,
                    created=False,
                    reused=True,
                    detail="adopted the document the remote side already holds",
                )

        try:
            remote_ref = create()
        except ExternalServiceError as exc:
            # A retryable failure may still have created the document: that is the ambiguous case,
            # and it is recorded as uncertain so nothing retries it blindly. A permanent failure is
            # recorded as failed. Both are conditional: a record another worker has already settled
            # is never overwritten, and the failure is still raised.
            if getattr(exc, "retryable", False):
                self._settle(
                    key,
                    expected=(OperationState.PENDING,),
                    state=OperationState.UNCERTAIN,
                    detail=str(exc),
                    allow_lost_race=True,
                )
            else:
                self._settle(
                    key,
                    expected=(OperationState.PENDING,),
                    state=OperationState.FAILED,
                    detail=str(exc),
                    allow_lost_race=True,
                )
            raise
        except Exception as exc:  # noqa: BLE001 - any other failure leaves the outcome unknown
            self._settle(
                key,
                expected=(OperationState.PENDING,),
                state=OperationState.UNCERTAIN,
                detail=str(exc),
                allow_lost_race=True,
            )
            raise
        settled = self._settle(
            key,
            expected=(OperationState.PENDING,),
            state=OperationState.SUCCEEDED,
            remote_ref=remote_ref,
        )
        return WriteResult(remote_ref=settled.remote_ref, created=True)

    def _settle(
        self,
        key: str,
        *,
        expected: tuple[OperationState, ...],
        state: OperationState,
        detail: str = "",
        remote_ref: str | None = None,
        allow_lost_race: bool = False,
    ) -> IdempotencyRecord:
        """A conditional transition, with the lost-race rules in one place.

        Losing the race is never a silent overwrite. If the record already reached the same
        successful outcome, that recorded reference is the answer; anything else is a refusal, and a
        reference this attempt produced is never returned unless it is the one that was recorded.
        """
        updated = self.store.transition(
            key, expected=expected, state=state, detail=detail, remote_ref=remote_ref
        )
        if updated is not None:
            return updated
        current = self.store.get(key)
        if current is None:
            raise IdempotencyStoreUnavailable(f"no idempotency record for {key}")
        if (
            state is OperationState.SUCCEEDED
            and current.state is OperationState.SUCCEEDED
            and remote_ref is not None
            and current.remote_ref == remote_ref
        ):
            return current
        if allow_lost_race:
            # The caller is already raising the failure it saw; the record belongs to whoever
            # settled it first, and this attempt does not touch it.
            return current
        raise OperationInProgress(
            f"{key} changed state while this attempt was running "
            f"(now {current.state.value}); refusing to overwrite it"
        )

    def _transition(
        self,
        key: str,
        *,
        expected: tuple[OperationState, ...],
        state: OperationState,
        detail: str = "",
        remote_ref: str | None = None,
    ) -> None:
        self._settle(
            key,
            expected=expected,
            state=state,
            detail=detail,
            remote_ref=remote_ref,
        )

    def _reconcile(
        self, key: str, reconcile: Callable[[], str | None] | None
    ) -> str | None:
        if reconcile is None:
            return None
        try:
            return reconcile()
        except Exception:  # noqa: BLE001 - a failed reconciliation is not a success
            return None

    def _expired(self, record: IdempotencyRecord) -> bool:
        if record.updated_at is None:
            return True
        return self.clock() - record.updated_at > self.claim_ttl


__all__ = [
    "IdempotencyConflict",
    "IdempotencyError",
    "IdempotencyRecord",
    "IdempotencyStore",
    "IdempotencyStoreUnavailable",
    "IdempotentWriter",
    "InMemoryIdempotencyStore",
    "OperationInProgress",
    "OperationState",
    "UncertainOperation",
    "WriteResult",
    "fingerprint_of",
]
