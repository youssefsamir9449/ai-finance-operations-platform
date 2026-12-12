"""When an attempt loses the race, the durable record decides the outcome.

The review found the failure path suppressing the loss: a worker whose conditional transition lost
returned nothing and raised its own failure, while the record held a winning reference. The operation
had succeeded and the caller was told it had not. These tests pin the resolution that replaced it, and
the attempt accounting that tells an operator how many attempts one key has seen.

Every interleaving is constructed, never timed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from finance_platform.domain.idempotency import (
    ConflictingOutcome,
    IdempotencyConflict,
    IdempotencyStoreUnavailable,
    IdempotentWriter,
    InMemoryIdempotencyStore,
    OperationInProgress,
    OperationState,
    UncertainOperation,
    WriteResult,
    fingerprint_of,
)
from finance_platform.integrations.base import PermanentError, TransientError
from finance_platform.storage.sql_idempotency import (
    SqlIdempotencyStore,
    concurrent_claim_error,
)

PAYLOAD = {"customer_name": "Acme Trading LLC"}
KEY = "agency:customer:acme"
OPERATION = "ensure_customer"


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):  # type: ignore[no-untyped-def]
    if request.param == "memory":
        return InMemoryIdempotencyStore()
    return SqlIdempotencyStore(tmp_path / "idempotency.sqlite3")


class LosingStore:
    """A store whose first transition loses, because another worker settled the record first.

    Everything else is delegated, so the writer sees a real store with one constructed interleaving:
    the rival's outcome is already recorded when this attempt tries to record its own.
    """

    def __init__(self, inner: Any, *, rival_state: OperationState, rival_ref: str = "") -> None:
        self._inner = inner
        self._rival_state = rival_state
        self._rival_ref = rival_ref
        self._raced = False

    def _interleave(self) -> None:
        if self._raced:
            return
        self._raced = True
        if self._rival_state is OperationState.PENDING:
            # A rival still holds the claim: it settled nothing, so this attempt's transition simply
            # does not apply and the record stays pending.
            return
        self._inner.transition(
            KEY,
            expected=(OperationState.PENDING,),
            state=self._rival_state,
            detail="the winning attempt recorded this",
            remote_ref=self._rival_ref or None,
        )

    def claim(self, **kw: Any):  # type: ignore[no-untyped-def]
        return self._inner.claim(**kw)

    def transition(self, key: str, **kw: Any):  # type: ignore[no-untyped-def]
        self._interleave()
        if self._rival_state is OperationState.PENDING:
            # The rival holds the claim for as long as this attempt is running, so every transition
            # this attempt tries loses and the record stays where the rival left it.
            return None
        return self._inner.transition(key, **kw)

    def attempt(self, key: str):  # type: ignore[no-untyped-def]
        return self._inner.attempt(key)

    def get(self, key: str):  # type: ignore[no-untyped-def]
        return self._inner.get(key)

    def complete(self, key: str, *, remote_ref: str):  # type: ignore[no-untyped-def]
        return self._inner.complete(key, remote_ref=remote_ref)

    def fail(self, key: str, *, detail: str):  # type: ignore[no-untyped-def]
        return self._inner.fail(key, detail=detail)

    def mark_uncertain(self, key: str, *, detail: str):  # type: ignore[no-untyped-def]
        return self._inner.mark_uncertain(key, detail=detail)


def writer(store: Any) -> IdempotentWriter:
    return IdempotentWriter(store=store)


def write(store: Any, *, create, **kw: Any) -> WriteResult:  # type: ignore[no-untyped-def]
    return writer(store).write(
        key=KEY, operation=OPERATION, payload=PAYLOAD, create=create, **kw
    )


# -- failure racing a successful winner ---------------------------------
def test_a_retryable_failure_that_loses_the_race_reports_the_recorded_success(store):
    racing = LosingStore(store, rival_state=OperationState.SUCCEEDED, rival_ref="CUST-RIVAL")

    def create() -> str:
        raise TransientError("erpnext", "create", "the connection was reset")

    result = write(racing, create=create)
    assert result.remote_ref == "CUST-RIVAL"
    assert result.created is False
    assert result.reused is True
    assert "competing attempt" in result.detail
    assert store.get(KEY).state is OperationState.SUCCEEDED


def test_a_permanent_failure_that_loses_the_race_reports_the_recorded_success(store):
    racing = LosingStore(store, rival_state=OperationState.SUCCEEDED, rival_ref="CUST-RIVAL")

    def create() -> str:
        raise PermanentError("erpnext", "create", "the Site rejected the document")

    assert write(racing, create=create).remote_ref == "CUST-RIVAL"
    assert store.get(KEY).state is OperationState.SUCCEEDED


def test_a_timeout_that_loses_the_race_reports_the_recorded_success(store):
    racing = LosingStore(store, rival_state=OperationState.SUCCEEDED, rival_ref="CUST-RIVAL")

    def create() -> str:
        raise TimeoutError("no answer")

    assert write(racing, create=create).remote_ref == "CUST-RIVAL"


# -- two successes, matching and conflicting ----------------------------
def test_two_successful_attempts_with_the_same_reference_are_one_operation(store):
    racing = LosingStore(store, rival_state=OperationState.SUCCEEDED, rival_ref="CUST-0001")
    result = write(racing, create=lambda: "CUST-0001")
    assert result.remote_ref == "CUST-0001"
    assert result.created is False
    assert result.reused is True


def test_two_successful_attempts_with_different_references_are_a_conflict(store):
    racing = LosingStore(store, rival_state=OperationState.SUCCEEDED, rival_ref="CUST-RIVAL")
    with pytest.raises(ConflictingOutcome):
        write(racing, create=lambda: "CUST-0001")
    record = store.get(KEY)
    assert record.remote_ref == "CUST-RIVAL"


# -- a winner still in progress ----------------------------------------
def test_a_failure_that_loses_to_a_pending_winner_is_in_progress(store):
    racing = LosingStore(store, rival_state=OperationState.PENDING)

    def create() -> str:
        raise TransientError("erpnext", "create", "the connection was reset")

    with pytest.raises(OperationInProgress):
        write(racing, create=create)
    assert store.get(KEY).state is OperationState.PENDING


def test_a_success_that_loses_to_a_pending_winner_is_in_progress(store):
    racing = LosingStore(store, rival_state=OperationState.PENDING)
    with pytest.raises(OperationInProgress):
        write(racing, create=lambda: "CUST-0001")


# -- a stale worker observing a terminal state -------------------------
def test_a_stale_worker_observing_a_terminal_failure_raises_its_own_failure(store):
    racing = LosingStore(store, rival_state=OperationState.FAILED)

    def create() -> str:
        raise PermanentError("erpnext", "create", "the Site rejected the document")

    with pytest.raises(PermanentError):
        write(racing, create=create)
    assert store.get(KEY).state is OperationState.FAILED


def test_a_stale_worker_observing_an_uncertain_outcome_raises_its_own_failure(store):
    racing = LosingStore(store, rival_state=OperationState.UNCERTAIN)

    def create() -> str:
        raise TimeoutError("no answer")

    with pytest.raises(TimeoutError):
        write(racing, create=create)
    assert store.get(KEY).state is OperationState.UNCERTAIN


# -- the record itself is not trustworthy ------------------------------
def test_a_success_recorded_without_a_reference_is_not_reported_as_one(store):
    class ReferenceLess(LosingStore):
        def _interleave(self) -> None:
            if self._raced:
                return
            self._raced = True
            self._inner.transition(
                KEY,
                expected=(OperationState.PENDING,),
                state=OperationState.SUCCEEDED,
                remote_ref="",
            )

    racing = ReferenceLess(store, rival_state=OperationState.SUCCEEDED)

    def create() -> str:
        raise TimeoutError("no answer")

    with pytest.raises(IdempotencyStoreUnavailable):
        write(racing, create=create)


def test_a_different_operation_under_the_same_key_is_a_conflict(store):
    """A record that no longer describes this operation is not an outcome this attempt can report."""

    class Hijacked(LosingStore):
        def get(self, key: str):  # type: ignore[no-untyped-def]
            record = self._inner.get(key)
            if record is None:
                return None
            return replace(
                record,
                operation="create_invoice",
                fingerprint=fingerprint_of({"other": 1}),
            )

    racing = Hijacked(store, rival_state=OperationState.SUCCEEDED, rival_ref="OTHER-1")

    def create() -> str:
        raise TimeoutError("no answer")

    with pytest.raises(IdempotencyConflict):
        write(racing, create=create)


def test_the_durable_record_being_unavailable_during_resolution_is_a_refusal(store):
    class Vanishing(LosingStore):
        def get(self, key: str):  # type: ignore[no-untyped-def]
            if self._raced:
                return None
            return self._inner.get(key)

    racing = Vanishing(store, rival_state=OperationState.SUCCEEDED, rival_ref="CUST-RIVAL")

    def create() -> str:
        raise TimeoutError("no answer")

    with pytest.raises(IdempotencyStoreUnavailable):
        write(racing, create=create)


# -- attempt accounting (F-05) -----------------------------------------
def test_a_claim_is_the_first_attempt(store):
    record, created = store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    assert created is True
    assert record.attempts == 1


def test_taking_over_an_expired_claim_counts_another_attempt(store):
    claim, _ = store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    taken = store.attempt(KEY)
    assert taken is not None
    assert taken.attempts == claim.attempts + 1
    assert taken.state is OperationState.PENDING


def test_an_attempt_on_a_settled_record_is_refused(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    store.complete(KEY, remote_ref="CUST-0001")
    assert store.attempt(KEY) is None


def test_a_competing_claim_does_not_count_an_attempt(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    record, created = store.claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    assert created is False
    assert record.attempts == 1


def test_an_expired_claim_is_counted_then_reconciled_without_creating_again(store):
    """The second attempt is an attempt, and it still does not create a second document."""
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    stale = IdempotentWriter(store=store, claim_ttl=timedelta(seconds=0))
    result = stale.write(
        key=KEY,
        operation=OPERATION,
        payload=PAYLOAD,
        create=lambda: pytest.fail("an expired claim is not permission to create again"),
        reconcile=lambda: "CUST-FOUND",
    )
    assert result.remote_ref == "CUST-FOUND"
    assert result.reused is True
    record = store.get(KEY)
    assert record.attempts == 2
    assert record.state is OperationState.SUCCEEDED


def test_an_expired_claim_that_cannot_be_reconciled_stays_uncertain(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    stale = IdempotentWriter(store=store, claim_ttl=timedelta(seconds=0))
    with pytest.raises(UncertainOperation):
        stale.write(
            key=KEY,
            operation=OPERATION,
            payload=PAYLOAD,
            create=lambda: pytest.fail("an expired claim is not permission to create again"),
            reconcile=lambda: None,
        )
    record = store.get(KEY)
    assert record.state is OperationState.UNCERTAIN
    assert record.attempts == 2


def test_an_idempotent_replay_does_not_count_an_attempt(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    store.complete(KEY, remote_ref="CUST-0001")
    result = write(store, create=lambda: pytest.fail("a replay must not create"))
    assert result.reused is True
    assert store.get(KEY).attempts == 1



# -- operation identity --------------------------------------------------
@pytest.mark.parametrize("existing_state", list(OperationState))
def test_a_claim_rejects_a_different_operation_even_with_the_same_fingerprint(
    store, existing_state
):
    record, created = store.claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    assert created
    if existing_state is OperationState.SUCCEEDED:
        store.complete(KEY, remote_ref="CUST-0001")
    elif existing_state is OperationState.FAILED:
        store.fail(KEY, detail="the Site rejected the write")
    elif existing_state is OperationState.UNCERTAIN:
        store.mark_uncertain(KEY, detail="the remote outcome is unknown")
    before = store.get(KEY)

    with pytest.raises(IdempotencyConflict):
        store.claim(
            key=KEY, operation="create_invoice", fingerprint=fingerprint_of(PAYLOAD)
        )

    assert store.get(KEY) == before


def test_a_claim_with_the_same_operation_and_fingerprint_is_the_existing_claim(store):
    first, created = store.claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    replay, replay_created = store.claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )

    assert created is True
    assert replay_created is False
    assert replay == first


def test_a_matching_operation_with_a_different_fingerprint_is_still_a_conflict(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))

    with pytest.raises(IdempotencyConflict):
        store.claim(
            key=KEY,
            operation=OPERATION,
            fingerprint=fingerprint_of({"customer_name": "Someone Else"}),
        )


def test_a_successful_record_cannot_be_replayed_through_a_different_operation(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    store.complete(KEY, remote_ref="CUST-0001")
    before = store.get(KEY)
    calls: list[str] = []

    with pytest.raises(IdempotencyConflict):
        IdempotentWriter(store=store).write(
            key=KEY,
            operation="create_invoice",
            payload=PAYLOAD,
            create=lambda: calls.append("create") or "INV-0001",
            reconcile=lambda: calls.append("reconcile") or "INV-0001",
        )

    assert calls == []
    assert store.get(KEY) == before


def test_an_uncertain_record_cannot_be_taken_over_by_a_different_operation(store):
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    store.mark_uncertain(KEY, detail="the remote outcome is unknown")
    before = store.get(KEY)
    calls: list[str] = []

    with pytest.raises(IdempotencyConflict):
        IdempotentWriter(store=store).write(
            key=KEY,
            operation="create_invoice",
            payload=PAYLOAD,
            create=lambda: calls.append("create") or "INV-0001",
            reconcile=lambda: calls.append("reconcile") or None,
        )

    assert calls == []
    assert store.get(KEY) == before


@pytest.mark.parametrize("returned_state", [OperationState.SUCCEEDED, OperationState.UNCERTAIN])
@pytest.mark.parametrize("mismatch_field", ["operation", "fingerprint"])
def test_writer_rejects_a_nonconforming_store_record_before_using_it(
    returned_state, mismatch_field
):
    inner = InMemoryIdempotencyStore()
    persisted, _ = inner.claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    before = inner.get(KEY)
    changes = (
        {"operation": "create_invoice"}
        if mismatch_field == "operation"
        else {"fingerprint": fingerprint_of({"customer_name": "Other"})}
    )
    returned = replace(
        persisted, **changes, state=returned_state, remote_ref="STALE-REFERENCE"
    )

    class NonconformingStore:
        def claim(self, **_kwargs):  # type: ignore[no-untyped-def]
            return returned, False

        def get(self, key: str):  # type: ignore[no-untyped-def]
            return inner.get(key)

        def attempt(self, key: str):  # type: ignore[no-untyped-def]
            return inner.attempt(key)

        def transition(self, key: str, **kwargs):  # type: ignore[no-untyped-def]
            return inner.transition(key, **kwargs)

    calls: list[str] = []
    with pytest.raises(IdempotencyConflict):
        IdempotentWriter(store=NonconformingStore()).write(
            key=KEY,
            operation=OPERATION,
            payload=PAYLOAD,
            create=lambda: calls.append("create") or "CUST-NEW",
            reconcile=lambda: calls.append("reconcile") or None,
        )

    assert calls == []
    assert inner.get(KEY) == before
    assert inner.get(KEY).attempts == before.attempts


def test_recovery_attempt_count_does_not_reserve_exclusive_ownership(store):
    first, _ = store.claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    second = store.attempt(KEY)
    third = store.attempt(KEY)

    assert second is not None and third is not None
    assert second.attempts == first.attempts + 1
    assert third.attempts == first.attempts + 2
    assert third.state is OperationState.PENDING


# -- a lost claim race says which race it was (F-08) --------------------
def test_a_concurrent_claim_with_the_same_payload_is_in_progress(tmp_path):
    store = SqlIdempotencyStore(tmp_path / "race.sqlite3")
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    error = concurrent_claim_error(
        store, KEY, OPERATION, fingerprint_of(PAYLOAD),
        sqlite3.IntegrityError("UNIQUE constraint failed")
    )
    assert isinstance(error, OperationInProgress)


def test_a_concurrent_claim_with_a_different_payload_is_a_conflict(tmp_path):
    store = SqlIdempotencyStore(tmp_path / "race.sqlite3")
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    error = concurrent_claim_error(
        store,
        KEY,
        OPERATION,
        fingerprint_of({"customer_name": "Someone Else"}),
        sqlite3.IntegrityError("UNIQUE constraint failed"),
    )
    assert isinstance(error, IdempotencyConflict)


def test_a_concurrent_claim_with_a_different_operation_but_same_fingerprint_is_a_conflict(
    tmp_path,
):
    store = SqlIdempotencyStore(tmp_path / "race.sqlite3")
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))

    error = concurrent_claim_error(
        store,
        KEY,
        "create_invoice",
        fingerprint_of(PAYLOAD),
        sqlite3.IntegrityError("UNIQUE constraint failed"),
    )

    assert isinstance(error, IdempotencyConflict)


def test_a_concurrent_claim_with_a_different_operation_and_fingerprint_is_a_conflict(
    tmp_path,
):
    store = SqlIdempotencyStore(tmp_path / "race.sqlite3")
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))

    error = concurrent_claim_error(
        store,
        KEY,
        "create_invoice",
        fingerprint_of({"customer_name": "Someone Else"}),
        sqlite3.IntegrityError("UNIQUE constraint failed"),
    )

    assert isinstance(error, IdempotencyConflict)


def test_a_concurrent_claim_that_cannot_read_the_winner_is_a_store_failure(tmp_path):
    store = SqlIdempotencyStore(tmp_path / "race.sqlite3")
    store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))

    class UnreadableWinner:
        def get(self, key: str):  # type: ignore[no-untyped-def]
            raise IdempotencyStoreUnavailable("the winner row could not be read")

    error = concurrent_claim_error(
        UnreadableWinner(),
        KEY,
        OPERATION,
        fingerprint_of(PAYLOAD),
        sqlite3.IntegrityError("UNIQUE constraint failed"),
    )

    assert isinstance(error, IdempotencyStoreUnavailable)


def test_a_concurrent_claim_with_no_winner_row_is_a_store_failure(tmp_path):
    store = SqlIdempotencyStore(tmp_path / "race.sqlite3")
    error = concurrent_claim_error(
        store,
        KEY,
        OPERATION,
        fingerprint_of(PAYLOAD),
        sqlite3.IntegrityError("UNIQUE constraint failed"),
    )
    assert isinstance(error, IdempotencyStoreUnavailable)

def test_the_writer_reports_a_concurrent_claim_as_in_progress_not_as_a_conflict(store):
    """The two outcomes are different answers to the caller, and the store tells them apart."""
    claim, _ = store.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))
    assert claim.state is OperationState.PENDING
    with pytest.raises(OperationInProgress):
        write(store, create=lambda: pytest.fail("a held claim is not permission to create"))
