"""The platform's explicit connection to the Agency Site, and its verified state.

The agency's Site is one Frappe Site: the agency's CRM, the agency's own ERPNext, and the
Site-side extension that carries the Customer-origin authority. The customer Sites are separate
systems with their own bindings, their own credentials and their own versions, and the two never
share a connection. This module is the one place that states the Agency connection as an explicit,
separate fact: its URL, its Company, the designated integration account it acts as, the credential
pair that account holds, and the versions the Agency lock requires.

The verification is authenticated and read-only, and it is deliberately not a ping:

* a root-URL ``HTTP 200`` proves nothing, so nothing is inferred from one. The check asks the
  Site's own whitelisted endpoints and resource routes, and every claim in the answer comes from
  what the Site actually said: the authenticated identity (``frappe.auth.get_logged_user``), the
  installed apps and their versions (``frappe.utils.change_log.get_versions``), the extension's
  installed version and its integration-authority facts, the configured Company, the native
  Customer-creation gate, and the persisted ``ERPNext CRM Settings``.
* the origin claim is never called. A mutating endpoint is not a health check, and a callable
  ``claim_origin`` is established without invoking it.
* permission sufficiency is not inferred from a read probe: a REST read proves the read permission
  and nothing about write permission, so the Site-side extension answers the framework's own
  ``frappe.has_permission`` for this credential (``connection_facts``), for exactly the DocTypes
  and permission types the Agency workflow requires.

Failures are classified, not collapsed: authentication, authorization, a Site whose configuration
does not match the approved contract, an incompatible version set, and an unreachable Site are
different situations with different remedies. Authentication and authorization failures are
permanent answers, never retried as transient ones; only idempotent GETs ride the transport's
bounded retry policy.

The credentials live in the platform's existing secret design - the agency's own settings section
resolved from the environment or the secret manager - and are carried as ``SecretStr`` so a repr,
a log line or a verification report cannot leak them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, cast
from urllib.parse import quote, urlsplit

from pydantic import SecretStr

from finance_platform.integrations.base import (
    AuthenticationError,
    ExternalServiceError,
    ForbiddenError,
    MalformedResponse,
    NotFoundError,
    PermanentError,
    TransientError,
    json_body,
)
from finance_platform.integrations.erpnext.credentials import SecretReader
from finance_platform.integrations.frappe.client import FrappeClient
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from finance_platform.security.context import (
    ActorContext,
    ActorKind,
    Permission,
)

#: The platform operation the read-only connection check performs. It is the agency's own read
#: operation, exactly the one the agency transport's reads authorize, so the check cannot invent a
#: second, weaker authority for itself.
AGENCY_READ_OPERATION = "agency_erpnext.read_document"

#: The loopback hosts an explicitly configured local or disposable acceptance topology may use
#: plain HTTP against. Every other host must answer HTTPS.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: The whitelisted framework endpoints the check reads. Fixed paths, parsed by the module, never
#: caller-supplied.
LOGGED_USER_PATH = "/api/method/frappe.auth.get_logged_user"
APP_VERSIONS_PATH = "/api/method/frappe.utils.change_log.get_versions"
EXTENSION_APP = "finance_platform_staging"
EXTENSION_VERSION_PATH = f"/api/method/{EXTENSION_APP}.api.version"
CONNECTION_FACTS_PATH = f"/api/method/{EXTENSION_APP}.connection_facts.connection_facts"

#: The singletons the configuration checks read. Fixed names, never caller-supplied.
CRM_SETTINGS_DOCTYPE = "CRM Settings"
ERPNEXT_CRM_SETTINGS_DOCTYPE = "ERPNext CRM Settings"
COMPANY_DOCTYPE = "Company"

#: The field that closes ERPNext's native CRM Customer-creation gate, and the effective CRM
#: integration settings the approved configuration requires. The same values the provisioning
#: script writes and the validator asserts.
ERPNEXT_CRM_SYNC_FIELD = "enable_frappe_crm_data_synchronization"
APPROVED_CRM_SETTINGS = {
    "enabled": 1,
    "create_customer_on_status_change": 0,
    "is_erpnext_in_different_site": 0,
}

#: The permission answers the Site-side connection facts must report for the credential:
#: Customer write is what the origin claim checks against the locked document, Customer read is
#: what the platform's adoption reads need, and CRM Deal read is what the Deal verification needs.
REQUIRED_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("Customer", "read"),
    ("Customer", "write"),
    ("CRM Deal", "read"),
)


class AgencyConnectionStatus(str, Enum):
    """What the platform actually established about the Agency connection.

    ``NOT_CONFIGURED`` and ``CONFIGURED_NOT_VERIFIED`` describe configuration; the rest classify
    an answered verification. None of them may be reported as another: an unreachable Site is not
    a configuration mismatch, an authentication failure is not an authorization failure, and a
    Site that answered with the wrong versions or the wrong settings is not connected.
    """

    NOT_CONFIGURED = "NOT_CONFIGURED"
    CONFIGURED_NOT_VERIFIED = "CONFIGURED_NOT_VERIFIED"
    CONNECTED = "CONNECTED"
    AUTHENTICATION_FAILED = "AUTHENTICATION_FAILED"
    AUTHORIZATION_FAILED = "AUTHORIZATION_FAILED"
    SITE_CONFIGURATION_MISMATCH = "SITE_CONFIGURATION_MISMATCH"
    INCOMPATIBLE_VERSION = "INCOMPATIBLE_VERSION"
    UNREACHABLE = "UNREACHABLE"


class AgencyConnectionSpecError(PermanentError):
    """The connection cannot even be attempted: the configuration itself is unusable."""

    def __init__(self, message: str) -> None:
        super().__init__("agency_frappe_connection", "spec", message)


#: The fields the Agency credential record holds, the same two every customer record holds.
AGENCY_CREDENTIAL_FIELDS = ("api_key", "api_secret")


@dataclass(frozen=True)
class AgencyCredentialPair:
    """The agency's own credential pair, resolved from its one authoritative source.

    `source` names where the pair came from so a report can say it without ever saying the pair:
    ``openbao:<path>`` or ``settings``. The values stay in `SecretStr` and never appear in a
    repr, a log line or a verification report.
    """

    api_key: SecretStr
    api_secret: SecretStr
    source: str

    def __repr__(self) -> str:  # never print a credential
        return f"AgencyCredentialPair(source={self.source!r})"


def resolve_agency_credentials(
    *,
    secret_path: str | None,
    api_key: SecretStr | None,
    api_secret: SecretStr | None,
    reader: SecretReader | None,
) -> AgencyCredentialPair:
    """Resolve the agency's own credential pair from its one authoritative source.

    The contract is deterministic, and every ambiguous or partial state is a refusal rather than
    a guess:

    * a secret path AND a direct pair are both supplied - refused: two sources of truth for one
      credential is how a stale pair survives a rotation;
    * a secret path is supplied - the pair is read through the platform's own OpenBao client
      (the `reader`), whose record must hold both `api_key` and `api_secret` and neither may be
      empty; a missing, unreadable or unauthenticated secret is a refusal, never a fallback;
    * only a direct pair is supplied - it must be complete: half a credential cannot authenticate
      and must not look configured;
    * nothing is supplied - refused: no unrelated or shared credential is ever substituted for
      the agency's own.

    Nothing in a refusal carries a credential value.
    """
    path = (secret_path or "").strip()
    has_key = bool(api_key and api_key.get_secret_value().strip())
    has_secret = bool(api_secret and api_secret.get_secret_value().strip())
    has_direct = has_key or has_secret
    if path and has_direct:
        raise AgencyConnectionSpecError(
            "the agency_frappe section names both an OpenBao secret path and a direct "
            "credential pair; exactly one authoritative source is allowed. Remove one of them."
        )
    if path:
        if reader is None:
            raise AgencyConnectionSpecError(
                f"the agency_frappe section names the OpenBao secret path {path!r} for its "
                "credential, and no OpenBao client was supplied to read it; the credential is "
                "not resolved by falling back to anything else"
            )
        try:
            record = reader.read_kv(path)
        except ExternalServiceError as exc:
            raise AgencyConnectionSpecError(
                f"the Agency credential at {path!r} could not be read from OpenBao: {exc.message}"
            ) from exc
        resolved: dict[str, SecretStr] = {}
        for field in AGENCY_CREDENTIAL_FIELDS:
            try:
                value = record.get(field)
            except Exception as exc:  # noqa: BLE001 - a missing field is a refusal
                raise AgencyConnectionSpecError(
                    f"the Agency credential at {path!r} does not hold {field}"
                ) from exc
            if not value.get_secret_value().strip():
                raise AgencyConnectionSpecError(
                    f"the Agency credential at {path!r} holds an empty {field}"
                )
            resolved[field] = SecretStr(value.get_secret_value().strip())
        return AgencyCredentialPair(
            api_key=resolved["api_key"],
            api_secret=resolved["api_secret"],
            source=f"openbao:{path}",
        )
    if has_direct:
        if not (has_key and has_secret):
            missing = "api_secret" if has_key else "api_key"
            raise AgencyConnectionSpecError(
                f"the agency_frappe section holds only a partial direct credential (no "
                f"{missing}); a credential that cannot authenticate is a refusal, not a "
                "configuration"
            )
        assert api_key is not None and api_secret is not None  # for the type checker
        return AgencyCredentialPair(
            api_key=SecretStr(api_key.get_secret_value().strip()),
            api_secret=SecretStr(api_secret.get_secret_value().strip()),
            source="settings",
        )
    raise AgencyConnectionSpecError(
        "the agency_frappe section holds no credential: set "
        "FINPLAT_AGENCY_FRAPPE__SECRET_PATH (resolved from the platform's OpenBao connection) or "
        "a complete FINPLAT_AGENCY_FRAPPE__API_KEY/API_SECRET pair"
    )



@dataclass(frozen=True)
class AgencyConnectionSpec:
    """One explicit Agency connection: the URL, the identity, the Company, the versions.

    ``api_key``/``api_secret`` are the designated integration account's Frappe API key and
    secret, resolved from the platform's existing secret design. They never appear in a repr, a
    report or a log line: the dataclass prints only the non-secret facts.
    """

    base_url: str
    integration_user: str
    company: str
    api_key: SecretStr
    api_secret: SecretStr
    #: The exact versions the Agency lock requires, by app name: frappe, erpnext, crm and the
    #: locked extension. A Site answering with anything else is incompatible, not connected.
    expected_versions: Mapping[str, str]
    #: Plain HTTP is permitted only for an explicitly configured local or disposable acceptance
    #: topology, and only against a loopback host. Everything else must answer HTTPS.
    allow_loopback_http: bool = False

    def __repr__(self) -> str:  # never print a credential
        return (
            f"AgencyConnectionSpec(base_url={self.base_url!r}, "
            f"integration_user={self.integration_user!r}, company={self.company!r}, "
            f"expected_versions={dict(self.expected_versions)!r}, "
            f"allow_loopback_http={self.allow_loopback_http!r})"
        )

    def __post_init__(self) -> None:
        problems: list[str] = []
        for label, value in (
            ("base_url", self.base_url),
            ("integration_user", self.integration_user),
            ("company", self.company),
        ):
            if not value.strip():
                problems.append(f"the Agency connection needs a {label}")
        for label, value in (("api_key", self.api_key), ("api_secret", self.api_secret)):
            if not value.get_secret_value().strip():
                problems.append(f"the Agency connection needs an {label}")
        if not problems:
            problems.extend(self._url_problems(self.base_url))
        if not problems and not self.expected_versions:
            problems.append("the Agency connection needs the lock's expected app versions")
        if problems:
            raise AgencyConnectionSpecError("; ".join(problems))

    def _url_problems(self, url: str) -> list[str]:
        parsed = urlsplit((url or "").strip())
        scheme = parsed.scheme.lower()
        if scheme not in {"https", "http"}:
            return [
                f"the Agency Site URL must be https or loopback http, not {scheme or 'no scheme'}"
            ]
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            return ["the Agency Site URL must be a root URL without credentials or a query"]
        if parsed.path not in ("", "/"):
            return ["the Agency Site URL must be a root URL without a path"]
        host = parsed.hostname or ""
        if not host:
            return ["the Agency Site URL names no host"]
        if scheme == "http" and not (
            self.allow_loopback_http and host in LOOPBACK_HOSTS
        ):
            return [
                "the Agency Site must be reached over https outside the explicitly configured "
                f"loopback acceptance topology (host {host!r} is not loopback)"
            ]
        return []


@dataclass(frozen=True)
class AgencyConnectionCheck:
    """One verification step: its name, whether it passed, and what it established."""

    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class AgencyConnectionVerification:
    """The connection's state, the checks that established it, and the facts it verified."""

    status: AgencyConnectionStatus
    checks: tuple[AgencyConnectionCheck, ...] = field(default_factory=tuple)
    #: The non-secret facts a verification established. Absent when not established.
    identity: str = ""
    app_versions: dict[str, str] = field(default_factory=dict[str, str])
    company: str = ""
    native_gate_closed: bool | None = None
    crm_settings: dict[str, Any] = field(default_factory=dict[str, Any])
    permissions: dict[str, dict[str, bool]] = field(default_factory=dict[str, dict[str, bool]])

    @property
    def connected(self) -> bool:
        return self.status is AgencyConnectionStatus.CONNECTED

    def as_dict(self) -> dict[str, Any]:
        """The report an operator reads. No credential appears anywhere in it."""
        return {
            "status": self.status.value,
            "checks": [
                {"name": check.name, "ok": check.ok, "detail": check.detail}
                for check in self.checks
            ],
            "identity": self.identity,
            "app_versions": dict(self.app_versions),
            "company": self.company,
            "native_gate_closed": self.native_gate_closed,
            "crm_settings": dict(self.crm_settings),
            "permissions": {
                doctype: dict(answer) for doctype, answer in self.permissions.items()
            },
        }


