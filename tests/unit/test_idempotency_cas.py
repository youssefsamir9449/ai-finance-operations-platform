"""Every idempotency state transition is compare-and-set, and losing the race is never silent.

The record is the only thing that stands between a retry and a duplicate document, so a state change
that does not name the state it is moving *from* is a hole: a stale worker that comes back after a
timeout can overwrite a success with a failure, or mark a finished operation uncertain and send the
next attempt looking for a document that already exists.

These tests pin the transitions themselves (`complete`, `fail`, `mark_uncertain`, `transition`) and
the writer's behaviour when it loses the race, for the in-memory store and the durable one. The
interleavings are constructed, never timed, so nothing here depends on a sleep.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any

import pytest

from finance_platform.domain.idempotency import (
    ConflictingOutcome,
    IdempotencyRecord,
    IdempotencyStoreUnavailable,
    IdempotentWriter,
    InMemoryIdempotencyStore,
    OperationInProgress,
    OperationState,
    WriteResult,
    fingerprint_of,
)
from finance_platform.integrations.base import PermanentError, TransientError
from finance_platform.storage.sql_idempotency import SqlIdempotencyStore

PAYLOAD = {"customer_name": "Acme Trading LLC", "customer_type": "Company"}
KEY = "agency:customer:acme"
OPERATION = "ensure_customer"


# -- stores under test ---------------------------------------------------
@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):  # type: ignore[no-untyped-def]
    if request.param == "memory":
        return InMemoryIdempotencyStore()
    return SqlIdempotencyStore(tmp_path / "idempotency.sqlite3")


def claim(store, key: str = KEY) -> IdempotencyRecord:  # type: ignore[no-untyped-def]
    record, created = store.claim(
        key=key, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    assert created
    return record


def state_of(store, key: str = KEY) -> OperationState:  # type: ignore[no-untyped-def]
    record = store.get(key)
    assert record is not None
    return record.state


# -- the conditional transitions ----------------------------------------
def test_a_completion_moves_a_pending_record_and_records_the_reference(store):  # type: ignore[no-untyped-def]
    claim(store)
    updated = store.complete(KEY, remote_ref="CUST-0001")
    assert updated is not None
    assert updated.state is OperationState.SUCCEEDED
    assert updated.remote_ref == "CUST-0001"


def test_a_second_completion_does_not_replace_the_recorded_reference(store):  # type: ignore[no-untyped-def]
    claim(store)
    assert store.complete(KEY, remote_ref="CUST-0001") is not None
    assert store.complete(KEY, remote_ref="CUST-9999") is None
    record = store.get(KEY)
    assert record is not None
    assert record.remote_ref == "CUST-0001"


def test_a_stale_failure_cannot_overwrite_a_success(store):  # type: ignore[no-untyped-def]
    claim(store)
    store.complete(KEY, remote_ref="CUST-0001")
    assert store.fail(KEY, detail="the request timed out") is None
    record = store.get(KEY)
    assert record is not None
    assert record.state is OperationState.SUCCEEDED
    assert record.remote_ref == "CUST-0001"
    assert record.detail == ""


def test_a_stale_uncertainty_cannot_overwrite_a_success(store):  # type: ignore[no-untyped-def]
    claim(store)
    store.complete(KEY, remote_ref="CUST-0001")
    assert store.mark_uncertain(KEY, detail="the response was lost") is None
    assert state_of(store) is OperationState.SUCCEEDED


def test_a_failed_record_is_not_resurrected_by_a_completion(store):  # type: ignore[no-untyped-def]
    claim(store)
    assert store.fail(KEY, detail="the Site rejected the document") is not None
    assert store.complete(KEY, remote_ref="CUST-0001") is None
    assert state_of(store) is OperationState.FAILED


def test_a_failure_is_not_recorded_twice(store):  # type: ignore[no-untyped-def]
    claim(store)
    assert store.fail(KEY, detail="first") is not None
    assert store.fail(KEY, detail="second") is None
    record = store.get(KEY)
    assert record is not None
    assert record.detail == "first"


def test_an_uncertain_record_can_still_be_settled_by_a_reconciliation(store):  # type: ignore[no-untyped-def]
    claim(store)
    assert store.mark_uncertain(KEY, detail="the create timed out") is not None
    settled = store.complete(KEY, remote_ref="CUST-0001")
    assert settled is not None
    assert settled.state is OperationState.SUCCEEDED


def test_an_uncertainty_is_not_recorded_over_an_uncertainty(store):  # type: ignore[no-untyped-def]
    claim(store)
    assert store.mark_uncertain(KEY, detail="first") is not None
    assert store.mark_uncertain(KEY, detail="second") is None


def test_a_transition_from_an_unexpected_state_changes_nothing(store):  # type: ignore[no-untyped-def]
    claim(store)
    assert (
        store.transition(
            KEY, expected=(OperationState.FAILED,), state=OperationState.SUCCEEDED, remote_ref="X"
        )
        is None
    )
    record = store.get(KEY)
    assert record is not None
    assert record.state is OperationState.PENDING
    assert record.remote_ref == ""


def test_a_transition_must_name_the_states_it_may_move_from(store):  # type: ignore[no-untyped-def]
    claim(store)
    with pytest.raises(IdempotencyStoreUnavailable):
        store.transition(KEY, expected=(), state=OperationState.SUCCEEDED)
    assert state_of(store) is OperationState.PENDING


def test_a_transition_of_a_missing_record_is_a_refusal_not_a_creation(store):  # type: ignore[no-untyped-def]
    assert (
        store.transition(
            "never-claimed",
            expected=(OperationState.PENDING,),
            state=OperationState.SUCCEEDED,
            remote_ref="X",
        )
        is None
    )
    assert store.get("never-claimed") is None


def test_the_durable_store_has_no_unconditional_update_path():
    """The unconditional write is what the compare-and-set replaces, so it must not come back."""
    assert not hasattr(SqlIdempotencyStore, "_update")


# -- the writer's own transitions ---------------------------------------
class SpyStore:
    """A store that records how the writer moves a record, and refuses a blind write."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.transitions: list[tuple[OperationState, ...]] = []

    def claim(self, **kw: Any):  # type: ignore[no-untyped-def]
        return self.inner.claim(**kw)

    def get(self, key: str):  # type: ignore[no-untyped-def]
        return self.inner.get(key)

    def transition(self, key: str, **kw: Any):  # type: ignore[no-untyped-def]
        self.transitions.append(tuple(kw["expected"]))
        return self.inner.transition(key, **kw)

    def complete(self, *_a: Any, **_kw: Any):  # pragma: no cover - the writer must not use it
        raise AssertionError("the writer must name the state it is moving from")

    def fail(self, *_a: Any, **_kw: Any):  # pragma: no cover
        raise AssertionError("the writer must name the state it is moving from")

    def mark_uncertain(self, *_a: Any, **_kw: Any):  # pragma: no cover
        raise AssertionError("the writer must name the state it is moving from")


