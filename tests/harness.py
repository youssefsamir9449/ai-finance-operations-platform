"""Shared composition for approval-aware tests.

Every test here composes a real `ApprovalService` with an explicit test identity verifier, a real
integration gateway and the fake ERPNext Site. The verifier is the only test-only component: it
stands in for the identity provider that does not exist yet, and it is named so nobody mistakes it
for authentication.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from finance_platform.domain.approvals import (
    ApprovalDecision,
    ApprovalService,
    ApprovalState,
    InMemoryApprovalStore,
)
from finance_platform.security.authorization import AuthorizationBoundary
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.gateway import IntegrationGateway, mint_scope_for_customer
from finance_platform.security.identity import PrincipalClaims, TestIdentityVerifier
from finance_platform.domain.ids import idempotency_key

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
_UNSET = object()
ASSERTION = "test-assertion:youssef"
#: The principal that prepares work. A label in the request is not an identity, so the workflow
#: carries this assertion and the verifier is the only thing that turns it into an actor.
PREPARER_ASSERTION = "test-assertion:client-finance-agent"
#: The principal that reviews postings and reads GL entries. Reviewing is a different permission.
REVIEWER_ASSERTION = "test-assertion:risk-quality-agent"

SUBMIT_OPERATION = "erpnext.submit_document"
READ_OPERATION = "erpnext.read_document"
GL_READ_OPERATION = "erpnext.read_gl"


class PermissiveAuthorizer:
    """Test double: authorizes every operation it is asked about.

    It exists so a contract test can exercise an adapter's HTTP behaviour without composing the whole
    authorization stack. It is named for what it is, it is never composed into a deployment, and the
    enforcement itself is tested against the real authorizers in tests/security.
    """

    def __init__(self, boundary: AuthorizationBoundary = AuthorizationBoundary.CUSTOMER) -> None:
        self.boundary = boundary
        self.customer_id = "cust-a"
        self.site = "acme.frappe.test"
        self.transport_base_url = "https://erp.example.test"
        self.legal_entity = "ATL"
        self.company = "Acme Trading LLC"
        self.company_currency = "USD"
        self.credential_ref = "customers/cust-a/erpnext"

    def authorize(self, operation: str) -> None:
        return None


def agency_actor() -> "ActorContext":
    """The agency's own internal actor: internal operations, and no customer binding."""
    from finance_platform.security.context import ActorContext

    return ActorContext(
        actor_id="agency-operations-agent",
        kind=ActorKind.COMPANY_AGENT,
        granted=frozenset({Permission.INTERNAL_OPERATIONS}),
    )


def preparer_claims(
    *, customer_ids: tuple[str, ...] = ("cust-a",), legal_entities: tuple[str, ...] = ("ATL",)
) -> PrincipalClaims:
    """The client finance agent: it prepares, and it can never approve or submit."""
    return PrincipalClaims(
        principal_id="client-finance-agent",
        kind=ActorKind.CLIENT_FINANCE_AGENT,
        permissions=frozenset(
            {Permission.READ_CUSTOMER_DOCUMENTS, Permission.PREPARE_TRANSACTION}
        ),
        customer_ids=frozenset(customer_ids),
        legal_entities=frozenset(legal_entities),
        roles=frozenset({"finance-agent"}),
        authenticated_at=NOW,
        expires_at=NOW + timedelta(hours=1),
        method="test-identity",
        session_ref="session-agent",
    )


def reviewer_claims(
    *, customer_ids: tuple[str, ...] = ("cust-a",), legal_entities: tuple[str, ...] = ("ATL",)
) -> PrincipalClaims:
    """The risk & quality agent: it reviews evidence and GL, and never prepares or approves."""
    return PrincipalClaims(
        principal_id="risk-quality-agent",
        kind=ActorKind.RISK_QUALITY_AGENT,
        permissions=frozenset(
            {Permission.READ_CUSTOMER_DOCUMENTS, Permission.REVIEW_EVIDENCE}
        ),
        customer_ids=frozenset(customer_ids),
        legal_entities=frozenset(legal_entities),
        roles=frozenset({"risk-reviewer"}),
        authenticated_at=NOW,
        expires_at=NOW + timedelta(hours=1),
        method="test-identity",
        session_ref="session-reviewer",
    )


