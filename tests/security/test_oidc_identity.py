"""The production approver verifier: a signed assertion, checked, or an approval that cannot happen.

Gate A13 asks for a verifier that validates a real identity rather than trusting a label. These tests
sign their own assertions with a key they control, so every way an assertion can be wrong is a case
here: no signature, the wrong algorithm, an unknown key, a bad signature, the wrong issuer, the wrong
audience, expiry, a not-yet-valid assertion, an assertion that is too old, no subject, a missing role,
no tenant scope. Each one is refused, and none of the refusals carries the token.
"""

from __future__ import annotations

import base64
import json
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from finance_platform.domain.ids import utcnow
from finance_platform.security.context import ActorKind, Permission
from finance_platform.security.identity import AuthenticationRejected
from finance_platform.security.oidc import (
    IdentityConfigurationError,
    OidcConfig,
    OidcIdentityVerifier,
)

ISSUER = "https://idp.example.test"
AUDIENCE = "finance-platform"
KID = "key-2026-12"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class Keys:
    """One RSA keypair, and the PEM the deployment would be configured with."""

    def __init__(self) -> None:
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pem = (
            self.private.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("utf-8")
        )


KEYS = Keys()


def token(
    *,
    keys: Keys | None = None,
    kid: str = KID,
    alg: str = "RS256",
    claims: dict | None = None,
    signature: bytes | None = None,
) -> str:
    keys = keys or KEYS
    header = {"alg": alg, "kid": kid, "typ": "JWT"}
    now = utcnow()
    payload = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "approver-1",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
        "roles": ["finance-approver"],
        "customer_ids": ["cust-a"],
        "legal_entities": ["ATL"],
        "payload_hash": "abc123",
        "jti": "session-1",
    }
    payload.update(claims or {})
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(payload).encode())}"
    if alg == "none":
        return f"{signing_input}."
    signed = signature if signature is not None else keys.private.sign(
        signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256()
    )
    return f"{signing_input}.{_b64(signed)}"


def jws_ecdsa_signature(key, signing_input: str) -> bytes:
    """Sign the way a JWT signer does: DER from `cryptography`, then converted to raw `R || S`.

    The raw form is what an identity provider puts in the third segment. Signing the test token with
    the DER bytes instead would reproduce the defect the verifier is being fixed for.
    """
    der = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def es256_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return key, pem


def es256_assertion(*, claims: dict | None = None, key=None, signature: bytes | None = None) -> str:
    key = key or es256_key()[0]
    header = {"alg": "ES256", "kid": "ec-1", "typ": "JWT"}
    now = utcnow()
    payload = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "approver-ec",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
        "roles": ["finance-approver"],
        "customer_ids": ["cust-a"],
        "legal_entities": ["ATL"],
    }
    payload.update(claims or {})
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(payload).encode())}"
    signed = signature if signature is not None else jws_ecdsa_signature(key, signing_input)
    return f"{signing_input}.{_b64(signed)}"


def config(**overrides) -> OidcConfig:  # type: ignore[no-untyped-def]
    values = dict(
        issuer=ISSUER,
        audience=AUDIENCE,
        keys={KID: KEYS.pem},
        required_roles=frozenset({"finance-approver"}),
        role_permissions={
            "finance-approver": frozenset({Permission.INTERNAL_OPERATIONS}),
        },
    )
    values.update(overrides)
    return OidcConfig(**values)


def verifier(**overrides) -> OidcIdentityVerifier:  # type: ignore[no-untyped-def]
    return OidcIdentityVerifier(config(**overrides))


# -- a valid assertion becomes a principal -----------------------------
def test_a_valid_assertion_becomes_the_principal_it_names():
    claims = verifier().verify(token())
    assert claims.principal_id == "approver-1"
    assert claims.kind is ActorKind.HUMAN_APPROVER
    assert claims.roles == frozenset({"finance-approver"})
    assert claims.customer_ids == frozenset({"cust-a"})
    assert claims.legal_entities == frozenset({"ATL"})
    assert claims.payload_hash_reviewed == "abc123"
    assert claims.method == "oidc"
    assert claims.session_ref == "session-1"
    assert Permission.INTERNAL_OPERATIONS in claims.permissions


