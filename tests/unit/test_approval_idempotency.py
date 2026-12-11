"""Approval idempotency: one logical transaction, one authorization, and no quiet reuse.

An approval is created from the logical transaction identity *and* the authorization request
context. A retry of the same request gets the same approval back; a retry that changes who asked,
for how much, under which role or policy does not inherit the earlier decision.
"""

import threading
from datetime import timedelta
from decimal import Decimal

import pytest

from finance_platform.domain.approvals import (
    ApprovalContextConflict,
    ApprovalDecision,
    ApprovalNotFound,
    ApprovalService,
    ApprovalStatus,
    ConcurrentModification,
    InMemoryApprovalStore,
)
from finance_platform.domain.canonical import ApprovalIdentity
from tests.harness import NOW, claims, decide, service

FINANCIAL = {
    "doctype": "Purchase Invoice",
    "header": {"company": "Acme Trading LLC", "supplier": "SUP-1", "bill_no": "INV-1"},
    "totals": {"net_total": "100.00", "tax_total": "14.00", "grand_total": "114.00"},
}


def identity(**overrides) -> ApprovalIdentity:
    values = dict(
        customer_id="cust-a",
        site="acme.frappe.test",
        legal_entity="ATL",
        company="Acme Trading LLC",
        process_id="proc-1",
        workflow_id="wf-1",
        doctype="Purchase Invoice",
        subject_ref="SUP-1:INV-1",
    )
    values.update(overrides)
    return ApprovalIdentity(**values)


def ask(svc: ApprovalService, **overrides):
    values = dict(
        identity=identity(),
        financial=FINANCIAL,
        requested_by="client-finance-agent",
        amount=Decimal("114.00"),
        required_role="finance-approver",
    )
    values.update(overrides)
    return svc.request(**values)


# -- the same request ----------------------------------------------------------------------------
def test_an_identical_retry_returns_the_same_approval():
    svc = service()
    first = ask(svc)
    second = ask(svc)
    assert second.approval_id == first.approval_id
    assert second.request.created_at == first.request.created_at
    assert second.request.expires_at == first.request.expires_at
    assert len(svc.store._states) == 1


def test_an_identical_retry_after_a_decision_returns_the_same_state():
    svc = service()
    first = ask(svc)
    decided = decide(svc, first)
    again = ask(svc)
    assert again.approval_id == decided.approval_id
    assert again.status is ApprovalStatus.APPROVED
    assert again.record is not None and again.record.decision is ApprovalDecision.APPROVED


def test_a_retry_cannot_extend_the_expiry():
    svc = service()
    first = ask(svc, ttl=timedelta(hours=1))
    later = ask(svc, ttl=timedelta(days=30))
    assert later.request.expires_at == first.request.expires_at
    assert later.request.created_at == first.request.created_at


# -- a different authorization context -----------------------------------------------------------
@pytest.mark.parametrize(
    "change",
    [
        {"requested_by": "another-agent"},
        {"amount": Decimal("999.00")},
        {"required_role": "finance-controller"},
        {"policy": {"approval_threshold": "5000"}},
        {"metadata": {"channel": "email"}},
    ],
)
def test_a_retry_that_changes_the_authorization_context_is_a_conflict(change):
    svc = service()
    first = ask(svc)
    with pytest.raises(ApprovalContextConflict) as exc:
        ask(svc, **change)
    message = str(exc.value)
    assert first.approval_id in message
    # The original authorization is untouched and no second one was created.
    assert svc.get(first.approval_id).status is ApprovalStatus.PENDING
    assert len(svc.store._states) == 1


def test_a_conflicting_retry_cannot_reuse_an_approved_authorization():
    svc = service()
    first = ask(svc)
    decide(svc, first)
    with pytest.raises(ApprovalContextConflict):
        ask(svc, requested_by="someone-else")
    assert svc.get(first.approval_id).status is ApprovalStatus.APPROVED


def test_a_deliberate_new_generation_supersedes_the_earlier_one():
    svc = service()
    first = ask(svc)
    decide(svc, first)
    second = ask(svc, generation=1, required_role="finance-controller")

    assert second.approval_id != first.approval_id
    assert second.request.generation == 1
    assert svc.get(first.approval_id).status is ApprovalStatus.SUPERSEDED
    assert svc.get(first.approval_id).superseded_by == second.approval_id
    assert svc.get(second.approval_id).status is ApprovalStatus.PENDING


def test_a_new_generation_cannot_be_created_over_a_posted_transaction():
    svc = service()
    first = ask(svc)
    decide(svc, first)
    svc.claim_posting(
        first.approval_id,
        operation_id="op-1",
        document_ref="PI-0001",
        service_account_id="finance-platform-service-account",
    )
    svc.finalize(
        first.approval_id, operation_id="op-1", status=ApprovalStatus.POSTED, detail="posted"
    )
    with pytest.raises(ApprovalContextConflict):
        ask(svc, generation=1, required_role="finance-controller")


