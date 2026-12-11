from datetime import datetime, timedelta, timezone

import pytest

from finance_platform.domain.approvals import (
    ApprovalAlreadyDecided,
    ApprovalDecision,
    ApprovalExpired,
    ApprovalGate,
    ApprovalRequired,
    ApprovalStatus,
    NotAuthorizedToApprove,
    PayloadChanged,
)
from finance_platform.domain.ids import payload_hash
from finance_platform.security.context import ActorKind

PAYLOAD = {
    "doctype": "Purchase Invoice",
    "supplier": "SUP-1",
    "grand_total": "120.00",
    "items": [{"amount": "120.00"}],
}


def make_gate(clock=None):
    return ApprovalGate(clock=clock or (lambda: datetime.now(timezone.utc)))


def request(gate):
    return gate.request(
        process_id="proc-1",
        customer_id="cust-a",
        site="acme.frappe.test",
        legal_entity="ATL",
        company="Acme Trading LLC",
        subject_ref="Purchase Invoice:SUP-1:INV-1",
        payload=PAYLOAD,
        requested_by="client-finance-agent",
    )


def test_hash_is_independent_of_key_order():
    reordered = {"items": PAYLOAD["items"], "grand_total": "120.00", "supplier": "SUP-1", "doctype": PAYLOAD["doctype"]}
    assert payload_hash(PAYLOAD) == payload_hash(reordered)


def test_agent_cannot_approve():
    gate = make_gate()
    state = request(gate)
    with pytest.raises(NotAuthorizedToApprove):
        gate.decide(
            state,
            decision=ApprovalDecision.APPROVED,
            approver_id="agent-7",
            approver_kind=ActorKind.CLIENT_FINANCE_AGENT,
            payload_hash_seen=state.request.payload_hash,
        )


def test_preparer_cannot_approve_own_payload():
    gate = make_gate()
    state = request(gate)
    with pytest.raises(NotAuthorizedToApprove):
        gate.decide(
            state,
            decision=ApprovalDecision.APPROVED,
            approver_id="client-finance-agent",
            approver_kind=ActorKind.HUMAN_APPROVER,
            payload_hash_seen=state.request.payload_hash,
        )


def test_approver_must_have_seen_this_payload():
    gate = make_gate()
    state = request(gate)
    with pytest.raises(PayloadChanged):
        gate.decide(
            state,
            decision=ApprovalDecision.APPROVED,
            approver_id="youssef",
            approver_kind=ActorKind.HUMAN_APPROVER,
            payload_hash_seen="0" * 64,
        )


def test_approved_payload_can_be_submitted_and_cannot_be_decided_twice():
    gate = make_gate()
    state = request(gate)
    approved = gate.decide(
        state,
        decision=ApprovalDecision.APPROVED,
        approver_id="youssef",
        approver_kind=ActorKind.HUMAN_APPROVER,
        payload_hash_seen=state.request.payload_hash,
    )
    assert approved.status is ApprovalStatus.APPROVED
    gate.verify_for_submission(approved, PAYLOAD)
    with pytest.raises(ApprovalAlreadyDecided):
        gate.decide(
            approved,
            decision=ApprovalDecision.REJECTED,
            approver_id="someone-else",
            approver_kind=ActorKind.HUMAN_APPROVER,
            payload_hash_seen=state.request.payload_hash,
        )


def test_changing_a_material_field_invalidates_the_approval():
    gate = make_gate()
    state = request(gate)
    approved = gate.decide(
        state,
        decision=ApprovalDecision.APPROVED,
        approver_id="youssef",
        approver_kind=ActorKind.HUMAN_APPROVER,
        payload_hash_seen=state.request.payload_hash,
    )
    changed = dict(PAYLOAD)
    changed["grand_total"] = "999.00"
    with pytest.raises(PayloadChanged):
        gate.verify_for_submission(approved, changed)


def test_submission_without_approval_is_refused():
    gate = make_gate()
    state = request(gate)
    with pytest.raises(ApprovalRequired):
        gate.verify_for_submission(state, PAYLOAD)


def test_rejected_approval_cannot_be_submitted():
    gate = make_gate()
    state = request(gate)
    rejected = gate.decide(
        state,
        decision=ApprovalDecision.REJECTED,
        approver_id="youssef",
        approver_kind=ActorKind.HUMAN_APPROVER,
        payload_hash_seen=state.request.payload_hash,
    )
    with pytest.raises(ApprovalRequired):
        gate.verify_for_submission(rejected, PAYLOAD)


def test_expired_approval_cannot_be_decided():
    clock = {"now": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    gate = ApprovalGate(clock=lambda: clock["now"])
    state = gate.request(
        process_id="proc-1",
        customer_id="cust-a",
        site="acme.frappe.test",
        legal_entity="ATL",
        company="Acme Trading LLC",
        subject_ref="x",
        payload=PAYLOAD,
        requested_by="preparer",
        ttl=timedelta(hours=1),
    )
    clock["now"] = clock["now"] + timedelta(hours=2)
    with pytest.raises(ApprovalExpired):
        gate.decide(
            state,
            decision=ApprovalDecision.APPROVED,
            approver_id="youssef",
            approver_kind=ActorKind.HUMAN_APPROVER,
            payload_hash_seen=state.request.payload_hash,
        )


def test_an_approval_cannot_be_reused_for_another_process_or_customer():
    gate = make_gate()
    state = request(gate)
    approved = gate.decide(
        state,
        decision=ApprovalDecision.APPROVED,
        approver_id="youssef",
        approver_kind=ActorKind.HUMAN_APPROVER,
        payload_hash_seen=state.request.payload_hash,
    )
    for kwargs in (
        {"process_id": "proc-2"},
        {"customer_id": "cust-b"},
        {"site": "beta.frappe.test"},
        {"legal_entity": "BTL"},
    ):
        with pytest.raises(Exception):
            gate.verify_for_submission(approved, PAYLOAD, **kwargs)


def test_a_superseded_approval_cannot_be_used():
    gate = make_gate()
    state = request(gate)
    approved = gate.decide(
        state,
        decision=ApprovalDecision.APPROVED,
        approver_id="youssef",
        approver_kind=ActorKind.HUMAN_APPROVER,
        payload_hash_seen=state.request.payload_hash,
    )
    superseded = gate.supersede(approved, by_approval_id="apr-new")
    with pytest.raises(Exception):
        gate.verify_for_submission(superseded, PAYLOAD)
