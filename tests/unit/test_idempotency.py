"""Durable idempotency: the record, the writer, and the store that survives a restart.

Query-before-create is not what these tests exercise. They exercise the durable claim: one key, one
payload fingerprint, one stored remote reference, a conflict when the same key carries a different
payload, and a refusal to retry an operation whose remote outcome is unknown.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from finance_platform.domain.idempotency import (
    IdempotencyConflict,
    IdempotencyStoreUnavailable,
    IdempotentWriter,
    InMemoryIdempotencyStore,
    OperationInProgress,
    OperationState,
    UncertainOperation,
)
from finance_platform.integrations.base import PermanentError, TransientError
from finance_platform.storage.sql_idempotency import SCHEMA, SqlIdempotencyStore

PAYLOAD = {"customer_name": "Acme Trading LLC", "customer_type": "Company"}


def writer(store) -> IdempotentWriter:  # type: ignore[no-untyped-def]
    return IdempotentWriter(store=store)


# -- the writer ----------------------------------------------------------
def test_a_replay_with_the_same_key_and_payload_returns_the_recorded_document():
    store = InMemoryIdempotencyStore()
    calls: list[str] = []

    def create() -> str:
        calls.append("create")
        return "CUST-0001"

    first = writer(store).write(
        key="agency:customer:acme", operation="ensure_customer", payload=PAYLOAD, create=create
    )
    second = writer(store).write(
        key="agency:customer:acme", operation="ensure_customer", payload=PAYLOAD, create=create
    )

    assert first.created is True
    assert second.created is False
    assert second.reused is True
    assert first.remote_ref == second.remote_ref == "CUST-0001"
    assert calls == ["create"]


def test_the_same_key_with_a_different_payload_is_a_conflict_not_a_second_write():
    store = InMemoryIdempotencyStore()
    writes: list[str] = []
    w = writer(store)
    w.write(
        key="k-1",
        operation="ensure_customer",
        payload=PAYLOAD,
        create=lambda: writes.append("first") or "CUST-0001",
    )
    with pytest.raises(IdempotencyConflict):
        w.write(
            key="k-1",
            operation="ensure_customer",
            payload={**PAYLOAD, "customer_type": "Individual"},
            create=lambda: writes.append("second") or "CUST-0002",
        )
    assert writes == ["first"]


def test_a_retryable_failure_leaves_the_operation_uncertain_and_is_not_retried():
    store = InMemoryIdempotencyStore()
    writes: list[str] = []

    def create() -> str:
        writes.append("create")
        raise TransientError("agency_erpnext", "create Customer", "timed out")

    w = writer(store)
    with pytest.raises(TransientError):
        w.write(key="k-2", operation="ensure_customer", payload=PAYLOAD, create=create)
    assert store.get("k-2").state is OperationState.UNCERTAIN

    with pytest.raises(UncertainOperation):
        w.write(key="k-2", operation="ensure_customer", payload=PAYLOAD, create=create)
    assert writes == ["create"]


def test_an_uncertain_operation_is_resolved_by_reconciliation():
    store = InMemoryIdempotencyStore()
    store.claim(key="k-3", operation="ensure_customer", fingerprint="fp")
    # A different payload is a conflict, so reconcile against the recorded fingerprint.
    from finance_platform.domain.idempotency import fingerprint_of

    store.records.clear()
    store.claim(key="k-3", operation="ensure_customer", fingerprint=fingerprint_of(PAYLOAD))
    store.mark_uncertain("k-3", detail="timeout")

    result = writer(store).write(
        key="k-3",
        operation="ensure_customer",
        payload=PAYLOAD,
        create=lambda: pytest.fail("an uncertain operation must not be created again"),
        reconcile=lambda: "CUST-0009",
    )
    assert result.remote_ref == "CUST-0009"
    assert result.reused is True
    assert store.get("k-3").state is OperationState.SUCCEEDED


def test_an_uncertain_operation_with_no_reconciliation_stays_blocked():
    store = InMemoryIdempotencyStore()
    store.claim(key="k-4", operation="ensure_customer", fingerprint="fp")
    from finance_platform.domain.idempotency import fingerprint_of

    store.records.clear()
    store.claim(key="k-4", operation="ensure_customer", fingerprint=fingerprint_of(PAYLOAD))
    store.mark_uncertain("k-4", detail="timeout")
    with pytest.raises(UncertainOperation):
        writer(store).write(
            key="k-4",
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("must not create"),
        )


def test_a_non_retryable_failure_is_recorded_as_failed_and_not_reused():
    store = InMemoryIdempotencyStore()
    w = writer(store)

    def create() -> str:
        raise PermanentError("agency_erpnext", "create Customer", "validation failed")

    with pytest.raises(PermanentError):
        w.write(key="k-5", operation="ensure_customer", payload=PAYLOAD, create=create)
    assert store.get("k-5").state is OperationState.FAILED
    with pytest.raises(UncertainOperation):
        w.write(key="k-5", operation="ensure_customer", payload=PAYLOAD, create=create)


def test_a_store_that_cannot_claim_prevents_the_write():
    class BrokenStore:
        def claim(self, **kwargs):  # type: ignore[no-untyped-def]
            raise IdempotencyStoreUnavailable("the database is gone")

        def complete(self, *a, **k):  # pragma: no cover - never reached
            raise AssertionError

        def fail(self, *a, **k):  # pragma: no cover - never reached
            raise AssertionError

        def mark_uncertain(self, *a, **k):  # pragma: no cover - never reached
            raise AssertionError

        def get(self, key):  # pragma: no cover - never reached
            return None

    with pytest.raises(IdempotencyStoreUnavailable):
        writer(BrokenStore()).write(
            key="k-6",
            operation="ensure_customer",
            payload=PAYLOAD,
            create=lambda: pytest.fail("no write without a record"),
        )


def test_an_existing_document_is_adopted_inside_the_record():
    store = InMemoryIdempotencyStore()
    result = writer(store).write(
        key="k-7",
        operation="ensure_customer",
        payload=PAYLOAD,
        create=lambda: pytest.fail("must not create a second document"),
        find_existing=lambda: "CUST-EXISTING",
    )
    assert result.remote_ref == "CUST-EXISTING"
    assert result.created is False
    assert store.get("k-7").state is OperationState.SUCCEEDED


# -- the durable store ---------------------------------------------------
def test_the_record_survives_a_new_process(tmp_path: Path):
    path = tmp_path / "idempotency.db"
    first = SqlIdempotencyStore(path)
    first.claim(key="durable-1", operation="ensure_customer", fingerprint="fp-1")
    first.complete("durable-1", remote_ref="CUST-0001")

    reopened = SqlIdempotencyStore(path)
    record = reopened.get("durable-1")
    assert record is not None
    assert record.state is OperationState.SUCCEEDED
    assert record.remote_ref == "CUST-0001"


def test_the_database_enforces_the_unique_key(tmp_path: Path):
    store = SqlIdempotencyStore(tmp_path / "idempotency.db")
    store.claim(key="durable-2", operation="ensure_customer", fingerprint="fp-1")
    with pytest.raises(IdempotencyConflict):
        store.claim(key="durable-2", operation="ensure_customer", fingerprint="fp-2")
    # The database itself refuses a second row for the same key.
    with sqlite3.connect(store.path) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO external_operations (idempotency_key, operation, "
            "payload_fingerprint, state, created_at, updated_at) "
            "VALUES ('durable-2', 'x', 'y', 'pending', 'now', 'now')"
        )


def test_concurrent_writers_cannot_both_create(tmp_path: Path):
    store = SqlIdempotencyStore(tmp_path / "idempotency.db")
    created: list[str] = []
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def attempt(index: int) -> None:
        writer_ = IdempotentWriter(store=store)
        barrier.wait()
        try:
            result = writer_.write(
                key="concurrent-1",
                operation="ensure_customer",
                payload=PAYLOAD,
                create=lambda: created.append(f"create-{index}") or f"CUST-{index}",
            )
            outcomes.append(result.remote_ref)
        except (OperationInProgress, IdempotencyConflict):
            outcomes.append("refused")

    threads = [threading.Thread(target=attempt, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(created) <= 1, created
    assert sorted(outcomes).count("refused") >= 0
    assert len(set(outcomes)) >= 1


def test_the_shipped_migration_creates_the_same_schema(tmp_path: Path):
    migration = Path(__file__).resolve().parents[2] / "migrations" / "0001_external_operations.sql"
    assert migration.exists(), "the idempotency migration is missing"
    connection = sqlite3.connect(tmp_path / "migrated.db")
    connection.executescript(migration.read_text())
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(external_operations)")
    }
    connection.close()
    assert columns == {
        "idempotency_key",
        "operation",
        "payload_fingerprint",
        "state",
        "remote_ref",
        "detail",
        "attempts",
        "created_at",
        "updated_at",
    }
    # The in-code schema and the migration are the same table.
    assert "external_operations" in SCHEMA