class _AgencyConnectionClient(FrappeClient):
    """The read-only client the verification uses. Private to this module.

    It is the platform's existing Frappe client, narrowed: every request must be a GET, every
    request authorizes the agency's own read operation before it is sent, and the write and submit
    operations are absent by construction (``None``), so no code path can reach a write route
    through this client even by reaching it directly.
    """

    service = "agency_frappe_connection"
    READ_OPERATION = AGENCY_READ_OPERATION
    # No write operation exists on this client: the base class resolves an absent operation to
    # `UnsupportedOperation`, so a write is refused by construction rather than by convention.
    WRITE_OPERATION = None  # type: ignore[assignment]
    GL_READ_OPERATION = AGENCY_READ_OPERATION
    SUBMIT_OPERATION = None

    def request(  # type: ignore[override]
        self, method: str, path: str, **kw: Any
    ) -> Any:
        if str(method).upper() != "GET":
            raise AgencyConnectionSpecError(
                "the Agency connection check is read-only; it never sends a mutating request"
            )
        # Every request authorizes the agency's read operation at the choke point, exactly the
        # way the agency transport does, so a caller who reaches this client directly is
        # authorized exactly as the checks are.
        self._authorize(self.READ_OPERATION)
        return super().request(method, path, idempotent=True, **kw)


