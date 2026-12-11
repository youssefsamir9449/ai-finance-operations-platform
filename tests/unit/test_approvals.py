"""The approval lifecycle: one attributable authorization of one exact transaction."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from finance_platform.domain.approvals import (
    ApprovalAlreadyConsumed,
    ApprovalAlreadyDecided,
    ApprovalDecision,
    ApprovalExpired,
    ApprovalOwnershipMismatch,
    ApprovalRejected,
    ApprovalRequired,
    ApprovalService,
    ApprovalStatus,
    ConcurrentModification,
    InMemoryApprovalStore,
    NotAuthorizedToApprove,
    PayloadChanged,
)
from finance_platform.domain.canonical import ApprovalIdentity, build_snapshot, snapshot_hash
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import AuthenticationUnavailable
from tests.harness import NOW, claims, decide, service

FINANCIAL = {
    "doctype": "Purchase Invoice",
    "header": {"company": "Acme Trading LLC", "supplier": "SUP-1", "bill_no": "INV-1"},
    "items": [{"expense_account": "Expenses - ATL", "amount": "100.00"}],
    "taxes": [],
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


def requested(svc: ApprovalService | None = None, **overrides):
    svc = svc or service()
    financial = overrides.pop("financial", FINANCIAL)
    state = svc.request(
        identity=identity(**overrides),
        financial=financial,
        requested_by="client-finance-agent",
        amount=Decimal("114.00"),
    )
    return svc, state


# -- creation -----------------------------------------------------------------------------------
def test_a_request_binds_identity_snapshot_and_hash():
    svc, state = requested()
    assert state.status is ApprovalStatus.PENDING
    assert state.request.identity.customer_id == "cust-a"
    assert state.request.identity.workflow_id == "wf-1"
    assert state.request.payload_hash == snapshot_hash(
        build_snapshot(state.request.identity, FINANCIAL)
    )
    assert state.request.canonical_version


def test_an_approval_cannot_be_created_without_tenant_identity():
    svc = service()
    with pytest.raises(Exception):
        svc.request(
            identity=identity(customer_id=""),
            financial=FINANCIAL,
            requested_by="client-finance-agent",
        )


def test_identical_financials_for_two_customers_produce_different_authorizations():
    svc, one = requested()
    _, two = requested(svc, customer_id="cust-b", legal_entity="BTL", site="btl.frappe.test")
    assert one.request.payload_hash != two.request.payload_hash


def test_the_same_customer_at_a_different_site_is_a_different_authorization():
    svc, one = requested()
    _, two = requested(svc, site="other.frappe.test")
    assert one.request.payload_hash != two.request.payload_hash


def test_a_different_workflow_instance_is_a_different_authorization():
    svc, one = requested()
    _, two = requested(svc, workflow_id="wf-2")
    assert one.request.payload_hash != two.request.payload_hash


# -- decisions ----------------------------------------------------------------------------------
def test_an_authenticated_human_approval_is_recorded_with_its_context():
    svc, state = requested()
    decided = decide(svc, state)
    assert decided.status is ApprovalStatus.APPROVED
    assert decided.record is not None
    assert decided.record.approver_id == "youssef"
    assert decided.record.decision_ref
    assert decided.record.authorization["method"] == "test-identity"


def test_a_rejection_is_a_recorded_decision_not_an_absence_of_one():
    svc, state = requested()
    decided = decide(svc, state, decision=ApprovalDecision.REJECTED)
    assert decided.status is ApprovalStatus.REJECTED
    assert decided.record is not None
    assert decided.record.decision is ApprovalDecision.REJECTED


def test_a_second_decision_cannot_replace_the_first():
    svc, state = requested()
    decide(svc, state, decision=ApprovalDecision.REJECTED)
    with pytest.raises(ApprovalAlreadyDecided):
        decide(svc, state)


def test_two_concurrent_decisions_cannot_both_win():
    store = InMemoryApprovalStore()
    svc, state = requested(service(store=store))
    svc.identity = __import__(
        "finance_platform.security.identity", fromlist=["TestIdentityVerifier"]
    ).TestIdentityVerifier(
        {
            "a": claims(payload_hash_reviewed=state.request.payload_hash, principal_id="first"),
            "b": claims(payload_hash_reviewed=state.request.payload_hash, principal_id="second"),
        }
    )
    svc.decide(
        assertion="a",
        approval_id=state.approval_id,
        decision=ApprovalDecision.APPROVED,
        payload_hash_seen=state.request.payload_hash,
    )
    with pytest.raises(ApprovalAlreadyDecided):
        svc.decide(
            assertion="b",
            approval_id=state.approval_id,
            decision=ApprovalDecision.APPROVED,
            payload_hash_seen=state.request.payload_hash,
        )


# -- identity and authorization -----------------------------------------------------------------
def test_without_an_identity_provider_nothing_can_be_approved():
    svc = service()
    svc.identity = __import__(
        "finance_platform.security.identity", fromlist=["UnavailableIdentityVerifier"]
    ).UnavailableIdentityVerifier()
    _, state = requested(svc)
    with pytest.raises(AuthenticationUnavailable):
        svc.decide(
            assertion="anything",
            approval_id=state.approval_id,
            decision=ApprovalDecision.APPROVED,
            payload_hash_seen=state.request.payload_hash,
        )


def test_an_agent_cannot_approve():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash,
                kind=ActorKind.CLIENT_FINANCE_AGENT,
            ),
        )


def test_an_actor_without_the_approval_permission_cannot_approve():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash,
                permissions=frozenset({Permission.READ_CUSTOMER_DOCUMENTS}),
            ),
        )


def test_an_approver_outside_the_customer_cannot_approve():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash, customer_ids=("cust-b",)
            ),
        )


def test_an_approver_outside_the_legal_entity_cannot_approve():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash, legal_entities=("BTL",)
            ),
        )


def test_the_preparer_cannot_approve_their_own_payload():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash,
                principal_id="client-finance-agent",
            ),
        )


def test_an_approval_above_the_approvers_limit_is_refused():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash, max_amount=Decimal("50.00")
            ),
        )


def test_a_required_role_must_be_held():
    svc = service()
    state = svc.request(
        identity=identity(),
        financial=FINANCIAL,
        requested_by="client-finance-agent",
        amount=Decimal("114.00"),
        required_role="cfo",
    )
    with pytest.raises(NotAuthorizedToApprove):
        decide(svc, state)


def test_a_stale_session_cannot_authorize_a_decision():
    svc, state = requested()
    stale = claims(
        payload_hash_reviewed=state.request.payload_hash,
        authenticated_at=NOW - timedelta(hours=2),
    )
    with pytest.raises(AuthenticationUnavailable):
        decide(svc, state, claims_=stale)


def test_an_approver_who_did_not_review_this_payload_is_refused():
    svc, state = requested()
    with pytest.raises(NotAuthorizedToApprove):
        decide(svc, state, claims_=claims(payload_hash_reviewed="b" * 64))


def test_a_decision_on_a_different_payload_is_refused():
    svc, state = requested()
    with pytest.raises(PayloadChanged):
        decide(svc, state, payload_hash_seen="c" * 64)


def test_an_expired_request_cannot_be_decided():
    clock = [NOW]
    svc = service(clock=lambda: clock[0])
    _, state = requested(svc)
    clock[0] = NOW + timedelta(hours=73)
    with pytest.raises(ApprovalExpired):
        decide(
            svc,
            state,
            claims_=claims(
                payload_hash_reviewed=state.request.payload_hash,
                authenticated_at=clock[0],
                expires_at=clock[0] + timedelta(hours=1),
            ),
        )
    assert svc.get(state.approval_id).status is ApprovalStatus.EXPIRED


# -- submission authorization -------------------------------------------------------------------
def test_an_approved_authorization_passes_the_submission_check():
    svc, state = requested()
    decide(svc, state)
    checked = svc.check_for_submission(
        state.approval_id, identity=state.request.identity, financial=FINANCIAL
    )
    assert checked.status is ApprovalStatus.APPROVED


def test_a_rejected_approval_cannot_authorize_a_submission():
    svc, state = requested()
    decide(svc, state, decision=ApprovalDecision.REJECTED)
    with pytest.raises(ApprovalRejected):
        svc.check_for_submission(
            state.approval_id, identity=state.request.identity, financial=FINANCIAL
        )


def test_a_pending_approval_cannot_authorize_a_submission():
    svc, state = requested()
    with pytest.raises(ApprovalRequired):
        svc.check_for_submission(
            state.approval_id, identity=state.request.identity, financial=FINANCIAL
        )


def test_a_changed_payload_cannot_use_the_approval():
    svc, state = requested()
    decide(svc, state)
    changed = {**FINANCIAL, "totals": {**FINANCIAL["totals"], "grand_total": "999.00"}}
    with pytest.raises(PayloadChanged):
        svc.check_for_submission(
            state.approval_id, identity=state.request.identity, financial=changed
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("customer_id", "cust-b"),
        ("site", "other.frappe.test"),
        ("legal_entity", "BTL"),
        ("company", "Acme Foods LLC"),
        ("process_id", "proc-2"),
        ("workflow_id", "wf-2"),
        ("subject_ref", "SUP-1:INV-9"),
    ],
)
def test_an_approval_cannot_cross_its_own_identity(field, value):
    svc, state = requested()
    decide(svc, state)
    with pytest.raises(ApprovalOwnershipMismatch):
        svc.check_for_submission(
            state.approval_id,
            identity=identity(**{field: value}),
            financial=FINANCIAL,
        )


def test_a_superseded_approval_cannot_authorize_a_submission():
    svc, state = requested()
    decide(svc, state)
    svc.supersede(state.approval_id, by_approval_id="apr-new")
    with pytest.raises(ApprovalRequired):
        svc.check_for_submission(
            state.approval_id, identity=state.request.identity, financial=FINANCIAL
        )


# -- consumption --------------------------------------------------------------------------------
def test_an_approval_is_claimed_once_for_one_operation():
    svc, state = requested()
    decide(svc, state)
    svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    with pytest.raises(ApprovalAlreadyConsumed):
        svc.claim_posting(
            state.approval_id, operation_id="op-2", document_ref="PI-1", service_account_id="svc"
        )


def test_the_same_operation_may_reclaim_its_own_claim():
    svc, state = requested()
    decide(svc, state)
    first = svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    again = svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    assert first.status is ApprovalStatus.POSTING_CLAIMED
    assert again.claim is not None and again.claim.operation_id == "op-1"


def test_one_claim_cannot_be_pointed_at_a_different_document():
    svc, state = requested()
    decide(svc, state)
    svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    with pytest.raises(ApprovalAlreadyConsumed):
        svc.claim_posting(
            state.approval_id, operation_id="op-1", document_ref="PI-2", service_account_id="svc"
        )


def test_a_claimed_approval_passes_the_check_only_for_its_own_operation():
    svc, state = requested()
    decide(svc, state)
    svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    assert (
        svc.check_for_submission(
            state.approval_id,
            identity=state.request.identity,
            financial=FINANCIAL,
            operation_id="op-1",
        ).status
        is ApprovalStatus.POSTING_CLAIMED
    )
    with pytest.raises(ApprovalAlreadyConsumed):
        svc.check_for_submission(
            state.approval_id,
            identity=state.request.identity,
            financial=FINANCIAL,
            operation_id="op-2",
        )


def test_finalizing_records_what_the_posting_established():
    svc, state = requested()
    decide(svc, state)
    svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    posted = svc.finalize(
        state.approval_id, operation_id="op-1", status=ApprovalStatus.POSTED, detail="submitted"
    )
    assert posted.status is ApprovalStatus.POSTED
    with pytest.raises(Exception):
        svc.finalize(
            state.approval_id, operation_id="op-2", status=ApprovalStatus.POSTED, detail="x"
        )


def test_an_unknown_outcome_is_its_own_state():
    svc, state = requested()
    decide(svc, state)
    svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    unknown = svc.finalize(
        state.approval_id,
        operation_id="op-1",
        status=ApprovalStatus.OUTCOME_UNKNOWN,
        detail="read-back failed",
    )
    assert unknown.status is ApprovalStatus.OUTCOME_UNKNOWN


def test_a_stale_version_cannot_write():
    store = InMemoryApprovalStore()
    svc, state = requested(service(store=store))
    decide(svc, state)
    stale = store.get(state.approval_id)
    assert stale is not None
    # A second writer advances the record, so the stale version can no longer write.
    svc.claim_posting(
        state.approval_id, operation_id="op-1", document_ref="PI-1", service_account_id="svc"
    )
    with pytest.raises(ConcurrentModification):
        store.compare_and_set(
            state.approval_id,
            expected_version=stale.version,
            expected=frozenset({ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={},
        )


def test_the_in_memory_store_is_not_durable():
    assert InMemoryApprovalStore.durable is False
    assert isinstance(service().store, InMemoryApprovalStore)


# -- incomplete claims are not unlimited authority ------------------------------------------------
def test_claims_without_an_authentication_time_are_refused():
    svc, state = requested()
    incomplete = claims(payload_hash_reviewed=state.request.payload_hash, authenticated_at=None)
    with pytest.raises(AuthenticationUnavailable):
        decide(svc, state, claims_=incomplete)


def test_claims_without_a_session_expiry_are_refused_unless_declared_unlimited():
    svc, state = requested()
    no_expiry = claims(payload_hash_reviewed=state.request.payload_hash, expires_at=None)
    with pytest.raises(AuthenticationUnavailable):
        decide(svc, state, claims_=no_expiry)

    unlimited = claims(
        payload_hash_reviewed=state.request.payload_hash,
        expires_at=None,
        session_unlimited=True,
    )
    decided = decide(svc, state, claims_=unlimited)
    assert decided.record.authorization["session_limit"] == "unlimited"


def test_an_empty_approvable_doctype_set_is_not_any_doctype():
    svc, state = requested()
    empty = claims(payload_hash_reviewed=state.request.payload_hash, approvable_doctypes=())
    with pytest.raises(NotAuthorizedToApprove):
        decide(svc, state, claims_=empty)


def test_an_unlimited_doctype_set_must_be_declared_and_is_recorded():
    svc, state = requested()
    unlimited = claims(
        payload_hash_reviewed=state.request.payload_hash,
        approvable_doctypes=(),
        doctypes_unlimited=True,
    )
    decided = decide(svc, state, claims_=unlimited)
    assert decided.record.authorization["doctypes"] == "unlimited"


def test_a_missing_amount_limit_is_not_an_unlimited_amount():
    svc, state = requested()
    no_limit = claims(payload_hash_reviewed=state.request.payload_hash, max_amount=None)
    with pytest.raises(NotAuthorizedToApprove):
        decide(svc, state, claims_=no_limit)


def test_an_unlimited_amount_must_be_declared_and_is_recorded():
    svc, state = requested()
    unlimited = claims(
        payload_hash_reviewed=state.request.payload_hash,
        max_amount=None,
        amount_unlimited=True,
    )
    decided = decide(svc, state, claims_=unlimited)
    assert decided.record.authorization["amount_limit"] == "unlimited"


def test_a_configured_limit_is_recorded_in_the_decision():
    svc, state = requested()
    decided = decide(
        svc,
        state,
        claims_=claims(payload_hash_reviewed=state.request.payload_hash, max_amount=Decimal("500.00")),
    )
    assert decided.record.authorization["amount_limit"] == "500.00"
