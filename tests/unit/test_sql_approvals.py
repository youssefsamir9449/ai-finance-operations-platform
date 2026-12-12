"""The durable approval store: one row per approval, one winner per claim, nothing lost on restart.

The in-memory store coordinates nothing across processes and loses everything on restart, which is why
Gate A12 is open until a durable one exists. These tests hold the durable store to the properties the
gate names: the approval survives the store being closed and reopened, a concurrent claim has one
winner, a replay cannot consume the same approval twice, an interrupted transition cannot reset it, and
storage that cannot answer refuses rather than reporting that there is nothing to find.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from finance_platform.domain.approvals import (
    ApprovalNotFound,
    ApprovalStatus,
    ApprovalStoreUnavailable,
    ConcurrentModification,
    InMemoryApprovalStore,
    InvalidApproval,
    InvalidTransition,
    is_legal_transition,
)
from finance_platform.storage.sql_approvals import SqlApprovalStore
from tests.harness import NOW, decide, service

from tests.unit.test_approvals import identity


@pytest.fixture()
def store(tmp_path: Path) -> SqlApprovalStore:
    return SqlApprovalStore(tmp_path / "approvals.sqlite3")


def requested(store: SqlApprovalStore):  # type: ignore[no-untyped-def]
    """A pending approval, created through the service the worker would use."""
    svc = service(store=store)  # type: ignore[arg-type]
    return svc, svc.request(
        identity=identity(),
        financial={
            "doctype": "Purchase Invoice",
            "header": {"company": "Acme Trading LLC", "supplier": "SUP-1", "bill_no": "INV-1"},
            "items": [{"expense_account": "Expenses - ATL", "amount": "100.00"}],
            "taxes": [],
            "totals": {"net_total": "100.00", "tax_total": "14.00", "grand_total": "114.00"},
        },
        requested_by="client-finance-agent",
        amount=__import__("decimal").Decimal("114.00"),
    )


def approved(store: SqlApprovalStore):  # type: ignore[no-untyped-def]
    svc, state = requested(store)
    decided = decide(svc, state)
    return svc, decided


# -- the store is durable, and the store is the one the service uses ----
def test_the_store_declares_itself_durable_and_the_in_memory_one_does_not(store):
    assert store.durable is True
    assert InMemoryApprovalStore.durable is False


def test_an_approval_survives_the_store_being_closed_and_reopened(tmp_path):
    path = tmp_path / "approvals.sqlite3"
    first = SqlApprovalStore(path)
    svc, state = requested(first)
    reopened = SqlApprovalStore(path)
    restored = reopened.get(state.approval_id)
    assert restored is not None
    assert restored.status is ApprovalStatus.PENDING
    assert restored.request.payload_hash == state.request.payload_hash
    assert restored.request.snapshot == dict(state.request.snapshot)
    assert restored.request.identity.customer_id == "cust-a"
    assert restored.request.identity.process_id == "proc-1"
    assert restored.request.expires_at == state.request.expires_at
    assert svc is not None


def test_a_decision_survives_reopening_with_its_approver_and_payload(store):
    svc, decided = approved(store)
    reopened = SqlApprovalStore(Path(store.path))
    restored = reopened.get(decided.approval_id)
    assert restored is not None
    assert restored.status is ApprovalStatus.APPROVED
    assert restored.record is not None
    assert restored.record.approver_id == "youssef"
    assert restored.record.payload_hash_seen == decided.request.payload_hash
    assert restored.record.decision.value == "approved"
    assert restored.version == decided.version


def test_the_durable_store_keeps_every_field_the_gate_names(store):
    svc, state = approved(store)
    restored = store.get(state.approval_id)
    assert restored.request.canonical_version == state.request.canonical_version
    assert restored.request.context_hash == state.request.context_hash
    assert restored.request.policy == dict(state.request.policy)
    assert restored.request.authorization.requested_by == "client-finance-agent"
    assert restored.request.generation == 0
    assert restored.record.authorization


# -- creation is atomic --------------------------------------------------
def test_create_or_get_returns_the_existing_approval(store):
    svc, state = requested(store)
    again, created = store.create_or_get(state)
    assert created is False
    assert again.approval_id == state.approval_id


def test_create_refuses_a_second_approval_with_the_same_id(store):
    _svc, state = requested(store)
    with pytest.raises(InvalidApproval):
        store.create(state)


def test_get_of_an_unknown_approval_is_none_not_an_error(store):
    assert store.get("approval-does-not-exist") is None


# -- compare-and-set, and the single-use claim ---------------------------
def test_a_claim_moves_the_approval_once(store):
    svc, state = approved(store)
    claimed = store.compare_and_set(
        state.approval_id,
        expected_version=state.version,
        expected=frozenset({ApprovalStatus.APPROVED}),
        new_status=ApprovalStatus.POSTING_CLAIMED,
        changes={
            "claim": __import__("finance_platform.domain.approvals", fromlist=["PostingClaim"]).PostingClaim(
                operation_id="op-1",
                document_ref="PI-1",
                claimed_by="posting-worker",
                claimed_at=NOW,
            )
        },
    )
    assert claimed.status is ApprovalStatus.POSTING_CLAIMED
    assert claimed.claim is not None
    assert claimed.claim.operation_id == "op-1"


def test_a_second_claim_on_the_same_version_is_refused(store):
    svc, state = approved(store)
    first = store.compare_and_set(
        state.approval_id,
        expected_version=state.version,
        expected=frozenset({ApprovalStatus.APPROVED}),
        new_status=ApprovalStatus.POSTING_CLAIMED,
        changes={"detail": "first"},
    )
    with pytest.raises(ConcurrentModification):
        store.compare_and_set(
            state.approval_id,
            expected_version=state.version,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={"detail": "second"},
        )
    assert store.get(state.approval_id).detail == "first"
    assert first.version == state.version + 1


def test_concurrent_claims_have_exactly_one_winner(store):
    svc, state = approved(store)
    barrier = threading.Barrier(4)
    winners: list[str] = []
    refused: list[str] = []

    def claim(index: int) -> None:
        barrier.wait()
        try:
            store.compare_and_set(
                state.approval_id,
                expected_version=state.version,
                expected=frozenset({ApprovalStatus.APPROVED}),
                new_status=ApprovalStatus.POSTING_CLAIMED,
                changes={"detail": f"attempt-{index}"},
            )
            winners.append(f"attempt-{index}")
        except (ConcurrentModification, ApprovalStoreUnavailable):
            refused.append(f"attempt-{index}")

    threads = [threading.Thread(target=claim, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(winners) == 1, winners
    assert len(refused) == 3, refused
    assert store.get(state.approval_id).status is ApprovalStatus.POSTING_CLAIMED


def test_a_posted_approval_cannot_be_claimed_again(store):
    svc, state = approved(store)
    claimed = store.compare_and_set(
        state.approval_id,
        expected_version=state.version,
        expected=frozenset({ApprovalStatus.APPROVED}),
        new_status=ApprovalStatus.POSTING_CLAIMED,
        changes={"detail": "claimed"},
    )
    posted = store.compare_and_set(
        state.approval_id,
        expected_version=claimed.version,
        expected=frozenset({ApprovalStatus.POSTING_CLAIMED}),
        new_status=ApprovalStatus.POSTED,
        changes={"detail": "posted"},
    )
    assert posted.status is ApprovalStatus.POSTED
    with pytest.raises(ConcurrentModification):
        store.compare_and_set(
            state.approval_id,
            expected_version=posted.version,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={"detail": "replay"},
        )


def test_a_terminal_approval_cannot_move_at_all(store):
    svc, state = approved(store)
    rejected_store_state = store.get(state.approval_id)
    assert rejected_store_state is not None
    with pytest.raises(InvalidTransition):
        store.compare_and_set(
            state.approval_id,
            expected_version=state.version,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.PENDING,
            changes={},
        )


def test_an_interrupted_transition_cannot_reset_the_approval(store):
    """A worker that died mid-transition leaves the record where it was; nothing resets it."""
    svc, state = approved(store)
    before = store.get(state.approval_id)
    with pytest.raises(ConcurrentModification):
        store.compare_and_set(
            state.approval_id,
            expected_version=state.version - 1,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={"detail": "stale worker"},
        )
    after = store.get(state.approval_id)
    assert after.status is before.status
    assert after.version == before.version


def test_an_unknown_approval_cannot_be_transitioned(store):
    with pytest.raises(ApprovalNotFound):
        store.compare_and_set(
            "missing",
            expected_version=0,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={},
        )


def test_a_transition_cannot_smuggle_in_a_field(store):
    svc, state = approved(store)
    with pytest.raises(InvalidTransition):
        store.compare_and_set(
            state.approval_id,
            expected_version=state.version,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={"payload_hash": "changed"},
        )


def test_the_lifecycle_is_one_answer_for_both_stores():
    for current in ApprovalStatus:
        for new in ApprovalStatus:
            assert is_legal_transition(current, new) == (
                new in {
                    ApprovalStatus.PENDING: {
                        ApprovalStatus.APPROVED,
                        ApprovalStatus.REJECTED,
                        ApprovalStatus.EXPIRED,
                        ApprovalStatus.SUPERSEDED,
                    },
                    ApprovalStatus.APPROVED: {
                        ApprovalStatus.POSTING_CLAIMED,
                        ApprovalStatus.EXPIRED,
                        ApprovalStatus.SUPERSEDED,
                    },
                    ApprovalStatus.POSTING_CLAIMED: {
                        ApprovalStatus.POSTING_CLAIMED,
                        ApprovalStatus.POSTED,
                        ApprovalStatus.OUTCOME_UNKNOWN,
                        ApprovalStatus.FAILED,
                    },
                    ApprovalStatus.OUTCOME_UNKNOWN: {
                        ApprovalStatus.POSTED,
                        ApprovalStatus.FAILED,
                        ApprovalStatus.POSTING_CLAIMED,
                    },
                    ApprovalStatus.FAILED: {ApprovalStatus.POSTING_CLAIMED},
                }.get(current, set())
            )


# -- the audit trail ----------------------------------------------------
def test_every_transition_is_appended_in_order(store):
    svc, state = approved(store)
    claimed = store.compare_and_set(
        state.approval_id,
        expected_version=state.version,
        expected=frozenset({ApprovalStatus.APPROVED}),
        new_status=ApprovalStatus.POSTING_CLAIMED,
        changes={"detail": "claimed"},
    )
    store.compare_and_set(
        state.approval_id,
        expected_version=claimed.version,
        expected=frozenset({ApprovalStatus.POSTING_CLAIMED}),
        new_status=ApprovalStatus.POSTED,
        changes={"detail": "posted"},
    )
    history = store.history(state.approval_id)
    assert [entry["to"] for entry in history] == [
        "pending",
        "approved",
        "posting_claimed",
        "posted",
    ]
    assert [entry["version"] for entry in history] == sorted(entry["version"] for entry in history)
    assert history[-1]["detail"] == "posted"


# -- the claim index ----------------------------------------------------
def test_the_operation_index_finds_the_approval_holding_a_claim(store):
    from finance_platform.domain.approvals import PostingClaim

    svc, state = approved(store)
    store.compare_and_set(
        state.approval_id,
        expected_version=state.version,
        expected=frozenset({ApprovalStatus.APPROVED}),
        new_status=ApprovalStatus.POSTING_CLAIMED,
        changes={
            "claim": PostingClaim(
                operation_id="op-42",
                document_ref="PI-1",
                claimed_by="posting-worker",
                claimed_at=NOW,
            )
        },
    )
    assert store.claim_for_operation("op-42") == state.approval_id
    assert store.claim_for_operation("op-unknown") is None


# -- storage that cannot answer ----------------------------------------
def test_a_store_that_cannot_be_opened_refuses(tmp_path):
    path = tmp_path / "nope" / "deeper" / "approvals.sqlite3"
    with pytest.raises(ApprovalStoreUnavailable):
        SqlApprovalStore(path)


def test_a_read_that_fails_is_a_refusal_not_an_absence(store):
    svc, state = requested(store)
    Path(store.path).unlink()
    with pytest.raises(ApprovalStoreUnavailable):
        store.get(state.approval_id)


def test_the_shipped_migration_creates_the_same_schema(tmp_path):
    migration = Path(__file__).resolve().parents[2] / "migrations" / "0002_approvals.sql"
    assert migration.exists(), "the approvals migration is missing"
    connection = sqlite3.connect(tmp_path / "migrated.sqlite3")
    try:
        connection.executescript(migration.read_text())
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert {"approvals", "approval_transitions"} <= tables


def test_the_expiry_is_recorded_so_a_stale_approval_can_be_refused(store):
    state = service(store=store, ttl=timedelta(hours=1)).request(  # type: ignore[arg-type]
        identity=identity(),
        financial={
            "doctype": "Purchase Invoice",
            "header": {"company": "Acme Trading LLC", "supplier": "SUP-1", "bill_no": "INV-1"},
            "items": [{"expense_account": "Expenses - ATL", "amount": "100.00"}],
            "taxes": [],
            "totals": {"net_total": "100.00", "tax_total": "14.00", "grand_total": "114.00"},
        },
        requested_by="client-finance-agent",
        amount=__import__("decimal").Decimal("114.00"),
    )
    restored = SqlApprovalStore(store.path).get(state.approval_id)
    assert restored.request.expires_at - restored.request.created_at == timedelta(hours=1)


# -- the contention harness (C10 evidence that does not need a Site) ----
def test_the_contention_harness_sees_exactly_one_winner(store):
    from finance_platform.storage.approval_contention import run

    svc, state = approved(store)
    result = run(store, state, attempts=4)
    assert result.single_winner is True
    assert len(result.winners) == 1
    assert len(result.refused) == 3
    assert result.final_status == "posting_claimed"


def test_the_contention_harness_reports_a_store_that_lets_two_win(store):
    """A harness that could not tell a broken store from a working one would be no evidence at all."""
    from finance_platform.domain.approvals import ApprovalState
    from finance_platform.storage.approval_contention import run

    class Permissive:
        """A store whose compare-and-set refuses nothing, which is the failure C10 exists to catch."""

        durable = True

        def __init__(self, seed) -> None:  # type: ignore[no-untyped-def]
            self._seed = seed

        def get(self, approval_id):  # type: ignore[no-untyped-def]
            return ApprovalState(
                request=self._seed.request,
                status=ApprovalStatus.POSTING_CLAIMED,
                claim=None,
                version=self._seed.version,
            )

        def compare_and_set(self, approval_id, **kw):  # type: ignore[no-untyped-def]
            return self.get(approval_id)

    svc, state = approved(store)
    result = run(Permissive(state), state, attempts=3)
    assert result.single_winner is False
    assert len(result.winners) == 3


# -- the contention result must be proved by what the store persisted ----
def _state_with(seed, **overrides):  # type: ignore[no-untyped-def]
    from finance_platform.domain.approvals import ApprovalState

    values = {"request": seed.request, "status": ApprovalStatus.POSTING_CLAIMED, "version": seed.version}
    values.update(overrides)
    return ApprovalState(**values)


class _Scripted:
    """A store with exactly one winner and a chosen state afterwards.

    The winner is real (one compare-and-set succeeds, the rest are refused), so the checks that read
    the persisted state back are the only thing under test here.
    """

    durable = True

    def __init__(self, final) -> None:  # type: ignore[no-untyped-def]
        self._final = final
        self._accepted = False
        self._lock = threading.Lock()

    def get(self, approval_id):  # type: ignore[no-untyped-def]
        if isinstance(self._final, Exception):
            raise self._final
        return self._final

    def compare_and_set(self, approval_id, **kw):  # type: ignore[no-untyped-def]
        with self._lock:
            if not self._accepted:
                self._accepted = True
                return self._final
        raise ConcurrentModification("another attempt claimed it first")


def test_the_contention_result_carries_the_persisted_claim(store):
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    result = run(store, state, attempts=4)
    winner = result.winners[0]
    assert result.persisted_operation_id == f"c10:{winner}"
    assert result.persisted_claimed_by == winner
    assert result.problems == ()


def test_no_successful_claim_is_not_a_single_winner(store):
    """A store that refuses every attempt is not a single winner, whatever it left behind."""
    from finance_platform.domain.approvals import ConcurrentModification
    from finance_platform.storage.approval_contention import run

    class RefusesAll:
        durable = True

        def __init__(self, seed) -> None:  # type: ignore[no-untyped-def]
            self._seed = seed

        def get(self, approval_id):  # type: ignore[no-untyped-def]
            return self._seed

        def compare_and_set(self, approval_id, **kw):  # type: ignore[no-untyped-def]
            raise ConcurrentModification("never claimed")

    _svc, state = approved(store)
    result = run(RefusesAll(state), state, attempts=3)
    assert result.single_winner is False
    assert result.winners == ()


def test_a_missing_final_approval_is_not_a_single_winner(store):
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    result = run(_Scripted(None), state, attempts=3)
    assert result.single_winner is False
    assert any("read back" in problem for problem in result.problems)


def test_a_final_status_other_than_posting_claimed_is_not_a_single_winner(store):
    from finance_platform.domain.approvals import ApprovalStatus as Status
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    result = run(_Scripted(_state_with(state, status=Status.APPROVED)), state, attempts=3)
    assert result.single_winner is False
    assert any("posting_claimed" in problem for problem in result.problems)


def test_a_missing_persisted_claim_is_not_a_single_winner(store):
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    result = run(_Scripted(_state_with(state, claim=None)), state, attempts=3)
    assert result.single_winner is False
    assert any("not persisted" in problem for problem in result.problems)


def test_a_claim_for_another_operation_is_not_a_single_winner(store):
    from finance_platform.domain.approvals import PostingClaim
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    claim = PostingClaim(
        operation_id="c10:attempt-999", document_ref="C10-DOC",
        claimed_by="attempt-0", claimed_at=state.request.created_at,
    )
    result = run(_Scripted(_state_with(state, claim=claim)), state, attempts=3)
    assert result.single_winner is False
    assert any("operation" in problem for problem in result.problems)


def test_a_claim_by_another_actor_is_not_a_single_winner(store):
    from finance_platform.domain.approvals import PostingClaim
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    claim = PostingClaim(
        operation_id="c10:attempt-0", document_ref="C10-DOC",
        claimed_by="someone-else", claimed_at=state.request.created_at,
    )
    result = run(_Scripted(_state_with(state, claim=claim)), state, attempts=3)
    assert result.single_winner is False
    assert any("claimed_by" in problem or "was made by" in problem for problem in result.problems)


def test_a_storage_failure_while_reading_the_result_propagates(store):
    """A store that cannot be read is not a contention refusal, and must not read as one."""
    from finance_platform.domain.approvals import ApprovalStoreUnavailable
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    with pytest.raises(ApprovalStoreUnavailable):
        run(_Scripted(ApprovalStoreUnavailable("the store went away")), state, attempts=3)


# -- a connection that cannot be opened is the storage contract's error ---
@pytest.mark.parametrize("operation", ["get", "compare_and_set", "create"])
def test_a_connection_failure_is_a_store_unavailable_error(store, tmp_path, operation):
    from finance_platform.domain.approvals import ApprovalStoreUnavailable

    _svc, state = approved(store)
    broken = SqlApprovalStore(store.path)
    broken.path = str(tmp_path / "no-such-directory" / "approvals.sqlite3")
    with pytest.raises(ApprovalStoreUnavailable) as raised:
        if operation == "get":
            broken.get(state.approval_id)
        elif operation == "compare_and_set":
            broken.compare_and_set(
                state.approval_id,
                expected_version=state.version,
                expected=frozenset({ApprovalStatus.APPROVED}),
                new_status=ApprovalStatus.POSTING_CLAIMED,
                changes={},
            )
        else:
            broken.create(state)
    assert isinstance(raised.value.__cause__, sqlite3.Error)


# -- a worker failure is not a contention refusal ------------------------
class _FailingWorker:
    """A store that raises whatever it is told, from inside every claiming thread."""

    durable = True

    def __init__(self, seed, error) -> None:  # type: ignore[no-untyped-def]
        self._seed = seed
        self._error = error

    def get(self, approval_id):  # type: ignore[no-untyped-def]
        return self._seed

    def compare_and_set(self, approval_id, **kw):  # type: ignore[no-untyped-def]
        raise self._error


def test_a_storage_failure_inside_a_worker_reaches_the_caller(store):
    from finance_platform.domain.approvals import ApprovalStoreUnavailable
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    error = ApprovalStoreUnavailable("the approval store went away mid-check")
    with pytest.raises(ApprovalStoreUnavailable) as raised:
        run(_FailingWorker(state, error), state, attempts=3)
    assert raised.value is error
    assert "went away" in str(raised.value)


def test_an_unexpected_worker_exception_reaches_the_caller(store):
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    with pytest.raises(RuntimeError, match="a bug in the store"):
        run(_FailingWorker(state, RuntimeError("a bug in the store")), state, attempts=3)


def test_a_worker_failure_is_never_counted_as_a_refusal(store):
    from finance_platform.domain.approvals import ApprovalStoreUnavailable
    from finance_platform.storage.approval_contention import run

    _svc, state = approved(store)
    result = None
    with pytest.raises(ApprovalStoreUnavailable):
        result = run(_FailingWorker(state, ApprovalStoreUnavailable("down")), state, attempts=3)
    # No ContentionResult was produced at all: a failure cannot be read as "all attempts refused".
    assert result is None


def test_every_worker_failure_is_kept_when_several_fail(store):
    """Three workers fail with three different exceptions; the caller keeps all of them.

    Each worker raises its own instance, keyed by its own claim label, so the assertion is about
    identity rather than about three copies of one object. Which worker fails first is a race, so the
    test asserts over the set of retained failures rather than over their order.
    """
    from finance_platform.storage.approval_contention import run

    created: dict[str, RuntimeError] = {}
    lock = threading.Lock()

    class Distinct:
        """A store where every claiming worker fails with its own exception."""

        durable = True

        def __init__(self, seed) -> None:  # type: ignore[no-untyped-def]
            self._seed = seed

        def get(self, approval_id):  # type: ignore[no-untyped-def]
            return self._seed

        def compare_and_set(self, approval_id, **kw):  # type: ignore[no-untyped-def]
            label = kw["changes"]["claim"].claimed_by
            with lock:
                error = created.setdefault(label, RuntimeError(f"worker {label} failed"))
            raise error

    _svc, state = approved(store)
    with pytest.raises(RuntimeError) as raised:
        run(Distinct(state), state, attempts=3)

    first = raised.value
    others = tuple(getattr(first, "additional_failures", ()))
    assert len(created) == 3, created
    assert len(others) == 2, others

    retained = (first, *others)
    # Every retained failure is one of the instances a worker actually raised: none was invented,
    # and none of the three was dropped.
    assert {id(error) for error in retained} == {id(error) for error in created.values()}
    assert all(isinstance(error, RuntimeError) for error in retained)
    # The messages are distinguishable, so a reader can tell which worker failed.
    assert {str(error) for error in retained} == {
        f"worker {label} failed" for label in created
    }
    assert len({str(error) for error in retained}) == 3
    # The caller-visible failure is the original object, not a copy or a wrapper.
    assert first in created.values()
    assert first.__traceback__ is not None


def test_a_mixed_worker_outcome_still_propagates_the_failure(store):
    """One worker winning does not excuse another worker's storage failure."""
    from finance_platform.domain.approvals import ApprovalStoreUnavailable, ConcurrentModification
    from finance_platform.storage.approval_contention import run

    class Mixed:
        durable = True

        def __init__(self, seed) -> None:  # type: ignore[no-untyped-def]
            self._seed = seed
            self._seen = 0
            self._lock = threading.Lock()

        def get(self, approval_id):  # type: ignore[no-untyped-def]
            return self._seed

        def compare_and_set(self, approval_id, **kw):  # type: ignore[no-untyped-def]
            with self._lock:
                self._seen += 1
                position = self._seen
            if position == 1:
                return self._seed
            if position == 2:
                raise ConcurrentModification("lost the race")
            raise ApprovalStoreUnavailable("the store failed after the race")

    _svc, state = approved(store)
    with pytest.raises(ApprovalStoreUnavailable):
        run(Mixed(state), state, attempts=3)