def _connection_authorizer(spec: AgencyConnectionSpec) -> AgencyAuthorizer:
    """The authorization boundary the check acts within.

    An agency actor with the internal-operations grant and nothing else: the check reads the
    agency Site's own records and never carries any customer authority, exactly like the readiness
    probe's boundary.
    """
    actor = ActorContext(
        actor_id="agency-connection-verification",
        kind=ActorKind.COMPANY_AGENT,
        granted=frozenset({Permission.INTERNAL_OPERATIONS}),
    )
    return AgencyAuthorizer(
        AgencyContext(actor=actor, site=spec.base_url, company=spec.company)
    )


def describe_connection(spec: AgencyConnectionSpec | None) -> AgencyConnectionVerification:
    """State the connection's configuration without contacting the Site.

    A missing or unusable specification is ``NOT_CONFIGURED`` - reported, never papered over as a
    verification failure against a Site that was never asked. A complete specification that has
    not been verified yet is ``CONFIGURED_NOT_VERIFIED``.
    """
    if spec is None:
        return AgencyConnectionVerification(
            status=AgencyConnectionStatus.NOT_CONFIGURED,
            checks=(
                AgencyConnectionCheck(
                    "configuration",
                    False,
                    "no Agency connection is configured: base URL, integration user, Company, "
                    "credential and the lock's expected versions are required",
                ),
            ),
        )
    return AgencyConnectionVerification(
        status=AgencyConnectionStatus.CONFIGURED_NOT_VERIFIED,
        checks=(
            AgencyConnectionCheck(
                "configuration",
                True,
                "the Agency connection is configured and has not been verified yet",
            ),
        ),
    )