class RacingStore:
    """A store where another worker settles the record just before this attempt does.

    `claim` hands the caller the pending record it would have seen, which is exactly the state a
    worker holds when its create call is slow and another worker finishes first.
    """

    def __init__(
        self,
        inner: Any,
        *,
        rival_state: OperationState = OperationState.SUCCEEDED,
        rival_ref: str = "CUST-RIVAL",
    ) -> None:
        self.inner = inner
        self.rival_state = rival_state
        self.rival_ref = rival_ref
        self.settled = False

    def claim(self, *, key: str, operation: str, fingerprint: str):  # type: ignore[no-untyped-def]
        record, created = self.inner.claim(key=key, operation=operation, fingerprint=fingerprint)
        return record, created

    def get(self, key: str):  # type: ignore[no-untyped-def]
        return self.inner.get(key)

    def transition(self, key: str, **kw: Any):  # type: ignore[no-untyped-def]
        if not self.settled:
            self.settled = True
            # The rival worker finishes first, from the same pending state this attempt holds.
            self.inner.transition(
                key,
                expected=(OperationState.PENDING,),
                state=self.rival_state,
                detail="the rival attempt settled it",
                remote_ref=self.rival_ref if self.rival_state is OperationState.SUCCEEDED else None,
            )
        return self.inner.transition(key, **kw)

    def complete(self, *_a: Any, **_kw: Any):  # pragma: no cover
        raise AssertionError("the writer must name the state it is moving from")

    fail = complete
    mark_uncertain = complete


def writer(store: Any, **kw: Any) -> IdempotentWriter:
    return IdempotentWriter(store=store, **kw)


def write(store: Any, *, create, **kw: Any) -> WriteResult:  # type: ignore[no-untyped-def]
    return writer(store).write(
        key=KEY, operation=OPERATION, payload=PAYLOAD, create=create, **kw
    )


