"""Expired claims, crashes and concurrent workers: an external write is never repeated blindly.

The dangerous sequence is: a worker claims the key, the Site creates the document, the worker dies
before recording the outcome. The record stays `pending`, and a later attempt must not read that as
permission to create again. These tests pin that, for the in-memory store and for the durable one.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path

import pytest

from finance_platform.domain.idempotency import (
    IdempotencyConflict,
    IdempotentWriter,
    InMemoryIdempotencyStore,
    OperationInProgress,
    OperationState,
    UncertainOperation,
    fingerprint_of,
)
from finance_platform.storage.sql_idempotency import SqlIdempotencyStore

PAYLOAD = {"customer_name": "Acme Trading LLC", "customer_type": "Company"}
KEY = "agency:customer:acme"


def expired(store, key: str = KEY) -> None:  # type: ignore[no-untyped-def]
    """Claim the key, then age it past the writer's claim TTL."""
    store.claim(key=key, operation="ensure_customer", fingerprint=fingerprint_of(PAYLOAD))
    store.transition(
        key, expected=(OperationState.PENDING,), state=OperationState.PENDING, detail="crashed"
    )
    record = store.get(key)
    assert record is not None
    # The store keeps its own clock; age the record the way a long pause would.
    store.records[key] = type(record)(
        key=record.key,
        operation=record.operation,
        fingerprint=record.fingerprint,
        state=record.state,
        detail=record.detail,
        attempts=record.attempts,
        created_at=record.created_at,
        updated_at=record.updated_at - timedelta(days=1),
    )


def writer(store) -> IdempotentWriter:  # type: ignore[no-untyped-def]
    return IdempotentWriter(store=store)


# -- the four dangerous shapes ------------------------------------------
def test_an_expired_claim_without_reconciliation_never_creates_again():
    store = InMemoryIdempotencyStore()
    expired(store)
    with pytest.raises(UncertainOperation):
        writer(store).write(
            key=KEY,
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("an expired claim must not create again"),
        )
    assert store.get(KEY).state is OperationState.UNCERTAIN


def test_an_expired_claim_whose_reconciliation_fails_never_creates_again():
    store = InMemoryIdempotencyStore()
    expired(store)

    def reconcile() -> str | None:
        raise RuntimeError("the Site did not answer")

    with pytest.raises(UncertainOperation):
        writer(store).write(
            key=KEY,
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("a failed reconciliation must not create again"),
            reconcile=reconcile,
        )
    assert store.get(KEY).state is OperationState.UNCERTAIN


def test_an_expired_claim_whose_reconciliation_finds_nothing_never_creates_again():
    store = InMemoryIdempotencyStore()
    expired(store)
    with pytest.raises(UncertainOperation):
        writer(store).write(
            key=KEY,
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("no result is not proof that nothing was created"),
            reconcile=lambda: None,
        )
    assert store.get(KEY).state is OperationState.UNCERTAIN


def test_an_expired_claim_that_reconciles_becomes_succeeded():
    store = InMemoryIdempotencyStore()
    expired(store)
    result = writer(store).write(
        key=KEY,
        operation="ensure_customer",
        payload=PAYLOAD,
        create=lambda: pytest.fail("reconciliation is the way forward, not a new create"),
        reconcile=lambda: "CUST-0001",
    )
    assert result.remote_ref == "CUST-0001"
    assert result.created is False
    assert store.get(KEY).state is OperationState.SUCCEEDED


def test_a_fresh_claim_still_creates_once_and_replays_from_the_record():
    store = InMemoryIdempotencyStore()
    writes: list[str] = []

    def create() -> str:
        writes.append("create")
        return "CUST-0001"

    w = writer(store)
    first = w.write(key=KEY, operation="ensure_customer", payload=PAYLOAD, create=create)
    second = w.write(key=KEY, operation="ensure_customer", payload=PAYLOAD, create=create)
    assert first.created is True and second.created is False
    assert second.remote_ref == first.remote_ref
    assert writes == ["create"]


def test_a_claim_held_by_another_worker_is_refused_without_marking_it_uncertain():
    store = InMemoryIdempotencyStore()
    store.claim(key=KEY, operation="ensure_customer", fingerprint=fingerprint_of(PAYLOAD))
    with pytest.raises(OperationInProgress):
        writer(store).write(
            key=KEY,
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("a live claim must not create again"),
        )
    assert store.get(KEY).state is OperationState.PENDING


def test_a_different_payload_under_the_same_key_is_still_a_conflict():
    store = InMemoryIdempotencyStore()
    w = writer(store)
    w.write(
        key=KEY,
        operation="ensure_customer",
        payload=PAYLOAD,
        create=lambda: "CUST-0001",
    )
    with pytest.raises(IdempotencyConflict):
        w.write(
            key=KEY,
            operation="ensure_customer",
            payload={**PAYLOAD, "customer_type": "Individual"},
            create=lambda: pytest.fail("must not create"),
        )