def _fail(
    status: AgencyConnectionStatus,
    name: str,
    detail: str,
    facts: dict[str, Any],
) -> AgencyConnectionVerification:
    return AgencyConnectionVerification(
        status=status,
        checks=(AgencyConnectionCheck(name, False, detail[:400]),),
        **facts,
    )


def _failure_status(
    exc: ExternalServiceError,
    *,
    missing: AgencyConnectionStatus = AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
) -> AgencyConnectionStatus:
    """Classify one transport failure into the connection's status model.

    Authentication and authorization answers are permanent and are never retried or reclassified:
    a rejected credential is not a permission refusal, and neither is a network failure. A
    missing endpoint is classified by the check that asked, because the same 404 means an absent
    app on one route and an absent Company on another. Everything else that is not retryable is a
    Site that answered outside the contract's shape.
    """
    if isinstance(exc, AuthenticationError):
        return AgencyConnectionStatus.AUTHENTICATION_FAILED
    if isinstance(exc, ForbiddenError):
        return AgencyConnectionStatus.AUTHORIZATION_FAILED
    if isinstance(exc, NotFoundError):
        return missing
    if isinstance(exc, TransientError) or exc.retryable:
        return AgencyConnectionStatus.UNREACHABLE
    return AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH


def _get_message(
    connection: _AgencyConnectionClient,
    path: str,
    *,
    operation: str,
) -> Any:
    """One GET to a whitelisted method route, parsed to its ``message`` payload."""
    response = connection.request("GET", path)
    body = json_body(response, service="agency_frappe_connection", operation=operation)
    return cast("Mapping[str, Any]", body).get("message") if isinstance(body, Mapping) else None