def test_the_authorization_metadata_carries_no_token():
    claims = verifier().verify(token())
    metadata = claims.authorization_metadata()
    assert "eyJ" not in json.dumps(metadata)
    assert metadata["method"] == "oidc"


# -- configuration is a refusal, not a default -------------------------
@pytest.mark.parametrize(
    "overrides",
    [
        {"issuer": ""},
        {"audience": ""},
        {"keys": {}},
        {"algorithms": frozenset()},
        {"algorithms": frozenset({"HS256"})},
        {"keys": {KID: "not-a-pem"}},
    ],
)
def test_a_verifier_that_cannot_verify_refuses_to_construct(overrides):  # type: ignore[no-untyped-def]
    with pytest.raises(IdentityConfigurationError):
        OidcIdentityVerifier(config(**overrides))


def test_there_is_no_default_issuer_audience_or_key():
    with pytest.raises(TypeError):
        OidcConfig()  # type: ignore[call-arg]


# -- the signature ------------------------------------------------------
def test_an_unsigned_assertion_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(alg="none"))


def test_an_assertion_without_three_parts_is_refused():
    for assertion in ("", "abc", "a.b", "a.b.c.d"):
        with pytest.raises(AuthenticationRejected):
            verifier().verify(assertion)


def test_a_symmetric_algorithm_is_refused_even_when_the_token_asks_for_it():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(alg="HS256"))


def test_an_unknown_key_identifier_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(kid="key-revoked"))


def test_a_rotated_key_still_verifies_and_the_old_one_stops():
    rotated = Keys()
    deployment = verifier(keys={KID: KEYS.pem, "key-2027-01": rotated.pem})
    assert deployment.verify(token(keys=rotated, kid="key-2027-01")).principal_id == "approver-1"
    assert deployment.verify(token()).principal_id == "approver-1"
    old_only = verifier(keys={"key-2027-01": rotated.pem})
    with pytest.raises(AuthenticationRejected):
        old_only.verify(token())


def test_a_signature_from_another_key_is_refused():
    other = Keys()
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(keys=other))


def test_a_tampered_payload_is_refused():
    assertion = token()
    header, payload, signature = assertion.split(".")
    forged = json.loads(base64.urlsafe_b64decode(payload + "=="))
    forged["roles"] = ["finance-approver", "system-manager"]
    tampered = f"{header}.{_b64(json.dumps(forged).encode())}.{signature}"
    with pytest.raises(AuthenticationRejected):
        verifier().verify(tampered)


def test_an_ecdsa_assertion_verifies_when_it_is_allowed():
    key, pem = es256_key()
    claims = verifier(keys={"ec-1": pem}).verify(es256_assertion(key=key))
    assert claims.principal_id == "approver-ec"


def test_an_ecdsa_signature_in_der_form_is_not_a_jws_signature():
    """A DER signature is 70-72 bytes, not 64, so it is refused rather than accidentally accepted."""
    key, pem = es256_key()
    header = {"alg": "ES256", "kid": "ec-1", "typ": "JWT"}
    now = utcnow()
    payload = {
        "iss": ISSUER, "aud": AUDIENCE, "sub": "approver-ec",
        "iat": int(now.timestamp()), "exp": int((now + timedelta(minutes=5)).timestamp()),
        "roles": ["finance-approver"], "customer_ids": ["cust-a"], "legal_entities": ["ATL"],
    }
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(payload).encode())}"
    der = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    assert len(der) != 64
    assertion = f"{signing_input}.{_b64(der)}"
    with pytest.raises(AuthenticationRejected):
        verifier(keys={"ec-1": pem}).verify(assertion)


@pytest.mark.parametrize("length", [0, 63, 65, 72])
def test_an_ecdsa_signature_of_the_wrong_length_is_refused(length):
    key, pem = es256_key()
    with pytest.raises(AuthenticationRejected):
        verifier(keys={"ec-1": pem}).verify(es256_assertion(key=key, signature=b"\x01" * length))


