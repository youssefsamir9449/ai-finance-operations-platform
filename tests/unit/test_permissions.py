"""Least privilege per role, and the ceiling on what a grant may add."""

import pytest

from finance_platform.security.context import (
    ActorContext,
    ActorKind,
    AuthorizationError,
    CrossCustomerAccess,
    InvalidGrant,
    Permission,
    authorize,
)


def actor(kind: ActorKind, **kw) -> ActorContext:
    base = dict(
        actor_id=f"{kind.value}-1",
        kind=kind,
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
    )
    base.update(kw)
    return ActorContext(**base)


def test_client_finance_agent_prepares_and_cannot_approve_or_submit():
    a = actor(ActorKind.CLIENT_FINANCE_AGENT)
    authorize(a, Permission.PREPARE_TRANSACTION, customer_id="cust-a", legal_entity="ATL")
    for denied in (Permission.APPROVE_TRANSACTION, Permission.SUBMIT_TO_ERPNEXT):
        with pytest.raises(AuthorizationError):
            authorize(a, denied, customer_id="cust-a")


def test_human_approver_approves_and_does_not_prepare_or_submit():
    a = actor(ActorKind.HUMAN_APPROVER)
    authorize(a, Permission.APPROVE_TRANSACTION, customer_id="cust-a")
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.PREPARE_TRANSACTION, customer_id="cust-a", legal_entity="ATL")
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.SUBMIT_TO_ERPNEXT, customer_id="cust-a")
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.CUSTOMER_ADMINISTRATION, customer_id="cust-a")


def test_human_approver_review_only_when_granted():
    a = actor(ActorKind.HUMAN_APPROVER)
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.REVIEW_EVIDENCE, customer_id="cust-a")
    granted = actor(
        ActorKind.HUMAN_APPROVER, granted=frozenset({Permission.REVIEW_EVIDENCE})
    )
    authorize(granted, Permission.REVIEW_EVIDENCE, customer_id="cust-a")


def test_service_account_submits_and_never_approves():
    a = actor(ActorKind.SERVICE_ACCOUNT)
    authorize(a, Permission.SUBMIT_TO_ERPNEXT, customer_id="cust-a", legal_entity="ATL")
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.APPROVE_TRANSACTION, customer_id="cust-a")


def test_risk_quality_reviews_and_never_prepares_or_submits():
    a = actor(ActorKind.RISK_QUALITY_AGENT)
    authorize(a, Permission.REVIEW_EVIDENCE, customer_id="cust-a")
    for denied in (Permission.PREPARE_TRANSACTION, Permission.SUBMIT_TO_ERPNEXT):
        with pytest.raises(AuthorizationError):
            authorize(a, denied, customer_id="cust-a")


def test_company_agent_holds_nothing_by_default_and_needs_an_explicit_grant():
    a = actor(ActorKind.COMPANY_AGENT)
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.READ_CUSTOMER_DOCUMENTS, customer_id="cust-a")
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.APPROVE_TRANSACTION, customer_id="cust-a")

    granted = actor(
        ActorKind.COMPANY_AGENT, granted=frozenset({Permission.READ_CUSTOMER_DOCUMENTS})
    )
    authorize(granted, Permission.READ_CUSTOMER_DOCUMENTS, customer_id="cust-a", legal_entity="ATL")


def test_a_grant_cannot_hand_out_a_permission_the_role_may_never_hold():
    for kind in ActorKind:
        with pytest.raises(InvalidGrant):
            ActorContext(
                actor_id="x",
                kind=kind,
                customer_ids=frozenset({"cust-a"}),
                granted=frozenset({Permission.APPROVE_TRANSACTION})
                if kind is not ActorKind.HUMAN_APPROVER
                else frozenset({Permission.SUBMIT_TO_ERPNEXT}),
            )


def test_a_grant_cannot_bypass_customer_scope():
    a = actor(ActorKind.COMPANY_AGENT, granted=frozenset({Permission.READ_CUSTOMER_DOCUMENTS}))
    with pytest.raises(CrossCustomerAccess):
        authorize(a, Permission.READ_CUSTOMER_DOCUMENTS, customer_id="cust-b")


def test_a_grant_cannot_bypass_legal_entity_scope():
    a = actor(ActorKind.CLIENT_FINANCE_AGENT)
    with pytest.raises(AuthorizationError):
        authorize(a, Permission.PREPARE_TRANSACTION, customer_id="cust-a", legal_entity="AFL")