def verifier(extra: dict[str, PrincipalClaims] | None = None) -> TestIdentityVerifier:
    """A verifier that knows the three test principals the workflow carries assertions for."""
    claims_by_assertion = {
        PREPARER_ASSERTION: preparer_claims(),
        REVIEWER_ASSERTION: reviewer_claims(),
    }
    claims_by_assertion.update(extra or {})
    return TestIdentityVerifier(claims_by_assertion)


def claims(
    *,
    payload_hash_reviewed: str | None = None,
    principal_id: str = "youssef",
    kind: ActorKind = ActorKind.HUMAN_APPROVER,
    permissions: frozenset[Permission] | None = None,
    customer_ids: tuple[str, ...] = ("cust-a",),
    legal_entities: tuple[str, ...] = ("ATL",),
    roles: tuple[str, ...] = ("finance-approver",),
    approvable_doctypes: tuple[str, ...] = ("Purchase Invoice",),
    max_amount: Decimal | None = Decimal("1000000.00"),
    authenticated_at: object = _UNSET,
    expires_at: object = _UNSET,
    method: str = "test-identity",
    amount_unlimited: bool = False,
    doctypes_unlimited: bool = False,
    session_unlimited: bool = False,
) -> PrincipalClaims:
    return PrincipalClaims(
        principal_id=principal_id,
        kind=kind,
        permissions=permissions
        if permissions is not None
        else frozenset({Permission.READ_CUSTOMER_DOCUMENTS, Permission.APPROVE_TRANSACTION}),
        customer_ids=frozenset(customer_ids),
        legal_entities=frozenset(legal_entities),
        roles=frozenset(roles),
        approvable_doctypes=frozenset(approvable_doctypes),
        max_amount=max_amount,
        payload_hash_reviewed=payload_hash_reviewed,
        authenticated_at=NOW if authenticated_at is _UNSET else authenticated_at,  # type: ignore[arg-type]
        expires_at=(
            NOW + timedelta(hours=1) if expires_at is _UNSET else expires_at  # type: ignore[arg-type]
        ),
        method=method,
        session_ref="session-1",
        amount_unlimited=amount_unlimited,
        doctypes_unlimited=doctypes_unlimited,
        session_unlimited=session_unlimited,
    )


def service(
    *,
    store: InMemoryApprovalStore | None = None,
    clock: Any = None,
    ttl: timedelta | None = None,
) -> ApprovalService:
    return ApprovalService(
        store=store or InMemoryApprovalStore(),
        identity=verifier(),
        clock=clock or (lambda: NOW),
        default_ttl=ttl or timedelta(hours=72),
    )


def decide(
    approval_service: ApprovalService,
    state: ApprovalState,
    *,
    decision: ApprovalDecision = ApprovalDecision.APPROVED,
    assertion: str = ASSERTION,
    claims_: PrincipalClaims | None = None,
    payload_hash_seen: str | None = None,
    acknowledged_warnings: tuple[str, ...] = (),
    comment: str | None = None,
) -> ApprovalState:
    """Record a decision as the named principal. The verifier is installed for this call only."""
    resolved = claims_ or claims(payload_hash_reviewed=state.request.payload_hash)
    approval_service.identity = verifier({assertion: resolved})
    return approval_service.decide(
        assertion=assertion,
        approval_id=state.approval_id,
        decision=decision,
        payload_hash_seen=payload_hash_seen
        if payload_hash_seen is not None
        else state.request.payload_hash,
        acknowledged_warnings=acknowledged_warnings,
        comment=comment,
    )


def posting_gateway(
    registry: Any,
    *,
    customer_id: str = "cust-a",
    site: str = "acme.frappe.test",
    legal_entity: str = "ATL",
    process_id: str = "proc-1",
    operations: tuple[str, ...] = (READ_OPERATION, SUBMIT_OPERATION),
    service_account_id: str = "finance-platform-service-account",
) -> tuple[IntegrationGateway, Any]:
    """A gateway with a live posting scope, and the service account that holds it."""
    from finance_platform.security.context import ActorContext

    actor = ActorContext(
        actor_id=service_account_id,
        kind=ActorKind.SERVICE_ACCOUNT,
        customer_ids=frozenset({customer_id}),
        legal_entities=frozenset({legal_entity}),
    )
    gateway = IntegrationGateway(registry)
    gateway.register_scope(
        mint_scope_for_customer(
            actor,
            customer_id=customer_id,
            site=site,
            operations=operations,
            run_id=idempotency_key("posting-scope", customer_id, process_id),
        )
    )
    return gateway, actor
