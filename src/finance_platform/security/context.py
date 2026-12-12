"""The authorization context every operation carries.

Least privilege is the default: a role grants only what its job needs, and an explicit grant can add
only what that role kind is allowed to hold. A grant can never widen customer scope and can never
bypass separation of duties.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ActorKind(str, Enum):
    HUMAN_APPROVER = "human_approver"
    CLIENT_FINANCE_AGENT = "client_finance_agent"
    RISK_QUALITY_AGENT = "risk_quality_agent"
    COMPANY_AGENT = "company_agent"
    SERVICE_ACCOUNT = "service_account"


class Permission(str, Enum):
    READ_CUSTOMER_DOCUMENTS = "read_customer_documents"
    PREPARE_TRANSACTION = "prepare_transaction"
    SUBMIT_TO_ERPNEXT = "submit_to_erpnext"
    APPROVE_TRANSACTION = "approve_transaction"
    CORRECT_EXTRACTION = "correct_extraction"
    REVIEW_EVIDENCE = "review_evidence"
    CUSTOMER_ADMINISTRATION = "customer_administration"
    INTERNAL_OPERATIONS = "internal_operations"


#: Baseline permissions per role kind. Deliberately small.
#:
#: * a client finance agent prepares and never approves or submits;
#: * a human approver approves and does not prepare or submit its own work;
#: * a service account submits through the gateway and never approves;
#: * a risk & quality agent reviews and never prepares or submits;
#: * a company agent holds no customer-facing permission by default.
ROLE_PERMISSIONS: dict[ActorKind, frozenset[Permission]] = {
    ActorKind.HUMAN_APPROVER: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.APPROVE_TRANSACTION,
        }
    ),
    ActorKind.CLIENT_FINANCE_AGENT: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.PREPARE_TRANSACTION,
        }
    ),
    ActorKind.RISK_QUALITY_AGENT: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.REVIEW_EVIDENCE,
        }
    ),
    ActorKind.COMPANY_AGENT: frozenset(),
    ActorKind.SERVICE_ACCOUNT: frozenset(
        {
            Permission.READ_CUSTOMER_DOCUMENTS,
            Permission.SUBMIT_TO_ERPNEXT,
        }
    ),
}

#: What an explicit grant may add, per role kind. Anything else is refused at construction.
GRANTABLE: dict[ActorKind, frozenset[Permission]] = {
    ActorKind.HUMAN_APPROVER: frozenset(
        {Permission.REVIEW_EVIDENCE, Permission.CUSTOMER_ADMINISTRATION, Permission.CORRECT_EXTRACTION}
    ),
    ActorKind.CLIENT_FINANCE_AGENT: frozenset(),
    ActorKind.RISK_QUALITY_AGENT: frozenset(),
    ActorKind.COMPANY_AGENT: frozenset(
        {Permission.INTERNAL_OPERATIONS, Permission.READ_CUSTOMER_DOCUMENTS}
    ),
    ActorKind.SERVICE_ACCOUNT: frozenset(),
}

#: Permissions that also require the legal entity to be inside the actor's assigned set.
_ENTITY_SCOPED: frozenset[Permission] = frozenset(
    {
        Permission.READ_CUSTOMER_DOCUMENTS,
        Permission.PREPARE_TRANSACTION,
        Permission.SUBMIT_TO_ERPNEXT,
    }
)


class AuthorizationError(PermissionError):
    """The actor may not perform this operation."""


class CrossCustomerAccess(AuthorizationError):
    """The actor is not bound to the customer this operation targets."""


class InvalidGrant(AuthorizationError):
    """An explicit grant asked for a permission this role kind may never hold."""


@dataclass(frozen=True)
class ActorContext:
    actor_id: str
    kind: ActorKind
    customer_ids: frozenset[str] = frozenset()
    legal_entities: frozenset[str] = frozenset()
    granted: frozenset[Permission] = frozenset()
    attributes: dict[str, str] = field(default_factory=dict[str, str])

    def __post_init__(self) -> None:
        disallowed = self.granted - GRANTABLE[self.kind]
        if disallowed:
            raise InvalidGrant(
                f"{self.kind.value} cannot be granted "
                + ", ".join(sorted(p.value for p in disallowed))
            )

    @property
    def permissions(self) -> frozenset[Permission]:
        """Baseline for the role plus grants that role is allowed to hold."""
        return ROLE_PERMISSIONS[self.kind] | self.granted

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions


def authorize(
    actor: ActorContext,
    permission: Permission,
    *,
    customer_id: str | None = None,
    legal_entity: str | None = None,
) -> None:
    """Raise unless the actor may perform `permission` in this scope."""
    if permission not in actor.permissions:
        raise AuthorizationError(
            f"actor {actor.actor_id} ({actor.kind.value}) lacks {permission.value}"
        )
    if customer_id is not None:
        if customer_id not in actor.customer_ids:
            raise CrossCustomerAccess(
                f"actor {actor.actor_id} is not bound to customer {customer_id}"
            )
        if (
            legal_entity is not None
            and permission in _ENTITY_SCOPED
            and legal_entity not in actor.legal_entities
        ):
            raise AuthorizationError(
                f"actor {actor.actor_id} is not authorised for legal entity {legal_entity}"
            )


@dataclass(frozen=True)
class ToolScope:
    """The scope handed to an agent run. It cannot be widened by the agent.

    ``actor_kind`` is recorded so a caller cannot present a different ActorContext under the same
    actor id and inherit this scope's authority.
    """

    run_id: str
    actor_id: str
    customer_id: str
    site: str
    legal_entities: frozenset[str]
    allowed_operations: frozenset[str]
    actor_kind: ActorKind | None = None

    def permits(self, operation: str) -> bool:
        return operation in self.allowed_operations


def build_tool_scope(
    actor: ActorContext,
    *,
    run_id: str,
    customer_id: str,
    site: str,
    operations: tuple[str, ...],
) -> ToolScope:
    """Authorize the actor for this customer and mint a per-run scope."""
    authorize(actor, Permission.READ_CUSTOMER_DOCUMENTS, customer_id=customer_id)
    if not site:
        raise AuthorizationError("a tool scope requires an explicit ERPNext Site")
    # Every requested operation is checked against the actor-operation policy here, so a scope can
    # never contain an operation this actor kind may not hold.
    from finance_platform.security.policy import authorize_operation

    for operation in operations:
        authorize_operation(actor, operation, customer_id=customer_id)
    return ToolScope(
        run_id=run_id,
        actor_id=actor.actor_id,
        customer_id=customer_id,
        site=site,
        legal_entities=actor.legal_entities,
        allowed_operations=frozenset(operations),
        actor_kind=actor.kind,
    )