def _mapping(value: object) -> Mapping[str, Any] | None:
    return cast("Mapping[str, Any]", value) if isinstance(value, Mapping) else None


def agency_connection_spec_from_settings(
    settings: Any,
    expected_versions: Mapping[str, str],
    *,
    allow_loopback_http: bool = False,
    reader: SecretReader | None = None,
) -> AgencyConnectionSpec:
    """Build the connection spec from the platform's own Agency settings section.

    The section is the platform's existing agency connection configuration - its URL, its
    Company, the integration account it acts as and its credential - resolved from the
    environment or the secret manager exactly as every other integration resolves its own. When
    the section names an OpenBao secret path, the credential pair is resolved through the supplied
    `reader` (the platform's own OpenBao client), so the Agency credential is read from OpenBao
    on the connection-construction path rather than existing as an unused option. The expected
    versions come from the Agency lock, so the check never trusts a version it was not given. A
    section without the integration user is refused: a connection that does not name the identity
    it acts as cannot be verified as that identity.
    """
    section = getattr(settings, "agency_frappe", None)
    if section is None:
        raise AgencyConnectionSpecError(
            "the platform settings carry no agency_frappe section, so there is no Agency "
            "connection to verify"
        )
    base_url = (getattr(section, "base_url", None) or "").strip()
    integration_user = (getattr(section, "integration_user", None) or "").strip()
    company = (getattr(section, "company", None) or "").strip()
    if not integration_user:
        raise AgencyConnectionSpecError(
            "the agency_frappe section does not name the designated integration user, so the "
            "credential's identity cannot be verified"
        )
    credentials = resolve_agency_credentials(
        secret_path=getattr(section, "secret_path", None),
        api_key=getattr(section, "api_key", None),
        api_secret=getattr(section, "api_secret", None),
        reader=reader,
    )
    return AgencyConnectionSpec(
        base_url=base_url,
        integration_user=integration_user,
        company=company,
        api_key=credentials.api_key,
        api_secret=credentials.api_secret,
        expected_versions=expected_versions,
        allow_loopback_http=allow_loopback_http,
    )