def test_every_writer_transition_names_the_states_it_moves_from():
    spy = SpyStore(InMemoryIdempotencyStore())
    result = write(spy, create=lambda: "CUST-0001")
    assert result.remote_ref == "CUST-0001"
    assert spy.transitions == [(OperationState.PENDING,)]
    assert all(OperationState.PENDING in expected for expected in spy.transitions)


def test_a_lost_race_on_a_success_never_returns_the_reference_this_attempt_created():
    """This attempt's create call succeeded, but the record belongs to the worker that won.

    Returning the reference this attempt made would report a document the record does not own, and
    the next replay would act on the rival's reference while a second document sat on the Site. The
    refusal is the only answer that keeps the record authoritative.
    """
    inner = InMemoryIdempotencyStore()
    store = RacingStore(inner, rival_ref="CUST-RIVAL")
    created: list[str] = []

    def create() -> str:
        created.append("CUST-0001")
        return "CUST-0001"

    with pytest.raises(ConflictingOutcome):
        write(store, create=create)
    assert created == ["CUST-0001"]
    record = inner.get(KEY)
    assert record is not None
    assert record.state is OperationState.SUCCEEDED
    assert record.remote_ref == "CUST-RIVAL"


def test_a_lost_race_on_the_same_reference_is_not_a_conflict():
    inner = InMemoryIdempotencyStore()
    store = RacingStore(inner, rival_ref="CUST-0001")
    result = write(store, create=lambda: "CUST-0001")
    assert result.remote_ref == "CUST-0001"
    record = inner.get(KEY)
    assert record is not None
    assert record.remote_ref == "CUST-0001"


def test_a_stale_retryable_failure_reports_the_outcome_the_record_holds():
    """The attempt failed; the operation did not. Reporting the failure hid a successful write."""
    inner = InMemoryIdempotencyStore()
    store = RacingStore(inner)

    def create() -> str:
        raise TransientError("erpnext", "create", "the connection was reset")

    result = write(store, create=create)
    assert result.remote_ref == "CUST-RIVAL"
    assert result.created is False
    assert result.reused is True
    record = inner.get(KEY)
    assert record is not None
    assert record.state is OperationState.SUCCEEDED
    assert record.remote_ref == "CUST-RIVAL"


def test_a_stale_permanent_failure_reports_the_outcome_the_record_holds():
    inner = InMemoryIdempotencyStore()
    store = RacingStore(inner)

    def create() -> str:
        raise PermanentError("erpnext", "create", "the Site rejected the document")

    result = write(store, create=create)
    assert result.remote_ref == "CUST-RIVAL"
    record = inner.get(KEY)
    assert record is not None
    assert record.state is OperationState.SUCCEEDED


def test_a_stale_adoption_cannot_replace_the_reference_already_recorded():
    inner = InMemoryIdempotencyStore()
    store = RacingStore(inner, rival_ref="CUST-RIVAL")
    with pytest.raises(ConflictingOutcome):
        write(store, create=lambda: "CUST-0001", find_existing=lambda: "CUST-OTHER")
    record = inner.get(KEY)
    assert record is not None
    assert record.remote_ref == "CUST-RIVAL"


def test_a_reconciliation_that_loses_the_race_keeps_the_recorded_outcome():
    inner = InMemoryIdempotencyStore()
    claim(inner)
    inner.mark_uncertain(KEY, detail="the create timed out")
    store = _UncertainRaceStore(inner, rival_ref="CUST-RIVAL")
    with pytest.raises(ConflictingOutcome):
        writer(store).write(
            key=KEY,
            operation=OPERATION,
            payload=PAYLOAD,
            create=lambda: "CUST-0001",
            reconcile=lambda: "CUST-FOUND",
        )
    record = inner.get(KEY)
    assert record is not None
    assert record.state is OperationState.SUCCEEDED
    assert record.remote_ref == "CUST-RIVAL"


def test_a_reconciliation_that_agrees_with_the_rival_is_reused():
    inner = InMemoryIdempotencyStore()
    claim(inner)
    inner.mark_uncertain(KEY, detail="the create timed out")
    store = _UncertainRaceStore(inner, rival_ref="CUST-FOUND")
    result = writer(store).write(
        key=KEY,
        operation=OPERATION,
        payload=PAYLOAD,
        create=lambda: "CUST-0001",
        reconcile=lambda: "CUST-FOUND",
    )
    assert result.remote_ref == "CUST-FOUND"
    assert result.reused is True