# -- different transactions ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "field,value",
    [
        ("customer_id", "cust-b"),
        ("site", "btl.frappe.test"),
        ("legal_entity", "BTL"),
        ("company", "Beta Trading LLC"),
        ("process_id", "proc-2"),
        ("workflow_id", "wf-2"),
        ("doctype", "Journal Entry"),
        ("subject_ref", "SUP-1:INV-2"),
        ("document_ref", "doc-2"),
    ],
)
def test_a_different_transaction_cannot_reuse_an_approval(field, value):
    svc = service()
    first = ask(svc)
    other = ask(svc, identity=identity(**{field: value}))
    assert other.approval_id != first.approval_id
    assert other.request.payload_hash != first.request.payload_hash


def test_a_different_payload_cannot_reuse_an_approval():
    svc = service()
    first = ask(svc)
    changed = dict(FINANCIAL)
    changed["totals"] = {"net_total": "100.00", "tax_total": "14.00", "grand_total": "115.00"}
    other = ask(svc, financial=changed)
    assert other.approval_id != first.approval_id


# -- concurrency ---------------------------------------------------------------------------------
def test_concurrent_identical_requests_create_one_approval():
    svc = service()
    results: list[str] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        try:
            results.append(ask(svc).approval_id)
        except Exception as exc:  # pragma: no cover - a failure is asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert len(set(results)) == 1
    assert len(svc.store._states) == 1


def test_concurrent_conflicting_requests_produce_one_approval_and_one_conflict():
    svc = service()
    outcomes: list[str] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker(requested_by: str) -> None:
        barrier.wait()
        try:
            outcomes.append(ask(svc, requested_by=requested_by).approval_id)
        except Exception as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("preparer-one",)),
        threading.Thread(target=worker, args=("preparer-two",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(outcomes) == 1, "exactly one request may create the authorization"
    assert len(errors) == 1
    assert isinstance(errors[0], ApprovalContextConflict)
    assert len(svc.store._states) == 1


def test_the_store_creates_or_gets_atomically():
    store = InMemoryApprovalStore()
    svc = ApprovalService(store=store)
    state = ask(svc)
    stored, created = store.create_or_get(state)
    assert created is False
    assert stored.approval_id == state.approval_id


# -- the lifecycle that already existed still holds ----------------------------------------------
def test_a_rejection_stays_terminal_and_cannot_be_replaced():
    svc = service()
    first = ask(svc)
    decide(svc, first, decision=ApprovalDecision.REJECTED)
    with pytest.raises(Exception):
        decide(svc, first)
    assert svc.get(first.approval_id).status is ApprovalStatus.REJECTED
    assert ask(svc).status is ApprovalStatus.REJECTED


def test_an_expired_approval_is_not_revived_by_a_retry():
    clock = {"now": NOW}
    svc = service(clock=lambda: clock["now"], ttl=timedelta(hours=1))
    first = ask(svc)
    svc.mark_expired(first.approval_id)
    clock["now"] = NOW + timedelta(days=1)
    again = ask(svc)
    assert again.approval_id == first.approval_id
    assert again.status is ApprovalStatus.EXPIRED


def test_the_single_use_claim_is_still_single_use():
    svc = service()
    first = ask(svc)
    decide(svc, first)
    svc.claim_posting(
        first.approval_id,
        operation_id="op-1",
        document_ref="PI-0001",
        service_account_id="finance-platform-service-account",
    )
    with pytest.raises(Exception):
        svc.claim_posting(
            first.approval_id,
            operation_id="op-2",
            document_ref="PI-0002",
            service_account_id="finance-platform-service-account",
        )


def test_an_unknown_approval_is_not_found():
    with pytest.raises(ApprovalNotFound):
        service().mark_expired("apr-does-not-exist")


def test_a_concurrent_write_is_still_refused():
    svc = service()
    first = ask(svc)
    stale = svc.get(first.approval_id)
    decide(svc, first)
    with pytest.raises(ConcurrentModification):
        svc.store.compare_and_set(
            first.approval_id,
            expected_version=stale.version,
            expected=frozenset({ApprovalStatus.PENDING}),
            new_status=ApprovalStatus.EXPIRED,
            changes={},
        )


def test_the_authorization_context_is_recorded_on_the_request():
    svc = service()
    state = ask(svc, policy={"approval_threshold": "5000"}, metadata={"channel": "email"})
    request = state.request
    assert request.authorization.requested_by == "client-finance-agent"
    assert request.authorization.amount == "114.00"
    assert request.authorization.required_role == "finance-approver"
    assert request.authorization.policy == {"approval_threshold": "5000"}
    assert request.context_hash == request.authorization.fingerprint()
    assert request.generation == 0