def verify_agency_connection(
    spec: AgencyConnectionSpec,
    *,
    client: _AgencyConnectionClient | None = None,
) -> AgencyConnectionVerification:
    """Verify the Agency connection through authenticated, read-only requests, or refuse it.

    The checks run in a fixed order and the first failure decides the status: authentication and
    identity, the version contract, the extension's installed version, the Site-side integration
    authority and this credential's permission answers, the Company, the native Customer-creation
    gate, and the persisted CRM integration settings. Nothing is claimed that the Site did not
    answer, and the origin claim is never invoked.
    """
    facts: dict[str, Any] = {}

    connection = client or _AgencyConnectionClient(
        spec.base_url,
        api_key=spec.api_key,
        api_secret=spec.api_secret,
        authorizer=_connection_authorizer(spec),
    )

    # 1. Authentication and identity: the Site's own answer about who this credential is.
    try:
        identity_answer = _get_message(connection, LOGGED_USER_PATH, operation="identity")
    except ExternalServiceError as exc:
        return _fail(
            _failure_status(exc, missing=AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH),
            "identity",
            f"the Site did not answer the identity check: {exc}",
            facts,
        )
    identity = str(identity_answer or "")
    facts["identity"] = identity
    if identity != spec.integration_user:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "identity",
            f"the credential authenticates as {identity or 'no identity'!r}, not the designated "
            f"integration user {spec.integration_user!r}",
            facts,
        )
    identity_check = AgencyConnectionCheck(
        "identity", True, f"authenticated as the designated integration user {identity!r}"
    )

    # 2. The version contract: the running apps against the Agency lock.
    try:
        versions_answer = _get_message(connection, APP_VERSIONS_PATH, operation="versions")
    except ExternalServiceError as exc:
        return _fail(
            _failure_status(exc, missing=AgencyConnectionStatus.INCOMPATIBLE_VERSION),
            "versions",
            f"the Site did not answer the version contract: {exc}",
            facts,
        )
    if not isinstance(versions_answer, Mapping):
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "versions",
            "the Site's version answer was not an object",
            facts,
        )
    app_versions: dict[str, str] = {}
    for app, answer in cast("Mapping[str, Any]", versions_answer).items():
        version = ""
        if isinstance(answer, Mapping):
            version = str(cast("Mapping[str, object]", answer).get("version") or "")
        app_versions[str(app)] = version
    facts["app_versions"] = dict(app_versions)
    for app, expected in spec.expected_versions.items():
        if app not in app_versions:
            return _fail(
                AgencyConnectionStatus.INCOMPATIBLE_VERSION,
                "versions",
                f"the Site does not report the required app {app!r} as installed",
                facts,
            )
        if app_versions[app] != expected:
            return _fail(
                AgencyConnectionStatus.INCOMPATIBLE_VERSION,
                "versions",
                f"the Site reports {app} {app_versions[app] or 'an unknown version'!r}; the "
                f"Agency lock requires {expected!r}",
                facts,
            )
    versions_check = AgencyConnectionCheck(
        "versions",
        True,
        "the running apps match the Agency lock: "
        + ", ".join(f"{app} {app_versions[app]}" for app in sorted(app_versions)),
    )

    # 3. The locked extension's installed version, from its own read-only endpoint.
    try:
        extension_answer = _get_message(
            connection, EXTENSION_VERSION_PATH, operation="extension version"
        )
    except ExternalServiceError as exc:
        return _fail(
            _failure_status(exc, missing=AgencyConnectionStatus.INCOMPATIBLE_VERSION),
            "extension",
            f"the Site did not answer the extension's version endpoint: {exc}",
            facts,
        )
    extension_document = _mapping(extension_answer)
    extension_version = (
        str(extension_document.get("version") or "") if extension_document is not None else ""
    )
    expected_extension = spec.expected_versions.get(EXTENSION_APP, "")
    if extension_version != expected_extension:
        return _fail(
            AgencyConnectionStatus.INCOMPATIBLE_VERSION,
            "extension",
            f"the Site's {EXTENSION_APP} is {extension_version or 'an unknown version'!r}; the "
            f"Agency lock requires {expected_extension!r}",
            facts,
        )
    extension_check = AgencyConnectionCheck(
        "extension",
        True,
        f"{EXTENSION_APP} {extension_version} is installed on the Site",
    )

    # 4. The Site-side integration authority: the extension answers the allowlist boundary and
    #    this credential's own permission facts. A caller outside the allowlist is refused here.
    try:
        authority_answer = _get_message(
            connection, CONNECTION_FACTS_PATH, operation="connection facts"
        )
    except ExternalServiceError as exc:
        status = _failure_status(exc)
        if isinstance(exc, ForbiddenError):
            detail = (
                f"the credential is refused by the Site-side integration authority: {exc}. The "
                "account is not one of the Site's configured integration accounts"
            )
        else:
            detail = f"the Site did not answer the connection facts: {exc}"
        return _fail(status, "integration authority", detail, facts)
    authority_document = _mapping(authority_answer)
    if authority_document is None:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "integration authority",
            "the Site's connection-facts answer was not an object",
            facts,
        )
    facts_user = str(authority_document.get("user") or "")
    if facts_user != spec.integration_user:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "integration authority",
            f"the Site's connection facts name {facts_user or 'no user'!r}, not the designated "
            f"integration user {spec.integration_user!r}",
            facts,
        )
    permissions_answer = _mapping(authority_document.get("permissions"))
    if permissions_answer is None:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "integration authority",
            "the Site's connection-facts answer carries no permission object",
            facts,
        )
    permission_facts: dict[str, dict[str, bool]] = {}
    for doctype, answer in permissions_answer.items():
        permission_answer = _mapping(answer)
        if permission_answer is None:
            return _fail(
                AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
                "integration authority",
                f"the permission answer for {doctype!r} was not an object",
                facts,
            )
        permission_facts[str(doctype)] = {
            str(ptype): bool(granted)
            for ptype, granted in permission_answer.items()
        }
    facts["permissions"] = permission_facts
    missing_permissions = [
        f"{doctype}.{ptype}"
        for doctype, ptype in REQUIRED_PERMISSIONS
        if not permission_facts.get(doctype, {}).get(ptype)
    ]
    if missing_permissions:
        return _fail(
            AgencyConnectionStatus.AUTHORIZATION_FAILED,
            "integration authority",
            "this credential is missing the required permissions: "
            + ", ".join(missing_permissions),
            facts,
        )
    authority_check = AgencyConnectionCheck(
        "integration authority",
        True,
        "the credential is one of the Site's configured integration accounts and holds "
        "Customer write and CRM Deal read",
    )

    # 5. The configured Company exists on the Site.
    try:
        company_document = _read_resource(connection, COMPANY_DOCTYPE, spec.company)
    except ExternalServiceError as exc:
        status = _failure_status(exc)
        detail = f"the Site did not answer the Company check: {exc}"
        if isinstance(exc, ForbiddenError):
            detail = f"this credential may not read the Company it is configured for: {exc}"
        elif isinstance(exc, NotFoundError):
            detail = (
                f"the configured Agency Company {spec.company!r} does not exist on the Site"
            )
        return _fail(status, "company", detail, facts)
    if company_document is None:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "company",
            "the Site's Company answer was not a document object",
            facts,
        )
    facts["company"] = str(company_document.get("name") or "")
    company_check = AgencyConnectionCheck(
        "company", True, f"the configured Agency Company {spec.company!r} exists on the Site"
    )

    # 6. ERPNext's native Customer-creation gate stays closed.
    try:
        gate_document = _read_single(connection, CRM_SETTINGS_DOCTYPE)
    except ExternalServiceError as exc:
        status = _failure_status(exc)
        detail = f"the Site did not answer the native gate check: {exc}"
        if isinstance(exc, ForbiddenError):
            detail = f"this credential may not read ERPNext's CRM Settings: {exc}"
        return _fail(status, "native gate", detail, facts)
    if gate_document is None:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "native gate",
            "the Site's CRM Settings answer was not a document object",
            facts,
        )
    gate_value = gate_document.get(ERPNEXT_CRM_SYNC_FIELD)
    if ERPNEXT_CRM_SYNC_FIELD not in gate_document or _as_int(gate_value) != 0:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "native gate",
            "ERPNext's native CRM Customer-creation gate "
            f"({ERPNEXT_CRM_SYNC_FIELD}) is {gate_value!r} instead of clear: the platform is the "
            "only Customer-creation authority",
            facts,
        )
    facts["native_gate_closed"] = True
    gate_check = AgencyConnectionCheck(
        "native gate",
        True,
        "ERPNext's native CRM Customer-creation gate is closed",
    )

    # 7. The persisted CRM integration settings match the approved configuration.
    try:
        settings_document = _read_single(connection, ERPNEXT_CRM_SETTINGS_DOCTYPE)
    except ExternalServiceError as exc:
        status = _failure_status(exc)
        detail = f"the Site did not answer the CRM settings check: {exc}"
        if isinstance(exc, ForbiddenError):
            detail = f"this credential may not read the ERPNext CRM Settings: {exc}"
        return _fail(status, "crm settings", detail, facts)
    if settings_document is None:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "crm settings",
            "the Site's ERPNext CRM Settings answer was not a document object",
            facts,
        )
    actual_settings: dict[str, Any] = {
        name: _as_int(settings_document.get(name)) for name in APPROVED_CRM_SETTINGS
    }
    actual_settings["erpnext_company"] = str(settings_document.get("erpnext_company") or "")
    facts["crm_settings"] = dict(actual_settings)
    mismatched = [
        name
        for name, expected in APPROVED_CRM_SETTINGS.items()
        if actual_settings[name] != expected
    ]
    if actual_settings["erpnext_company"] != spec.company:
        mismatched.append("erpnext_company")
    if mismatched:
        return _fail(
            AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
            "crm settings",
            "the persisted ERPNext CRM Settings disagree with the approved configuration on "
            + ", ".join(mismatched)
            + f" (erpnext_company={actual_settings['erpnext_company']!r})",
            facts,
        )
    settings_check = AgencyConnectionCheck(
        "crm settings",
        True,
        "the ERPNext CRM integration settings match the approved configuration",
    )

    return AgencyConnectionVerification(
        status=AgencyConnectionStatus.CONNECTED,
        checks=(
            identity_check,
            versions_check,
            extension_check,
            authority_check,
            company_check,
            gate_check,
            settings_check,
        ),
        identity=identity,
        app_versions=app_versions,
        company=spec.company,
        native_gate_closed=True,
        crm_settings=dict(actual_settings),
        permissions=permission_facts,
    )