class _UncertainRaceStore(RacingStore):
    """An uncertain record that another worker reconciles while this attempt is reconciling."""

    def transition(self, key: str, **kw: Any):  # type: ignore[no-untyped-def]
        if not self.settled and OperationState.UNCERTAIN in kw["expected"]:
            self.settled = True
            self.inner.transition(
                key,
                expected=(OperationState.UNCERTAIN,),
                state=OperationState.SUCCEEDED,
                remote_ref=self.rival_ref,
            )
        return self.inner.transition(key, **kw)


# -- the normal paths still work ----------------------------------------
def test_a_create_is_recorded_and_a_replay_reuses_it(store):  # type: ignore[no-untyped-def]
    calls: list[str] = []

    def create() -> str:
        calls.append("created")
        return "CUST-0001"

    first = write(store, create=create)
    assert (first.remote_ref, first.created) == ("CUST-0001", True)
    second = write(store, create=create)
    assert (second.remote_ref, second.created, second.reused) == ("CUST-0001", False, True)
    assert calls == ["created"]


def test_a_permanent_failure_is_recorded_and_the_next_attempt_is_refused(store):  # type: ignore[no-untyped-def]
    from finance_platform.domain.idempotency import UncertainOperation

    def create() -> str:
        raise PermanentError("erpnext", "create", "the Site rejected the document")

    with pytest.raises(PermanentError):
        write(store, create=create)
    assert state_of(store) is OperationState.FAILED
    with pytest.raises(UncertainOperation):
        write(store, create=lambda: "CUST-0002")


def test_a_retryable_failure_is_recorded_as_uncertain_and_never_retried_blindly(store):  # type: ignore[no-untyped-def]
    from finance_platform.domain.idempotency import UncertainOperation

    def create() -> str:
        raise TransientError("erpnext", "create", "the connection was reset")

    with pytest.raises(TransientError):
        write(store, create=create)
    assert state_of(store) is OperationState.UNCERTAIN
    with pytest.raises(UncertainOperation):
        write(store, create=lambda: "CUST-0002")


def test_an_expired_claim_is_reconciled_and_never_re_created(store):  # type: ignore[no-untyped-def]
    from finance_platform.domain.idempotency import UncertainOperation

    claim(store)
    if isinstance(store, InMemoryIdempotencyStore):
        record = store.records[KEY]
        store.records[KEY] = IdempotencyRecord(
            key=record.key,
            operation=record.operation,
            fingerprint=record.fingerprint,
            state=record.state,
            attempts=record.attempts,
            created_at=record.created_at,
            updated_at=record.updated_at - timedelta(days=1),
        )
    else:  # pragma: no cover - the durable store is aged through its own SQL
        import sqlite3

        with sqlite3.connect(store.path) as connection:
            connection.execute(
                "UPDATE external_operations SET updated_at = ? WHERE idempotency_key = ?",
                ("2020-01-01T00:00:00+00:00", KEY),
            )
    created: list[str] = []
    with pytest.raises(UncertainOperation):
        write(store, create=lambda: created.append("x") or "CUST-0001", reconcile=lambda: None)
    assert created == []
    assert state_of(store) is OperationState.UNCERTAIN


# -- durability across connections --------------------------------------
def test_a_durable_compare_and_set_is_atomic_across_two_connections(tmp_path):
    path = tmp_path / "idempotency.sqlite3"
    one = SqlIdempotencyStore(path)
    two = SqlIdempotencyStore(path)
    one.claim(key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD))

    winner = one.complete(KEY, remote_ref="CUST-0001")
    loser = two.complete(KEY, remote_ref="CUST-0002")
    assert winner is not None
    assert loser is None
    record = SqlIdempotencyStore(path).get(KEY)
    assert record is not None
    assert record.remote_ref == "CUST-0001"


def test_two_connections_racing_a_completion_produce_exactly_one_winner(tmp_path):
    path = tmp_path / "idempotency.sqlite3"
    SqlIdempotencyStore(path).claim(
        key=KEY, operation=OPERATION, fingerprint=fingerprint_of(PAYLOAD)
    )
    barrier = threading.Barrier(2)
    results: list[str | None] = [None, None]

    def settle(index: int) -> None:
        store = SqlIdempotencyStore(path)
        barrier.wait()
        updated = store.complete(KEY, remote_ref=f"CUST-{index}")
        results[index] = None if updated is None else updated.remote_ref

    threads = [threading.Thread(target=settle, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    winners = [ref for ref in results if ref is not None]
    assert len(winners) == 1, results
    record = SqlIdempotencyStore(path).get(KEY)
    assert record is not None
    assert record.state is OperationState.SUCCEEDED
    assert record.remote_ref == winners[0]
