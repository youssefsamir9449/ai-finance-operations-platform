"""Financial approvals: single-use authorizations of one exact transaction.

An approval is not a reusable permission token and a hash is not an authorization credential. It is
one attributable authorization of one exact financial transaction, for one customer, one process,
one Site, one legal entity and one immutable payload. This module owns that lifecycle:

    PENDING -> APPROVED -> POSTING_CLAIMED -> POSTED | OUTCOME_UNKNOWN | FAILED
    PENDING -> REJECTED
    PENDING | APPROVED -> EXPIRED | SUPERSEDED

Every transition is a compare-and-set on a versioned record, so two activities cannot consume one
approval for different operations. Identity comes from a trusted verifier, never from a signal.
Submission revalidates the whole envelope at the moment it happens: ownership, tenant, process,
document identity, canonical payload, lifecycle state, human authority and consumption.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Callable, Mapping, Protocol, cast

from finance_platform.domain.canonical import (
    CANONICAL_VERSION,
    ApprovalIdentity,
    build_snapshot,
    snapshot_hash,
)
from finance_platform.domain.ids import payload_hash, utcnow
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import (
    AuthenticationUnavailable,
    IdentityVerifier,
    PrincipalClaims,
    UnavailableIdentityVerifier,
)


# -- errors -------------------------------------------------------------------------------------
class ApprovalError(Exception):
    """Base class for approval failures."""


class ApprovalNotFound(ApprovalError):
    pass


class ApprovalAlreadyDecided(ApprovalError):
    pass


class ApprovalExpired(ApprovalError):
    pass


class PayloadChanged(ApprovalError):
    """The payload no longer matches what was approved."""


class ApprovalRequired(ApprovalError):
    """A submission was attempted without a satisfied approval."""


class NotAuthorizedToApprove(ApprovalError):
    pass


class ApprovalOwnershipMismatch(ApprovalError):
    """The approval belongs to a different customer, process, Site, entity or document."""


class ApprovalAlreadyConsumed(ApprovalError):
    """The approval has already authorized a different posting operation."""


class ConcurrentModification(ApprovalError):
    """Another writer changed the record between the read and the write."""


class InvalidTransition(ApprovalError):
    pass


class ApprovalStoreUnavailable(ApprovalError):
    """The durable approval record could not be read or written, so nothing may be authorized.

    Distinct from "no approval": a store that cannot answer must stop the posting, not report that
    there was nothing to find.
    """


class InvalidApproval(ApprovalError):
    pass


class ApprovalRejected(ApprovalError):
    """The approval exists and carries a rejection."""


class ApprovalContextConflict(ApprovalError):
    """A retry for the same transaction carried a different authorization context.

    The transaction is the same, but who asked, for how much, under which role and policy is not.
    Reusing the earlier approval would let a new request inherit an authorization that was granted
    for something else, so the conflict is explicit and a new generation has to be asked for.
    """


@dataclass(frozen=True)
class AuthorizationContext:
    """The immutable request-side facts that make an authorization what it is.

    Separate from the logical transaction identity: two requests can describe the same transaction
    while asking for different authorization, and that difference must not be swallowed.
    """

    requested_by: str
    amount: str
    required_role: str | None = None
    policy: Mapping[str, Any] = field(default_factory=dict[str, Any])
    metadata: Mapping[str, Any] = field(default_factory=dict[str, Any])

    def as_mapping(self) -> dict[str, Any]:
        return {
            "requested_by": self.requested_by,
            "amount": self.amount,
            "required_role": self.required_role or "",
            "policy": dict(self.policy),
            "metadata": dict(self.metadata),
        }

    def fingerprint(self) -> str:
        return payload_hash(self.as_mapping())

    def differs_from(self, other: "AuthorizationContext") -> tuple[str, ...]:
        mine = self.as_mapping()
        theirs = other.as_mapping()
        return tuple(sorted(key for key in mine if mine[key] != theirs.get(key)))


# -- lifecycle ----------------------------------------------------------------------------------
class ApprovalDecision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"
    POSTING_CLAIMED = "posting_claimed"
    POSTED = "posted"
    OUTCOME_UNKNOWN = "outcome_unknown"
    FAILED = "failed"


_TRANSITIONS: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
    ApprovalStatus.PENDING: frozenset(
        {
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
            ApprovalStatus.EXPIRED,
            ApprovalStatus.SUPERSEDED,
        }
    ),
    ApprovalStatus.APPROVED: frozenset(
        {ApprovalStatus.POSTING_CLAIMED, ApprovalStatus.EXPIRED, ApprovalStatus.SUPERSEDED}
    ),
    ApprovalStatus.POSTING_CLAIMED: frozenset(
        {
            ApprovalStatus.POSTING_CLAIMED,  # the same operation, re-claimed for a retry
            ApprovalStatus.POSTED,
            ApprovalStatus.OUTCOME_UNKNOWN,
            ApprovalStatus.FAILED,
        }
    ),
    ApprovalStatus.OUTCOME_UNKNOWN: frozenset(
        {ApprovalStatus.POSTED, ApprovalStatus.FAILED, ApprovalStatus.POSTING_CLAIMED}
    ),
    ApprovalStatus.FAILED: frozenset({ApprovalStatus.POSTING_CLAIMED}),
    ApprovalStatus.POSTED: frozenset(),
    ApprovalStatus.REJECTED: frozenset(),
    ApprovalStatus.EXPIRED: frozenset(),
    ApprovalStatus.SUPERSEDED: frozenset(),
}

def is_legal_transition(current: ApprovalStatus, new_status: ApprovalStatus) -> bool:
    """Whether the lifecycle allows this move. The stores and the service share one answer."""
    return new_status in _TRANSITIONS[current]


#: Statuses in which an approval may authorize a submission attempt.
SUBMITTABLE: frozenset[ApprovalStatus] = frozenset(
    {ApprovalStatus.APPROVED, ApprovalStatus.POSTING_CLAIMED, ApprovalStatus.OUTCOME_UNKNOWN}
)


# -- records ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ApprovalRequest:
    """The immutable authorization envelope. Nothing here may change after creation."""

    approval_id: str
    identity: ApprovalIdentity
    payload_hash: str
    snapshot: Mapping[str, Any]
    canonical_version: str
    amount: str
    requested_by: str
    required_role: str | None
    policy: Mapping[str, Any]
    created_at: datetime
    expires_at: datetime
    #: The authorization request context, and its fingerprint, compared on every retry.
    authorization: AuthorizationContext = field(
        default_factory=lambda: AuthorizationContext(requested_by="", amount="0")
    )
    context_hash: str = ""
    #: 0 for the first approval of a logical transaction; raised only deliberately.
    generation: int = 0

    @property
    def customer_id(self) -> str:
        return self.identity.customer_id

    @property
    def process_id(self) -> str:
        return self.identity.process_id

    @property
    def site(self) -> str:
        return self.identity.site

    @property
    def legal_entity(self) -> str:
        return self.identity.legal_entity


@dataclass(frozen=True)
class ApprovalRecord:
    """The immutable human decision, with the authorization context that allowed it."""

    approval_id: str
    decision: ApprovalDecision
    approver_id: str
    approver_kind: ActorKind
    decided_at: datetime
    payload_hash_seen: str
    acknowledged_warnings: tuple[str, ...] = ()
    comment: str | None = None
    authorization: Mapping[str, str] = field(default_factory=dict[str, str])
    decision_ref: str = ""


@dataclass(frozen=True)
class PostingClaim:
    """Who claimed this approval for which posting operation."""

    operation_id: str
    document_ref: str
    claimed_by: str
    claimed_at: datetime


@dataclass(frozen=True)
class ApprovalState:
    request: ApprovalRequest
    status: ApprovalStatus
    record: ApprovalRecord | None = None
    claim: PostingClaim | None = None
    superseded_by: str | None = None
    detail: str = ""
    version: int = 0

    @property
    def approval_id(self) -> str:
        return self.request.approval_id

    @property
    def satisfied(self) -> bool:
        return self.status is ApprovalStatus.APPROVED


@dataclass(frozen=True)
class ApprovalCheck:
    """What the workflow is allowed to know about an approval. Not an authorization to submit."""

    approval_id: str
    status: str
    decision: str | None
    payload_hash: str
    detail: str = ""

    @property
    def approved(self) -> bool:
        return self.status == ApprovalStatus.APPROVED.value and self.decision == "approved"

    @property
    def rejected(self) -> bool:
        return self.status == ApprovalStatus.REJECTED.value or self.decision == "rejected"


# -- store --------------------------------------------------------------------------------------
class ApprovalStore(Protocol):
    """Authoritative approval persistence.

    ``compare_and_set`` is the only way to change a record: it refuses a write whose expected
    version or status no longer holds, which is what stops two concurrent posting attempts from
    consuming the same approval.
    """

    def create(self, state: ApprovalState) -> ApprovalState: ...

    def create_or_get(self, state: ApprovalState) -> tuple[ApprovalState, bool]: ...

    def get(self, approval_id: str) -> ApprovalState | None: ...

    def compare_and_set(
        self,
        approval_id: str,
        *,
        expected_version: int,
        expected: frozenset[ApprovalStatus],
        new_status: ApprovalStatus,
        changes: Mapping[str, Any],
    ) -> ApprovalState: ...


class InMemoryApprovalStore:
    """Local and test store only.

    It is process-local, loses everything on restart and offers no durability, backup, replication or
    cross-process coordination. It is **not** production-safe: production composition refuses to
    enable posting on it (see ``temporal/worker.py``), and a Postgres implementation with row-level
    security is a separate, outstanding piece of work.
    """

    durable = False

    def __init__(self) -> None:
        self._states: dict[str, ApprovalState] = {}
        self._lock = threading.Lock()

    def create(self, state: ApprovalState) -> ApprovalState:
        with self._lock:
            if state.approval_id in self._states:
                raise InvalidApproval(f"approval {state.approval_id} already exists")
            self._states[state.approval_id] = state
            return state

    def create_or_get(self, state: ApprovalState) -> tuple[ApprovalState, bool]:
        """Atomically create the approval, or return the one that already exists.

        Within this process the lock is the atomicity. A durable store must implement the same
        create-or-get on a uniqueness constraint over the approval id; until it exists, Gate A12
        stays open.
        """
        with self._lock:
            existing = self._states.get(state.approval_id)
            if existing is not None:
                return existing, False
            self._states[state.approval_id] = state
            return state, True

    def get(self, approval_id: str) -> ApprovalState | None:
        with self._lock:
            return self._states.get(approval_id)

    def compare_and_set(
        self,
        approval_id: str,
        *,
        expected_version: int,
        expected: frozenset[ApprovalStatus],
        new_status: ApprovalStatus,
        changes: Mapping[str, Any],
    ) -> ApprovalState:
        with self._lock:
            current = self._states.get(approval_id)
            if current is None:
                raise ApprovalNotFound(f"no approval {approval_id}")
            if current.version != expected_version or current.status not in expected:
                raise ConcurrentModification(
                    f"approval {approval_id} changed: expected {sorted(s.value for s in expected)} "
                    f"at version {expected_version}, found {current.status.value} at "
                    f"version {current.version}"
                )
            if not is_legal_transition(current.status, new_status):
                raise InvalidTransition(
                    f"{current.status.value} -> {new_status.value} is not a legal transition"
                )
            updated = replace(
                current, status=new_status, version=current.version + 1, **dict(changes)
            )
            self._states[approval_id] = updated
            return updated


# -- service ------------------------------------------------------------------------------------
@dataclass
class ApprovalService:
    """Creates approvals, records authenticated decisions and authorizes submission."""

    store: ApprovalStore = field(default_factory=InMemoryApprovalStore)
    identity: IdentityVerifier = field(default_factory=UnavailableIdentityVerifier)
    clock: Callable[[], datetime] = utcnow
    default_ttl: timedelta = timedelta(hours=72)
    max_session_age: timedelta = timedelta(minutes=30)

    # -- creation ---------------------------------------------------------
    def request(
        self,
        *,
        identity: ApprovalIdentity,
        financial: Mapping[str, Any],
        requested_by: str,
        amount: Any | None = None,
        required_role: str | None = None,
        policy: Mapping[str, Any] | None = None,
        ttl: timedelta | None = None,
        generation: int = 0,
        metadata: Mapping[str, Any] | None = None,
    ) -> ApprovalState:
        """Create the approval for one logical transaction, or return the one that already covers it.

        Logical transaction identity decides *which* approval this is. The authorization context
        decides *what it authorizes*, and a retry that changes it is a conflict rather than a
        reason to hand back the earlier approval: the same transaction must not quietly inherit a
        decision taken for a different preparer, amount, role or policy.
        """
        self._require_identity(identity)
        if not requested_by:
            raise InvalidApproval("an approval requires a named preparer")
        if generation < 0:
            raise InvalidApproval("an approval generation cannot be negative")
        snapshot = build_snapshot(identity, financial)
        now = self.clock()
        payload_hash_value = snapshot_hash(snapshot)
        context = AuthorizationContext(
            requested_by=requested_by,
            amount=_money(amount if amount is not None else _grand_total(financial)),
            required_role=required_role,
            policy=dict(policy or {}),
            metadata=dict(metadata or {}),
        )
        # A retry of the same logical request must return the same approval, not mint a second one.
        base_id = "apr-" + payload_hash(
            {"identity": identity.as_mapping(), "payload_hash": payload_hash_value}
        )[:32]
        approval_id = base_id if generation == 0 else f"{base_id}-g{generation}"

        existing = self.store.get(approval_id)
        if existing is not None:
            self._require_same_context(existing, context, payload_hash_value)
            return existing

        request = ApprovalRequest(
            approval_id=approval_id,
            identity=identity,
            payload_hash=payload_hash_value,
            snapshot=snapshot,
            canonical_version=CANONICAL_VERSION,
            amount=context.amount,
            requested_by=context.requested_by,
            required_role=context.required_role,
            policy=dict(context.policy),
            created_at=now,
            expires_at=now + (ttl or self.default_ttl),
            authorization=context,
            context_hash=context.fingerprint(),
            generation=generation,
        )
        if generation:
            self._supersede_earlier_generations(base_id, generation, by_approval_id=approval_id)
        # Creation is atomic: two concurrent requests for the same logical approval cannot both win.
        stored, created = self.store.create_or_get(
            ApprovalState(request=request, status=ApprovalStatus.PENDING)
        )
        if not created:
            self._require_same_context(stored, context, payload_hash_value)
        return stored

    def _require_same_context(
        self,
        existing: ApprovalState,
        context: AuthorizationContext,
        payload_hash_value: str,
    ) -> None:
        """Refuse a retry whose authorization context is not the one that was created."""
        found = existing.request
        mismatched: list[str] = []
        if found.payload_hash != payload_hash_value:
            mismatched.append("payload_hash")
        if found.canonical_version != CANONICAL_VERSION:
            mismatched.append("canonical_version")
        if found.context_hash != context.fingerprint():
            stored = found.authorization
            mismatched.extend(stored.differs_from(context) or ("authorization_context",))
        if mismatched:
            raise ApprovalContextConflict(
                f"approval {found.approval_id} already exists for this transaction with a "
                "different authorization context: "
                + ", ".join(sorted(set(mismatched)))
                + "; a new generation must be requested deliberately"
            )

    def _supersede_earlier_generations(
        self, base_id: str, generation: int, *, by_approval_id: str
    ) -> None:
        """A deliberate new generation replaces any earlier active approval for the transaction."""
        for earlier in range(generation):
            earlier_id = base_id if earlier == 0 else f"{base_id}-g{earlier}"
            state = self.store.get(earlier_id)
            if state is None:
                continue
            if state.status in (
                ApprovalStatus.POSTING_CLAIMED,
                ApprovalStatus.POSTED,
                ApprovalStatus.OUTCOME_UNKNOWN,
            ):
                raise ApprovalContextConflict(
                    f"approval {earlier_id} is {state.status.value}; a posted transaction cannot be "
                    "re-authorized under a new generation"
                )
            if state.status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
                self.store.compare_and_set(
                    earlier_id,
                    expected_version=state.version,
                    expected=frozenset({state.status}),
                    new_status=ApprovalStatus.SUPERSEDED,
                    changes={"superseded_by": by_approval_id, "detail": "superseded by a new generation"},
                )

    @staticmethod
    def _require_identity(identity: ApprovalIdentity) -> None:
        missing = [
            name
            for name, value in (
                ("customer_id", identity.customer_id),
                ("site", identity.site),
                ("legal_entity", identity.legal_entity),
                ("company", identity.company),
                ("process_id", identity.process_id),
                ("doctype", identity.doctype),
                ("subject_ref", identity.subject_ref),
            )
            if not value
        ]
        if missing:
            raise InvalidApproval(
                "an approval cannot be created without " + ", ".join(missing)
            )

    def get(self, approval_id: str) -> ApprovalState | None:
        return self.store.get(approval_id)

    # -- decision ---------------------------------------------------------
    def decide(
        self,
        *,
        assertion: str,
        approval_id: str,
        decision: ApprovalDecision,
        payload_hash_seen: str,
        acknowledged_warnings: tuple[str, ...] = (),
        comment: str | None = None,
    ) -> ApprovalState:
        """Record an authenticated human decision against the exact payload.

        Identity, permission, scope, separation of duties, session freshness and "reviewed this
        payload" are all checked here. A rejection is a first-class decision, not an absence of one.
        """
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")
        claims = self.identity.verify(assertion)
        self._authorize_approver(claims, state, payload_hash_seen)

        if state.status is not ApprovalStatus.PENDING:
            raise ApprovalAlreadyDecided(
                f"approval {approval_id} is {state.status.value}; a decision cannot be replaced"
            )
        now = self.clock()
        if now >= state.request.expires_at:
            self.store.compare_and_set(
                approval_id,
                expected_version=state.version,
                expected=frozenset({ApprovalStatus.PENDING}),
                new_status=ApprovalStatus.EXPIRED,
                changes={"detail": "expired before a decision was recorded"},
            )
            raise ApprovalExpired("approval request has expired")

        record = ApprovalRecord(
            approval_id=approval_id,
            decision=decision,
            approver_id=claims.principal_id,
            approver_kind=claims.kind,
            decided_at=now,
            payload_hash_seen=payload_hash_seen,
            acknowledged_warnings=tuple(acknowledged_warnings),
            comment=comment,
            authorization=dict(claims.authorization_metadata()),
            decision_ref=payload_hash(
                {
                    "approval_id": approval_id,
                    "decision": decision.value,
                    "approver": claims.principal_id,
                    "decided_at": now.isoformat(),
                    "payload_hash": payload_hash_seen,
                    "acknowledged": list(acknowledged_warnings),
                    "authorization": dict(claims.authorization_metadata()),
                }
            ),
        )
        status = (
            ApprovalStatus.APPROVED
            if decision is ApprovalDecision.APPROVED
            else ApprovalStatus.REJECTED
        )
        return self.store.compare_and_set(
            approval_id,
            expected_version=state.version,
            expected=frozenset({ApprovalStatus.PENDING}),
            new_status=status,
            changes={"record": record, "detail": f"{decision.value} by {claims.principal_id}"},
        )

    def _authorize_approver(
        self, claims: PrincipalClaims, state: ApprovalState, payload_hash_seen: str
    ) -> None:
        request = state.request
        if claims.kind is not ActorKind.HUMAN_APPROVER:
            raise NotAuthorizedToApprove(
                f"{claims.kind.value} cannot approve a financial transaction"
            )
        if Permission.APPROVE_TRANSACTION not in claims.permissions:
            raise NotAuthorizedToApprove(
                f"{claims.principal_id} does not hold the approval permission"
            )
        if request.customer_id not in claims.customer_ids:
            raise NotAuthorizedToApprove(
                f"{claims.principal_id} is not authorized for customer {request.customer_id}"
            )
        if request.legal_entity not in claims.legal_entities:
            raise NotAuthorizedToApprove(
                f"{claims.principal_id} is not authorized for legal entity "
                f"{request.legal_entity}"
            )
        # An absent value never means unlimited: each of these must be stated, and unlimited must be
        # declared explicitly so it is visible in the record.
        if not claims.approvable_doctypes:
            if not claims.doctypes_unlimited:
                raise NotAuthorizedToApprove(
                    f"{claims.principal_id} has no approvable doctype set"
                )
        elif request.identity.doctype not in claims.approvable_doctypes:
            raise NotAuthorizedToApprove(
                f"{claims.principal_id} may not approve {request.identity.doctype}"
            )
        if claims.max_amount is None:
            if not claims.amount_unlimited:
                raise NotAuthorizedToApprove(
                    f"{claims.principal_id} has no approval amount limit configured"
                )
        elif _decimal(request.amount) > claims.max_amount:
            raise NotAuthorizedToApprove(
                f"{claims.principal_id} may approve up to {claims.max_amount}, "
                f"not {request.amount}"
            )
        if request.required_role and request.required_role not in claims.roles:
            raise NotAuthorizedToApprove(
                f"this approval requires role {request.required_role}, which "
                f"{claims.principal_id} does not hold"
            )
        if claims.principal_id == request.requested_by:
            raise NotAuthorizedToApprove(
                "the preparer cannot approve their own payload (separation of duties)"
            )
        now = self.clock()
        if claims.authenticated_at is None:
            raise AuthenticationUnavailable(
                "the principal carries no authentication time, so the session cannot be assessed"
            )
        if claims.expires_at is None and not claims.session_unlimited:
            raise AuthenticationUnavailable(
                "the principal's session has no expiry; unlimited sessions must be declared"
            )
        if claims.expires_at is not None and now >= claims.expires_at:
            raise AuthenticationUnavailable("the approver's session has expired")
        if now - claims.authenticated_at > self.max_session_age:
            raise AuthenticationUnavailable(
                "the approver's authentication is too old to authorize a decision"
            )
        if payload_hash_seen != request.payload_hash:
            raise PayloadChanged(
                "the payload the approver decided on is not the payload this approval covers"
            )
        if claims.payload_hash_reviewed != payload_hash_seen:
            raise NotAuthorizedToApprove(
                "the approver did not review the payload being approved"
            )

    # -- submission authorization -----------------------------------------
    def check_for_submission(
        self,
        approval_id: str,
        *,
        identity: ApprovalIdentity,
        financial: Mapping[str, Any],
        operation_id: str | None = None,
    ) -> ApprovalState:
        """Revalidate the whole envelope immediately before a submit. Raises on any doubt."""
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")

        mismatched = state.request.identity.differs_from(identity)
        if mismatched:
            raise ApprovalOwnershipMismatch(
                "the approval does not belong to this submission: "
                + ", ".join(mismatched)
                + " differ"
            )
        recomputed = snapshot_hash(build_snapshot(identity, financial))
        if recomputed != state.request.payload_hash:
            raise PayloadChanged(
                "the document no longer matches the approved payload; a new approval is required"
            )
        if state.status is ApprovalStatus.REJECTED:
            raise ApprovalRejected("the approval was rejected")
        if state.status is ApprovalStatus.EXPIRED or self.clock() >= state.request.expires_at:
            raise ApprovalExpired("the approval has expired")
        if state.status is ApprovalStatus.SUPERSEDED:
            raise ApprovalRequired("the approval was superseded")
        if state.status not in SUBMITTABLE:
            raise ApprovalRequired(f"approval is {state.status.value}, not approved")
        record = state.record
        if record is None or record.decision is not ApprovalDecision.APPROVED:
            raise ApprovalRequired("the approval carries no approval decision")
        if record.approver_id == state.request.requested_by:
            raise NotAuthorizedToApprove("the recorded approver is the preparer")
        if not record.authorization:
            raise NotAuthorizedToApprove("the approval carries no authenticated decision context")
        if state.claim is not None and operation_id is not None:
            if state.claim.operation_id != operation_id:
                raise ApprovalAlreadyConsumed(
                    "this approval already authorized a different posting operation"
                )
        return state

    def claim_posting(
        self,
        approval_id: str,
        *,
        operation_id: str,
        document_ref: str,
        service_account_id: str,
    ) -> ApprovalState:
        """Atomically claim the approval for one posting operation.

        The same operation re-claiming is an idempotent replay; a different operation on an approval
        that is already claimed is refused.
        """
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")
        if state.claim is not None:
            if state.claim.operation_id == operation_id:
                if state.claim.document_ref != document_ref:
                    raise ApprovalAlreadyConsumed(
                        "this approval already authorized a different document"
                    )
                return state
            raise ApprovalAlreadyConsumed(
                "this approval already authorized a different posting operation"
            )
        if state.status not in SUBMITTABLE:
            raise ApprovalRequired(f"approval is {state.status.value}, not claimable")
        claim = PostingClaim(
            operation_id=operation_id,
            document_ref=document_ref,
            claimed_by=service_account_id,
            claimed_at=self.clock(),
        )
        return self.store.compare_and_set(
            approval_id,
            expected_version=state.version,
            expected=frozenset({state.status}),
            new_status=ApprovalStatus.POSTING_CLAIMED,
            changes={"claim": claim, "detail": f"posting claimed by {service_account_id}"},
        )

    def finalize(
        self,
        approval_id: str,
        *,
        operation_id: str,
        status: ApprovalStatus,
        detail: str = "",
    ) -> ApprovalState:
        """Record what the posting attempt actually established."""
        if status not in (
            ApprovalStatus.POSTED,
            ApprovalStatus.OUTCOME_UNKNOWN,
            ApprovalStatus.FAILED,
        ):
            raise InvalidTransition(f"{status.value} is not a posting outcome")
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")
        if state.status is status:
            # A retried finalization for the same operation is idempotent.
            if state.claim is not None and state.claim.operation_id == operation_id:
                return state
            raise ConcurrentModification("the approval is already finalized")
        if state.claim is None or state.claim.operation_id != operation_id:
            raise ConcurrentModification(
                "the posting claim does not belong to this operation"
            )
        return self.store.compare_and_set(
            approval_id,
            expected_version=state.version,
            expected=frozenset({state.status}),
            new_status=status,
            changes={"detail": detail},
        )

    def mark_expired(self, approval_id: str) -> ApprovalState:
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")
        return self.store.compare_and_set(
            approval_id,
            expected_version=state.version,
            expected=frozenset({ApprovalStatus.PENDING, ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.EXPIRED,
            changes={"detail": "expired"},
        )

    def supersede(self, approval_id: str, *, by_approval_id: str) -> ApprovalState:
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")
        return self.store.compare_and_set(
            approval_id,
            expected_version=state.version,
            expected=frozenset({ApprovalStatus.PENDING, ApprovalStatus.APPROVED}),
            new_status=ApprovalStatus.SUPERSEDED,
            changes={"superseded_by": by_approval_id, "detail": "superseded"},
        )

    # -- helpers ----------------------------------------------------------
    def check(self, approval_id: str) -> ApprovalCheck:
        """Non-authoritative status, for workflow control flow only."""
        state = self.store.get(approval_id)
        if state is None:
            raise ApprovalNotFound(f"no approval {approval_id}")
        return ApprovalCheck(
            approval_id=approval_id,
            status=state.status.value,
            decision=state.record.decision.value if state.record else None,
            payload_hash=state.request.payload_hash,
            detail=state.detail,
        )


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _money(value: Any) -> str:
    return format(_decimal(value).quantize(Decimal("0.01")), "f")


def _grand_total(financial: Mapping[str, Any]) -> Any:
    totals = financial.get("totals")
    if isinstance(totals, Mapping):
        return cast("Mapping[str, Any]", totals).get("grand_total", "0")
    return "0"


__all__ = [
    "ApprovalAlreadyConsumed",
    "ApprovalAlreadyDecided",
    "ApprovalCheck",
    "ApprovalContextConflict",
    "ApprovalDecision",
    "ApprovalError",
    "ApprovalExpired",
    "ApprovalNotFound",
    "ApprovalOwnershipMismatch",
    "ApprovalRecord",
    "ApprovalRejected",
    "ApprovalRequest",
    "ApprovalRequired",
    "ApprovalService",
    "ApprovalState",
    "ApprovalStatus",
    "ApprovalStore",
    "AuthorizationContext",
    "ConcurrentModification",
    "InMemoryApprovalStore",
    "InvalidApproval",
    "InvalidTransition",
    "NotAuthorizedToApprove",
    "PayloadChanged",
    "PostingClaim",
]
