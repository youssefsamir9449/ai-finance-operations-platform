"""A production approver identity provider: OIDC assertions, verified rather than trusted.

A Temporal signal is a delivery mechanism. Nothing in its payload establishes who a person is, and a
label a caller supplies is not an identity. This module is the verifier a deployment composes when it
has an identity provider: it takes a signed assertion, checks it against configured trust, and turns
it into the principal claims an approval may be authorized by.

What it refuses, because each of these is a way an unsigned claim becomes an authorization:

* an assertion with no signature, or with `alg: none`;
* an algorithm outside the configured set - the token does not choose how it is verified;
* a key identifier the deployment does not trust, which is how a rotated or revoked key stops working;
* a signature that does not verify against the trusted key;
* a wrong issuer, a missing or wrong audience;
* an expired assertion, one that is not valid yet, or one issued too long ago;
* an assertion with no stable subject;
* a principal that lacks the configured role, the customer, or the legal entity;
* any missing piece of configuration, which is a refusal to construct rather than a verifier that
  accepts everything.

Nothing here logs an assertion, an authorization header or a key. Errors name the check that failed,
never the token.

The verifier is configuration, not a provider: issuer, audience, trusted keys and the required claims
come from the deployment's own configuration and secret manager. There is no default issuer, no
default audience and no built-in key.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping, Protocol, cast

from finance_platform.domain.ids import utcnow
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import (
    AuthenticationRejected,
    IdentityError,
    PrincipalClaims,
)

#: The asymmetric algorithms this verifier will use. Symmetric algorithms are absent on purpose: with
#: HS256 the verifier's own secret is the signing key, so any holder of the configuration could mint
#: an approval.
ALLOWED_ALGORITHMS: frozenset[str] = frozenset({"RS256", "ES256"})

#: How far a clock may be from the provider's before an assertion is refused anyway.
DEFAULT_LEEWAY = timedelta(seconds=60)


class IdentityConfigurationError(IdentityError):
    """The verifier was not configured well enough to verify anything.

    A refusal to construct, not a refusal of one assertion: a verifier missing its issuer, audience or
    trusted keys would accept whatever it was given, which is worse than having none.
    """


class SignatureVerifier(Protocol):
    """Checks one signature over one signing input with one trusted key."""

    def verify(self, *, algorithm: str, key: str, signing_input: bytes, signature: bytes) -> bool:
        ...


class CryptographySignatureVerifier:
    """RSA and ECDSA signature verification, using the `cryptography` package.

    Imported lazily so that a deployment without the package refuses to construct this verifier
    instead of failing at the first approval.
    """

    def __init__(self) -> None:
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        except ImportError as exc:  # pragma: no cover - depends on the deployment's packages
            raise IdentityConfigurationError(
                "no signature verification backend is installed (cryptography); an identity provider "
                "cannot be verified without one"
            ) from exc
        self._InvalidSignature = InvalidSignature
        self._hashes = hashes
        self._serialization = serialization
        self._ec = ec
        self._padding = padding
        self._rsa = rsa
        self._encode_dss_signature = encode_dss_signature

    def verify(self, *, algorithm: str, key: str, signing_input: bytes, signature: bytes) -> bool:
        try:
            public_key = self._serialization.load_pem_public_key(key.encode("utf-8"))
        except (ValueError, TypeError):
            return False
        try:
            if algorithm == "RS256" and isinstance(public_key, self._rsa.RSAPublicKey):
                public_key.verify(
                    signature, signing_input, self._padding.PKCS1v15(), self._hashes.SHA256()
                )
                return True
            if algorithm == "ES256" and isinstance(public_key, self._ec.EllipticCurvePublicKey):
                der = self._jws_ecdsa_signature(signature)
                if der is None:
                    return False
                public_key.verify(der, signing_input, self._ec.ECDSA(self._hashes.SHA256()))
                return True
        except self._InvalidSignature:
            return False
        except Exception:  # noqa: BLE001 - any failure to verify is a refusal, never a pass
            return False
        return False

    def _jws_ecdsa_signature(self, signature: bytes) -> bytes | None:
        """Convert a JWS ECDSA signature to the DER form `cryptography` verifies.

        A JWT/JWS ES256 signature is the fixed-width raw concatenation `R || S`, 32 bytes each for
        P-256. `cryptography` expects ASN.1 DER, so handing it the raw bytes verifies nothing: every
        genuine ES256 assertion would be refused. The conversion is the one the JWS spec describes,
        and anything that is not exactly 64 bytes is not a signature this algorithm produced.
        """
        if not isinstance(cast("object", signature), (bytes, bytearray)) or len(signature) != 64:
            return None
        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        if r == 0 or s == 0:
            # A zero component is not a valid ECDSA signature; refuse it rather than hand it on.
            return None
        return self._encode_dss_signature(r, s)


@dataclass(frozen=True)
class OidcConfig:
    """What the deployment trusts. Every field is required; none has a default."""

    issuer: str
    audience: str
    #: Key identifier -> PEM public key. A rotation is a new entry here; a revoked key is a removal.
    keys: Mapping[str, str]
    algorithms: frozenset[str] = ALLOWED_ALGORITHMS
    #: Roles an approver must hold, all of them.
    required_roles: frozenset[str] = frozenset()
    #: How a role becomes a platform permission. A role not in this map grants nothing.
    role_permissions: Mapping[str, frozenset[Permission]] = field(
        default_factory=dict[str, frozenset[Permission]]
    )
    #: The claims that carry the tenant scope. Absent or empty is a refusal: an approval is for one
    #: customer and one legal entity, and a principal with neither cannot be authorized for one.
    customer_claim: str = "customer_ids"
    legal_entity_claim: str = "legal_entities"
    subject_claim: str = "sub"
    #: The claim carrying the payload hash the person actually reviewed, if the provider sets one.
    payload_hash_claim: str = "payload_hash"
    #: Refuse an assertion whose `iat` is older than this. None means "no age limit", which the
    #: deployment has to choose deliberately.
    max_assertion_age: timedelta | None = timedelta(minutes=15)
    leeway: timedelta = DEFAULT_LEEWAY
    approver_kind: ActorKind = ActorKind.HUMAN_APPROVER

    def validate(self) -> None:
        missing = [
            name
            for name, value in (
                ("issuer", self.issuer),
                ("audience", self.audience),
                ("keys", self.keys),
            )
            if not value
        ]
        if missing:
            raise IdentityConfigurationError(
                "the identity provider is not configured: " + ", ".join(sorted(missing))
            )
        if not self.algorithms:
            raise IdentityConfigurationError("no signing algorithm is allowed")
        unknown = set(self.algorithms) - ALLOWED_ALGORITHMS
        if unknown:
            raise IdentityConfigurationError(
                f"{sorted(unknown)} is not an allowed signing algorithm"
            )
        for kid, key in self.keys.items():
            if not isinstance(cast("object", key), str) or "BEGIN PUBLIC KEY" not in key:
                raise IdentityConfigurationError(
                    f"the key for {kid!r} is not a PEM public key"
                )


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (binascii.Error, ValueError) as exc:
        raise AuthenticationRejected("the assertion is not valid base64url") from exc


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class OidcIdentityVerifier:
    """Verifies a signed OIDC assertion and returns the principal it establishes."""

    def __init__(
        self,
        config: OidcConfig,
        *,
        signatures: SignatureVerifier | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        config.validate()
        self.config = config
        self._signatures = signatures or CryptographySignatureVerifier()
        self._clock = clock

    # -- the verifier contract ------------------------------------------
    def verify(self, assertion: str) -> PrincipalClaims:
        if not isinstance(cast("object", assertion), str) or not assertion.strip():
            raise AuthenticationRejected("no assertion was supplied")
        header, claims, signing_input, signature = self._split(assertion)
        algorithm = str(header.get("alg") or "")
        if algorithm not in self.config.algorithms:
            raise AuthenticationRejected(
                f"the assertion is signed with {algorithm or 'no algorithm'}, which this deployment "
                "does not accept"
            )
        key = self.config.keys.get(str(header.get("kid") or ""))
        if key is None:
            raise AuthenticationRejected(
                "the assertion names a key this deployment does not trust"
            )
        if not self._signatures.verify(
            algorithm=algorithm, key=key, signing_input=signing_input, signature=signature
        ):
            raise AuthenticationRejected("the assertion's signature does not verify")
        self._check_time(claims)
        self._check_issuer_and_audience(claims)
        return self._claims(claims)

    # -- the pieces ------------------------------------------------------
    def _split(
        self, assertion: str
    ) -> tuple[Mapping[str, Any], Mapping[str, Any], bytes, bytes]:
        parts = assertion.split(".")
        if len(parts) != 3:
            raise AuthenticationRejected("the assertion is not a signed JWT")
        header_raw, claims_raw, signature_raw = parts
        if not signature_raw:
            raise AuthenticationRejected("the assertion is not signed")
        header = self._json(header_raw, "header")
        claims = self._json(claims_raw, "claims")
        signing_input = f"{header_raw}.{claims_raw}".encode("ascii")
        return header, claims, signing_input, _b64url_decode(signature_raw)

    def _json(self, value: str, label: str) -> Mapping[str, Any]:
        try:
            parsed = json.loads(_b64url_decode(value).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuthenticationRejected(f"the assertion's {label} is not JSON") from exc
        if not isinstance(parsed, Mapping):
            raise AuthenticationRejected(f"the assertion's {label} is not an object")
        return cast("Mapping[str, Any]", parsed)

    def _check_time(self, claims: Mapping[str, Any]) -> None:
        now = self._clock()
        expires = self._time(claims, "exp")
        if expires is None:
            raise AuthenticationRejected("the assertion has no expiry")
        if now - self.config.leeway >= expires:
            raise AuthenticationRejected("the assertion has expired")
        not_before = self._time(claims, "nbf")
        if not_before is not None and now + self.config.leeway < not_before:
            raise AuthenticationRejected("the assertion is not valid yet")
        issued = self._time(claims, "iat")
        if issued is None:
            # An assertion with no issuance time cannot be aged. When the deployment bounds age, that
            # is not "no limit": it is an assertion whose freshness is unknown, so it is refused
            # instead of bypassing the bound the configuration asked for.
            if self.config.max_assertion_age is not None:
                raise AuthenticationRejected(
                    "the assertion has no issuance time, so its age cannot be bounded"
                )
            return
        if now + self.config.leeway < issued:
            raise AuthenticationRejected("the assertion was issued in the future")
        if (
            self.config.max_assertion_age is not None
            and now - issued > self.config.max_assertion_age + self.config.leeway
        ):
            raise AuthenticationRejected("the assertion is too old to authorize an approval")

    def _check_issuer_and_audience(self, claims: Mapping[str, Any]) -> None:
        if str(claims.get("iss") or "") != self.config.issuer:
            raise AuthenticationRejected("the assertion was issued by another issuer")
        audience = claims.get("aud")
        audiences = [audience] if isinstance(audience, str) else list(audience or [])
        if self.config.audience not in audiences:
            raise AuthenticationRejected("the assertion is for another audience")

    def _claims(self, claims: Mapping[str, Any]) -> PrincipalClaims:
        subject = str(claims.get(self.config.subject_claim) or "").strip()
        if not subject:
            raise AuthenticationRejected("the assertion establishes no stable subject")
        roles = frozenset(str(role) for role in claims.get("roles") or ())
        missing = sorted(self.config.required_roles - roles)
        if missing:
            raise AuthenticationRejected(
                f"the principal does not hold the role an approval requires: {missing}"
            )
        permissions: set[Permission] = set()
        for role in roles:
            permissions |= set(self.config.role_permissions.get(role, frozenset()))
        customers = frozenset(str(value) for value in claims.get(self.config.customer_claim) or ())
        entities = frozenset(
            str(value) for value in claims.get(self.config.legal_entity_claim) or ()
        )
        if not customers:
            raise AuthenticationRejected("the principal is not scoped to a customer")
        if not entities:
            raise AuthenticationRejected("the principal is not scoped to a legal entity")
        reviewed = claims.get(self.config.payload_hash_claim)
        expires = self._time(claims, "exp")
        authenticated = self._time(claims, "iat") or self._time(claims, "auth_time")
        return PrincipalClaims(
            principal_id=subject,
            kind=self.config.approver_kind,
            permissions=frozenset(permissions),
            customer_ids=customers,
            legal_entities=entities,
            roles=roles,
            payload_hash_reviewed=str(reviewed) if reviewed else None,
            authenticated_at=authenticated,
            expires_at=expires,
            method="oidc",
            session_ref=str(claims.get("jti") or ""),
        )

    def _time(self, claims: Mapping[str, Any], name: str) -> datetime | None:
        value = claims.get(name)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AuthenticationRejected(f"the assertion's {name} is not a timestamp")
        return datetime.fromtimestamp(float(value), tz=utcnow().tzinfo)


__all__ = [
    "ALLOWED_ALGORITHMS",
    "CryptographySignatureVerifier",
    "IdentityConfigurationError",
    "OidcConfig",
    "OidcIdentityVerifier",
    "SignatureVerifier",
]
