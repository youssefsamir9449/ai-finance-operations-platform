"""Financial approvals bound to the exact payload.

The approval's subject is the payload hash, not a document id. A submit path that cannot
reproduce the approved hash must not submit.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Callable, Mapping, Protocol

from finance_platform.domain.ids import new_id, payload_hash, utcnow
from finance_platform.security.context import ActorKind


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


class ApprovalDecision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class ApprovalRequest:
    approval_id: str
    process_id: str
    customer_id: str
    subject_ref: str
    payload: Mapping[str, Any]
    payload_hash: str
    requested_by: str
    required_role: str | None
    created_at: datetime
    expires_at: datetime

    def matches(self, payload: Any) -> bool:
        return payload_hash(payload) == self.payload_hash


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    decision: ApprovalDecision
    approver_id: str
    approver_kind: ActorKind
    decided_at: datetime
    payload_hash_seen: str
    comment: str | None = None
    acknowledged_warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApprovalState:
    request: ApprovalRequest
    status: ApprovalStatus
    record: ApprovalRecord | None = None
    superseded_by: str | None = None

    @property
    def satisfied(self) -> bool:
        return self.status is ApprovalStatus.APPROVED


class ApprovalStore(Protocol):
    def put(self, state: ApprovalState) -> None: ...

    def get(self, approval_id: str) -> ApprovalState | None: ...


class InMemoryApprovalStore:
    """Test and local store. Production uses Postgres with row-level security."""

    def __init__(self) -> None:
        self._states: dict[str, ApprovalState] = {}

    def put(self, state: ApprovalState) -> None:
        self._states[state.request.approval_id] = state

    def get(self, approval_id: str) -> ApprovalState | None:
        return self._states.get(approval_id)


@dataclass
class ApprovalGate:
    """Creates approval requests and decides whether a submission may proceed."""

    store: ApprovalStore = field(default_factory=InMemoryApprovalStore)
    clock: Callable[[], datetime] = utcnow
    default_ttl: timedelta = timedelta(hours=72)

    def request(
        self,
        *,
        process_id: str,
        customer_id: str,
        subject_ref: str,
        payload: Any,
        requested_by: str,
        required_role: str | None = None,
        ttl: timedelta | None = None,
    ) -> ApprovalState:
        now = self.clock()
        request = ApprovalRequest(
            approval_id=new_id("apr"),
            process_id=process_id,
            customer_id=customer_id,
            subject_ref=subject_ref,
            payload=dict(payload) if isinstance(payload, Mapping) else {"payload": payload},
            payload_hash=payload_hash(payload),
            requested_by=requested_by,
            required_role=required_role,
            created_at=now,
            expires_at=now + (ttl or self.default_ttl),
        )
        state = ApprovalState(request=request, status=ApprovalStatus.PENDING)
        self.store.put(state)
        return state

    def decide(
        self,
        state: ApprovalState,
        *,
        decision: ApprovalDecision,
        approver_id: str,
        approver_kind: ActorKind,
        payload_hash_seen: str,
        comment: str | None = None,
        acknowledged_warnings: tuple[str, ...] = (),
    ) -> ApprovalState:
        if approver_kind is not ActorKind.HUMAN_APPROVER:
            raise NotAuthorizedToApprove(
                "financial approval requires a human approver; agent kinds cannot approve"
            )
        if approver_id == state.request.requested_by:
            raise NotAuthorizedToApprove(
                "the preparer cannot approve their own payload (separation of duties)"
            )
        if state.status is not ApprovalStatus.PENDING:
            raise ApprovalAlreadyDecided(f"approval is {state.status.value}")
        now = self.clock()
        if now >= state.request.expires_at:
            expired = replace(state, status=ApprovalStatus.EXPIRED)
            self.store.put(expired)
            raise ApprovalExpired("approval request has expired")
        if payload_hash_seen != state.request.payload_hash:
            raise PayloadChanged(
                "the approver's payload hash does not match the requested payload"
            )
        record = ApprovalRecord(
            approval_id=state.request.approval_id,
            decision=decision,
            approver_id=approver_id,
            approver_kind=approver_kind,
            decided_at=now,
            payload_hash_seen=payload_hash_seen,
            comment=comment,
            acknowledged_warnings=acknowledged_warnings,
        )
        status = (
            ApprovalStatus.APPROVED
            if decision is ApprovalDecision.APPROVED
            else ApprovalStatus.REJECTED
        )
        decided = replace(state, status=status, record=record)
        self.store.put(decided)
        return decided

    def verify_for_submission(self, state: ApprovalState | None, current_payload: Any) -> None:
        """Raise unless the approval is satisfied and still matches this payload."""
        if state is None:
            raise ApprovalRequired("no approval record for this submission")
        if state.status is ApprovalStatus.EXPIRED:
            raise ApprovalExpired("approval expired before submission")
        if state.status is not ApprovalStatus.APPROVED:
            raise ApprovalRequired(f"approval is {state.status.value}, not approved")
        current = payload_hash(current_payload)
        if current != state.request.payload_hash:
            raise PayloadChanged(
                "the payload changed after approval; a new approval is required"
            )

    def supersede(self, state: ApprovalState, *, by_approval_id: str) -> ApprovalState:
        superseded = replace(
            state, status=ApprovalStatus.SUPERSEDED, superseded_by=by_approval_id
        )
        self.store.put(superseded)
        return superseded