def test_a_crash_after_the_remote_create_cannot_produce_a_second_document():
    """The Site created the document; the worker died before recording it."""
    store = InMemoryIdempotencyStore()
    remote: list[str] = []

    class Crash(Exception):
        pass

    def create_then_die() -> str:
        remote.append("CUST-0001")  # the Site has it now
        raise Crash("process died after the create")

    with pytest.raises(Crash):
        writer(store).write(
            key=KEY, operation="ensure_customer", payload=PAYLOAD, create=create_then_die
        )
    # The writer recorded the unknown outcome, so the next attempt refuses to create.
    assert store.get(KEY).state is OperationState.UNCERTAIN
    with pytest.raises(UncertainOperation):
        writer(store).write(
            key=KEY,
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: remote.append("CUST-0002") or "CUST-0002",
        )
    assert remote == ["CUST-0001"]


def test_concurrent_claims_cannot_both_create(tmp_path: Path):
    """The durable store's unique key is what makes this true across processes."""
    store = SqlIdempotencyStore(tmp_path / "concurrent.db")
    created: list[str] = []
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def attempt(index: int) -> None:
        barrier.wait()
        try:
            result = IdempotentWriter(store=store).write(
                key=KEY,
                operation="ensure_customer",
                payload=PAYLOAD,
                create=lambda: created.append(f"create-{index}") or f"CUST-{index}",
            )
            outcomes.append("created" if result.created else "reused")
        except (OperationInProgress, UncertainOperation, IdempotencyConflict):
            outcomes.append("refused")

    threads = [threading.Thread(target=attempt, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(created) == 1, created
    assert outcomes.count("created") == 1, outcomes
    assert set(outcomes) <= {"created", "refused", "reused"}


# -- the durable store ---------------------------------------------------
def _sql_expired(store: SqlIdempotencyStore, key: str) -> None:
    store.claim(key=key, operation="ensure_customer", fingerprint=fingerprint_of(PAYLOAD))
    # Rewind updated_at so the claim looks abandoned, as it would after a long pause.
    import sqlite3
    from datetime import datetime, timezone

    old = (datetime.now(tz=timezone.utc) - timedelta(days=1)).isoformat()
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE external_operations SET updated_at = ? WHERE idempotency_key = ?", (old, key)
        )


def test_the_durable_store_keeps_the_same_properties_after_reopening(tmp_path: Path):
    path = tmp_path / "idempotency.db"
    first = SqlIdempotencyStore(path)
    _sql_expired(first, "durable-expired")
    with pytest.raises(UncertainOperation):
        IdempotentWriter(store=first).write(
            key="durable-expired",
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("must not create"),
        )
    assert first.get("durable-expired").state is OperationState.UNCERTAIN

    reopened = SqlIdempotencyStore(path)
    record = reopened.get("durable-expired")
    assert record is not None and record.state is OperationState.UNCERTAIN
    with pytest.raises(UncertainOperation):
        IdempotentWriter(store=reopened).write(
            key="durable-expired",
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("a reopened store must refuse just the same"),
        )


def test_the_durable_store_reconciles_a_recorded_reference(tmp_path: Path):
    store = SqlIdempotencyStore(tmp_path / "idempotency.db")
    store.claim(key="durable-ok", operation="ensure_customer", fingerprint=fingerprint_of(PAYLOAD))
    store.complete("durable-ok", remote_ref="CUST-0001")
    reopened = SqlIdempotencyStore(tmp_path / "idempotency.db")
    result = IdempotentWriter(store=reopened).write(
        key="durable-ok",
        operation="ensure_customer",
        payload=PAYLOAD,
        create=lambda: pytest.fail("must not create"),
    )
    assert result.remote_ref == "CUST-0001"
    assert result.reused is True


def test_a_stale_attempt_cannot_overwrite_a_terminal_state(tmp_path: Path):
    store = SqlIdempotencyStore(tmp_path / "idempotency.db")
    store.claim(key="durable-race", operation="ensure_customer", fingerprint="fp")
    store.complete("durable-race", remote_ref="CUST-0001")
    # The late attempt tries to mark it uncertain; the compare-and-set refuses.
    assert (
        store.transition(
            "durable-race", expected=(OperationState.PENDING,), state=OperationState.UNCERTAIN
        )
        is None
    )
    assert store.get("durable-race").state is OperationState.SUCCEEDED
    assert store.get("durable-race").remote_ref == "CUST-0001"