def _read_resource(
    connection: _AgencyConnectionClient, doctype: str, name: str
) -> Mapping[str, Any] | None:
    """Read one document through its resource route, or raise the transport's error."""
    response = connection.request(
        "GET", f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
    )
    body = json_body(response, service="agency_frappe_connection", operation=f"read {doctype}")
    if not isinstance(body, Mapping):
        raise MalformedResponse(
            "agency_frappe_connection", f"read {doctype}", "the answer was not an object"
        )
    return _mapping(cast("Mapping[str, Any]", body).get("data"))


def _read_single(
    connection: _AgencyConnectionClient, doctype: str
) -> Mapping[str, Any] | None:
    """Read one singleton document through its resource route, or raise the transport's error."""
    return _read_resource(connection, doctype, doctype)


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


__all__ = [
    "AGENCY_CREDENTIAL_FIELDS",
    "AGENCY_READ_OPERATION",
    "APPROVED_CRM_SETTINGS",
    "AgencyConnectionCheck",
    "AgencyConnectionSpec",
    "AgencyConnectionSpecError",
    "AgencyConnectionStatus",
    "AgencyConnectionVerification",
    "AgencyCredentialPair",
    "REQUIRED_PERMISSIONS",
    "agency_connection_spec_from_settings",
    "describe_connection",
    "resolve_agency_credentials",
    "verify_agency_connection",
]