def test_a_tampered_es256_payload_is_refused():
    key, pem = es256_key()
    assertion = es256_assertion(key=key)
    header, payload, signature = assertion.split(".")
    tampered = json.loads(base64.urlsafe_b64decode(payload + "=="))
    tampered["sub"] = "someone-else"
    forged = f"{header}.{_b64(json.dumps(tampered).encode())}.{signature}"
    with pytest.raises(AuthenticationRejected):
        verifier(keys={"ec-1": pem}).verify(forged)


def test_another_ec_key_does_not_verify_the_signature():
    _key, pem = es256_key()
    other, _other_pem = es256_key()
    with pytest.raises(AuthenticationRejected):
        verifier(keys={"ec-1": pem}).verify(es256_assertion(key=other))


def test_an_rsa_key_is_not_accepted_for_es256():
    """The algorithm and the key type must agree; an RSA key for ES256 verifies nothing."""
    with pytest.raises(AuthenticationRejected):
        verifier(keys={"ec-1": KEYS.pem}).verify(es256_assertion(key=es256_key()[0]))


# -- issuer, audience, time --------------------------------------------
def test_another_issuer_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"iss": "https://evil.example.test"}))


def test_a_missing_issuer_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"iss": None}))


def test_another_audience_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"aud": "another-service"}))


def test_an_audience_list_containing_ours_is_accepted():
    assert verifier().verify(token(claims={"aud": [AUDIENCE, "another"]})).principal_id == "approver-1"


def test_an_expired_assertion_is_refused():
    past = int((utcnow() - timedelta(minutes=10)).timestamp())
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"exp": past}))


def test_an_assertion_with_no_expiry_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"exp": None}))


def test_an_assertion_that_is_not_valid_yet_is_refused():
    future = int((utcnow() + timedelta(minutes=10)).timestamp())
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"nbf": future}))


def test_an_assertion_issued_in_the_future_is_refused():
    future = int((utcnow() + timedelta(minutes=10)).timestamp())
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"iat": future}))


def test_an_assertion_with_no_issuance_time_is_refused_by_default():
    """The default configuration bounds assertion age, so an unageable assertion cannot pass."""
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"iat": None}))


def test_an_assertion_with_no_issuance_time_is_refused_when_age_is_configured():
    with pytest.raises(AuthenticationRejected):
        verifier(max_assertion_age=timedelta(minutes=1)).verify(token(claims={"iat": None}))


def test_an_assertion_with_no_issuance_time_is_allowed_only_when_age_is_disabled():
    claims = verifier(max_assertion_age=None).verify(token(claims={"iat": None}))
    assert claims.principal_id == "approver-1"


def test_an_issuance_time_of_the_wrong_type_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"iat": "not-a-timestamp"}))


def test_an_assertion_that_is_too_old_is_refused():
    old = int((utcnow() - timedelta(hours=2)).timestamp())
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"iat": old}))


# -- the principal and its scope ---------------------------------------
def test_an_assertion_with_no_subject_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"sub": ""}))


def test_a_principal_without_the_required_role_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"roles": ["viewer"]}))


def test_a_role_the_deployment_does_not_map_grants_no_permission():
    claims = verifier(required_roles=frozenset()).verify(token(claims={"roles": ["unmapped"]}))
    assert claims.permissions == frozenset()


def test_a_principal_with_no_customer_scope_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"customer_ids": []}))


def test_a_principal_with_no_legal_entity_scope_is_refused():
    with pytest.raises(AuthenticationRejected):
        verifier().verify(token(claims={"legal_entities": []}))


def test_a_principal_for_another_customer_is_carried_not_widened():
    claims = verifier().verify(token(claims={"customer_ids": ["cust-b"]}))
    assert claims.customer_ids == frozenset({"cust-b"})


# -- nothing leaks ------------------------------------------------------
def test_a_refusal_never_carries_the_assertion():
    assertion = token(claims={"iss": "https://evil.example.test"})
    with pytest.raises(AuthenticationRejected) as raised:
        verifier().verify(assertion)
    assert assertion not in str(raised.value)
    assert assertion.split(".")[2] not in str(raised.value)
