"""Authenticated principal identity for financial approvals.

A Temporal signal is a delivery mechanism, not an authentication channel. Nothing in a signal
payload establishes who a person is, so identity is resolved here: a trusted verifier turns an
authentication assertion (a session token, a signed request, an SSO assertion) into principal
claims, and only those claims may authorize an approval.

There is no identity provider in this repository yet. `UnavailableIdentityVerifier` is the
production default and refuses every assertion, which is what keeps posting disabled until a real
provider is configured. `TestIdentityVerifier` exists for tests only and says so in its name.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Protocol

from finance_platform.domain.ids import utcnow
from finance_platform.security.context import ActorKind, Permission


class IdentityError(Exception):
    """Base class for identity failures."""


class AuthenticationUnavailable(IdentityError):
    """No identity provider is configured, so no principal can be authenticated."""


class AuthenticationRejected(IdentityError):
    """The assertion is unknown, expired or not verifiable."""


@dataclass(frozen=True)
class PrincipalClaims:
    """What a trusted verifier asserts about the person behind an assertion.

    ``payload_hash_reviewed`` is the payload the person actually saw. An approval is only accepted
    when it matches the payload being approved, which is how "reviewed the exact payload" is
    enforced rather than assumed.
    """

    principal_id: str
    kind: ActorKind
    permissions: frozenset[Permission]
    customer_ids: frozenset[str] = frozenset()
    legal_entities: frozenset[str] = frozenset()
    roles: frozenset[str] = frozenset()
    approvable_doctypes: frozenset[str] = frozenset()
    max_amount: Decimal | None = None
    payload_hash_reviewed: str | None = None
    authenticated_at: datetime | None = None
    expires_at: datetime | None = None
    method: str = ""
    session_ref: str = ""
    #: Unlimited authority is never implied by an absent value. Each of these has to be set
    #: deliberately, and each is recorded in the approval's authorization metadata.
    amount_unlimited: bool = False
    doctypes_unlimited: bool = False
    session_unlimited: bool = False

    def authorization_metadata(self) -> dict[str, str]:
        """The non-secret facts about how this principal was authenticated, for the record."""
        return {
            "principal_id": self.principal_id,
            "method": self.method,
            "session_ref": self.session_ref,
            "authenticated_at": (
                self.authenticated_at.isoformat() if self.authenticated_at else ""
            ),
            "amount_limit": (
                str(self.max_amount)
                if self.max_amount is not None
                else ("unlimited" if self.amount_unlimited else "none")
            ),
            "doctypes": (
                ",".join(sorted(self.approvable_doctypes))
                if self.approvable_doctypes
                else ("unlimited" if self.doctypes_unlimited else "none")
            ),
            "session_limit": (
                self.expires_at.isoformat()
                if self.expires_at is not None
                else ("unlimited" if self.session_unlimited else "none")
            ),
        }


class IdentityVerifier(Protocol):
    """Resolves an authentication assertion into principal claims, or refuses."""

    def verify(self, assertion: str) -> PrincipalClaims: ...


class UnavailableIdentityVerifier:
    """The production default: no provider is configured, so nothing can be approved."""

    def verify(self, assertion: str) -> PrincipalClaims:
        raise AuthenticationUnavailable(
            "no identity provider is configured; financial approvals cannot be authenticated"
        )


class TestIdentityVerifier:
    """Test-only verifier. Never compose this into a deployment that can post."""

    def __init__(self, claims: Mapping[str, PrincipalClaims], *, now: object = utcnow) -> None:
        self._claims = dict(claims)
        self._now = now

    def verify(self, assertion: str) -> PrincipalClaims:
        try:
            return self._claims[assertion]
        except KeyError as exc:
            raise AuthenticationRejected(f"unknown assertion {assertion!r}") from exc
