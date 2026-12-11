"""One actor-operation policy.

A scope is a request, not an authorization. Before this module existed, minting a scope required only
READ_CUSTOMER_DOCUMENTS and accepted whatever operation list the caller supplied, so a Client Finance
Agent could be handed `erpnext.submit_document`. The mapping below is the single place that decides
which operations an actor kind may ever hold, and it is enforced twice: when a scope is minted, and
again on every gateway request.
"""

from __future__ import annotations

from finance_platform.security.context import (
    GRANTABLE,
    ROLE_PERMISSIONS,
    ActorContext,
    ActorKind,
    AuthorizationError,
    Permission,
    authorize,
)

#: Every integration operation the platform can perform, and the permission it requires.
OPERATIONS: dict[str, Permission] = {
    # ERPNext
    "erpnext.read_document": Permission.READ_CUSTOMER_DOCUMENTS,
    "erpnext.create_draft": Permission.PREPARE_TRANSACTION,
    "erpnext.submit_document": Permission.SUBMIT_TO_ERPNEXT,
    "erpnext.read_gl": Permission.REVIEW_EVIDENCE,
    # Euron
    "euron.start_agent_run": Permission.PREPARE_TRANSACTION,
    # Agency-internal operations never touch customer financial data. They are the agency's own CRM
    # and ERPNext records, so they require internal operations and never a customer scope.
    "agency.internal_operation": Permission.INTERNAL_OPERATIONS,
    "crm.read_record": Permission.INTERNAL_OPERATIONS,
    "crm.write_record": Permission.INTERNAL_OPERATIONS,
    "agency_erpnext.read_document": Permission.INTERNAL_OPERATIONS,
    "agency_erpnext.create_draft": Permission.INTERNAL_OPERATIONS,
    # Approval and evidence
    "approval.record_decision": Permission.APPROVE_TRANSACTION,
    #: Requesting the approval envelope is the preparer's act, not an approver's.
    "approval.request": Permission.PREPARE_TRANSACTION,
    "evidence.read": Permission.REVIEW_EVIDENCE,
    #: Reading the customer's own document or evidence object needs the same permission as reading a
    #: customer document; the stricter `evidence.read` is for the review chain.
    "evidence.read_document": Permission.READ_CUSTOMER_DOCUMENTS,
}

#: Operations that act on a customer's systems. They always require a customer scope.
CUSTOMER_OPERATIONS: frozenset[str] = frozenset(
    {
        "erpnext.read_document",
        "erpnext.create_draft",
        "erpnext.submit_document",
        "erpnext.read_gl",
        "euron.start_agent_run",
        "approval.request",
        "evidence.read_document",
    }
)


class UnknownOperation(AuthorizationError):
    """The operation is not part of the platform's vocabulary, so nothing may perform it."""


class OperationNotPermitted(AuthorizationError):
    """This actor kind may never hold this operation, whatever its scope says."""


def permission_for(operation: str) -> Permission:
    try:
        return OPERATIONS[operation]
    except KeyError as exc:
        raise UnknownOperation(f"{operation!r} is not a platform operation") from exc


def kind_may_hold(kind: ActorKind, permission: Permission) -> bool:
    """Whether this actor kind can hold the permission at all, by baseline or by explicit grant."""
    return permission in (ROLE_PERMISSIONS[kind] | GRANTABLE[kind])


def authorize_operation(
    actor: ActorContext,
    operation: str,
    *,
    customer_id: str | None = None,
    legal_entity: str | None = None,
) -> Permission:
    """Authorize one operation for this actor, in this scope. Raises on any doubt."""
    permission = permission_for(operation)
    if not kind_may_hold(actor.kind, permission):
        raise OperationNotPermitted(
            f"{actor.kind.value} may never hold {operation} ({permission.value})"
        )
    if operation in CUSTOMER_OPERATIONS and not customer_id:
        raise OperationNotPermitted(f"{operation} requires an explicit customer scope")
    if operation not in CUSTOMER_OPERATIONS and customer_id:
        raise OperationNotPermitted(f"{operation} is not a customer operation")
    authorize(actor, permission, customer_id=customer_id, legal_entity=legal_entity)
    return permission


__all__ = [
    "CUSTOMER_OPERATIONS",
    "OPERATIONS",
    "OperationNotPermitted",
    "UnknownOperation",
    "authorize_operation",
    "kind_may_hold",
    "permission_for",
]
