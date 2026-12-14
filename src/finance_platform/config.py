"""Configuration loading and environment safety checks.

Every integration is optional at the type level and required at the deployment level: a production
process refuses to start when a dependency it needs is not configured, rather than failing on the
first request.

Two credential models are kept apart here, because conflating them is how a shared credential ends up
in production:

* the **agency** Site has one global section, because there is one agency Site, and its credential is
  the agency's own;
* a **customer** Site has no global credential at all. Each customer's Site binding names the OpenBao
  path that holds that customer's key/secret, and the credential is resolved at the trusted execution
  boundary for that customer. `FrappeClientSettings` holds only what is genuinely shared: the API
  version and the timeout.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigurationError(RuntimeError):
    """Raised when the configuration is not safe for the declared environment."""


class Environment(str, Enum):
    LOCAL = "local"
    CI = "ci"
    STAGING = "staging"
    PRODUCTION = "production"


class IntegrationState(str, Enum):
    CONFIGURED = "configured"
    UNCONFIGURED = "unconfigured"
    INVALID = "invalid"


class ReadinessState(str, Enum):
    """What a readiness answer actually established.

    The distinctions matter: "configured" is a statement about this process's settings, "healthy" is
    a statement about a dependency that was actually asked, and "not_probed" is the honest answer when
    nothing was asked. None of them may be reported as another.
    """

    CONFIGURED = "configured"
    NOT_CONFIGURED = "not_configured"
    NOT_PROBED = "not_probed"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    #: The Site has the app, the credential is authenticated, and the DocType is not there.
    CAPABILITY_UNAVAILABLE = "capability_unavailable"
    #: Authenticated, and the Site refused this credential the read.
    PERMISSION_DENIED = "permission_denied"
    #: The probe could not be authorized at all, which is a platform-side problem.
    AUTHORIZATION_UNAVAILABLE = "authorization_unavailable"
    #: The Site answered, and the answer was not the shape the contract requires.
    MALFORMED_RESPONSE = "malformed_response"
    #: The Site did not answer: a timeout, a refused connection, a 5xx.
    SERVICE_UNAVAILABLE = "service_unavailable"
    #: The probe ran and established nothing that can be reported either way.
    NOT_ESTABLISHED = "not_established"


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def state(self) -> IntegrationState:  # pragma: no cover - overridden
        raise NotImplementedError


def _state(*, required: bool, values: tuple[object, ...]) -> IntegrationState:
    present = [v is not None and v != "" for v in values]
    if not any(present):
        return IntegrationState.UNCONFIGURED
    if required and not all(present):
        return IntegrationState.INVALID
    return IntegrationState.CONFIGURED


class AgencyFrappeSettings(_Section):
    """The agency's own Frappe Site, which hosts Frappe CRM and the agency's ERPNext.

    One credential section, not two: CRM and the agency's ERPNext are apps on the same Site, so they
    share the transport, the credential and the failure model, and are separated by typed clients and
    the roles the integration user holds. The credential is a dedicated integration user's API
    key/secret, never an employee account and never an Administrator. See
    docs/integrations/frappe-crm.md and docs/architecture/architecture-decisions/ADR-0015.

    `company` is the agency's legal Company on that Site. It is required, because every agency record
    is created inside a Company and the adapter refuses to guess one.

    The credential itself has exactly one authoritative source. `secret_path` names the OpenBao KV
    path (the platform's own OpenBao connection and authentication) whose record holds the
    `api_key` and `api_secret` fields - the same design every customer binding uses, so the agency's
    own credential is resolved the same way a customer's is. A direct `api_key`/`api_secret` pair in
    the process environment remains supported, but naming both a secret path and a direct pair is
    refused: two sources of truth for one credential is how a stale pair survives a rotation.
    """

    base_url: str | None = None
    #: The OpenBao KV path holding this Site's credential pair, e.g. `platform/agency-frappe`.
    #: When it is set, `api_key`/`api_secret` must not be: one authoritative source only.
    secret_path: str | None = None
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None
    company: str | None = None
    #: The designated integration account this credential belongs to. It is required before the
    #: Agency connection can be *verified* (the verification checks the authenticated identity
    #: equals it), and it is deliberately not part of `state()`: a configured URL, Company and
    #: credential remain a configured-but-unverified connection without it, rather than a half
    #: invalid one.
    integration_user: str | None = None
    #: Direct API credentials are disabled by default in deployed environments. An operator may
    #: enable them only when the deployment's secret-delivery policy explicitly permits direct
    #: environment injection; OpenBao remains the default deployed source.
    allow_direct_credentials: bool = False
    api_version: Literal["v1", "v2"] = "v2"
    timeout_seconds: float = Field(default=20.0, gt=0)

    def _credential_facts(self) -> tuple[bool, bool, bool]:
        has_secret_path = bool((self.secret_path or "").strip())
        has_key = bool(self.api_key and self.api_key.get_secret_value().strip())
        has_secret = bool(self.api_secret and self.api_secret.get_secret_value().strip())
        return has_secret_path, has_key, has_secret

    def credential_source_error(self, *, deployed: bool) -> str | None:
        """Return the Agency credential policy violation without revealing secret values."""
        has_secret_path, has_key, has_secret = self._credential_facts()
        has_direct = has_key or has_secret
        if has_secret_path and has_direct:
            return "Agency credentials name both an OpenBao path and direct values"
        if has_direct and not (has_key and has_secret):
            return "Agency direct credentials require a complete non-empty API Key/API Secret pair"
        if has_secret_path:
            return None
        if has_key and has_secret:
            if deployed and not self.allow_direct_credentials:
                return (
                    "direct Agency credentials are disabled in Staging and Production; configure "
                    "FINPLAT_AGENCY_FRAPPE__SECRET_PATH or explicitly enable the deployment's "
                    "direct-credential policy"
                )
            return None
        return "the Agency integration requires an explicit credential source"

    def state(self) -> IntegrationState:
        has_secret_path, has_key, has_secret = self._credential_facts()
        has_direct = has_key or has_secret
        if not has_secret_path and not has_direct:
            return _state(required=True, values=(self.base_url, self.company))
        # Two sources of truth for one credential is a refusal, not a preference: a section that
        # names a secret path AND carries a direct pair would let a stale pair survive a rotation.
        if has_secret_path and has_direct:
            return IntegrationState.INVALID
        # A partial direct pair is not a credential: an api_key without its api_secret cannot
        # authenticate and must not look configured.
        if has_direct and not (has_key and has_secret):
            return IntegrationState.INVALID
        return _state(required=True, values=(self.base_url, self.company))


class EuronSettings(_Section):
    base_url: str | None = None
    api_key: SecretStr | None = None
    project_id: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url, self.api_key, self.project_id))


class FrappeClientSettings(_Section):
    """Settings shared by every Frappe/ERPNext client. Deliberately credential-free.

    Customer Sites are addressed by their own binding and their own OpenBao secret reference, so a
    global customer URL, API key or API secret is not part of this model and is not accepted here: a
    deployment that sets `FINPLAT_ERPNEXT__API_KEY` is telling the platform to share one credential
    across customers, and it is refused at load time rather than ignored.
    """

    #: Which Frappe HTTP API the Sites expose. v2 is the framework's current surface.
    api_version: Literal["v1", "v2"] = "v2"
    timeout_seconds: float = Field(default=20.0, gt=0)

    def state(self) -> IntegrationState:
        # Nothing has to be supplied: these are defaults every deployment shares.
        return IntegrationState.CONFIGURED


class FrappePressSettings(_Section):
    base_url: str | None = None
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url, self.api_key, self.api_secret))


class DoclingSettings(_Section):
    base_url: str | None = None
    timeout_seconds: float = Field(default=120.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url,))


class OpenBaoSettings(_Section):
    base_url: str | None = None
    token: SecretStr | None = None
    kv_mount: str = "secret"
    timeout_seconds: float = Field(default=10.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url, self.token))


class TemporalSettings(_Section):
    """The finance process engine's connection.

    `host` has no default. A default of `localhost:7233` would let a production deployment look
    configured while pointing at nothing, so it has to be stated. A stated host is still only a
    statement about configuration: reachability is established by the readiness probe, never by the
    presence of this value.
    """

    host: str | None = None
    namespace: str = "finance"
    task_queue: str = "finance-processes"
    connect_timeout_seconds: float = Field(default=5.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.host,))


@dataclass(frozen=True)
class ReadinessReport:
    """Per-dependency readiness, reported by /readyz and used at startup.

    Three different questions are kept apart:

    * `states` and `required_missing` answer whether this deployment is configured;
    * `capabilities`, `capability_missing` and `probe` answer whether the Sites it talks to actually
      have the apps and DocTypes the platform uses, and whether that question was asked at all;
    * `dependencies` and `dependency_missing` answer whether a dependency that has no DocTypes of its
      own - Temporal - actually answered.

    A deployment is ready only when every applicable question was asked and answered well. A
    capability probe that was never taken is reported as `not_probed`, and outside local development
    that alone makes the deployment not ready.

    `unverified` lists what this endpoint deliberately does not prove: per-customer Site capability,
    write and submit permissions, and operation authorization. Those stay release gates, and saying so
    here is the difference between an honest readiness answer and a false one.
    """

    environment: str
    states: dict[str, str] = field(default_factory=dict[str, str])
    required_missing: tuple[str, ...] = ()
    capabilities: dict[str, str] = field(default_factory=dict[str, str])
    capability_reasons: dict[str, str] = field(default_factory=dict[str, str])
    capability_details: dict[str, str] = field(default_factory=dict[str, str])
    capability_missing: tuple[str, ...] = ()
    dependencies: dict[str, str] = field(default_factory=dict[str, str])
    dependency_missing: tuple[str, ...] = ()
    probe: str = ReadinessState.NOT_PROBED.value
    capability_probe_required: bool = False
    unverified: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        if self.required_missing or self.capability_missing or self.dependency_missing:
            return False
        if self.capability_probe_required and self.probe != ReadinessState.HEALTHY.value:
            return False
        return True

    @property
    def scope(self) -> str:
        return (
            "configuration_and_capabilities"
            if self.probe == ReadinessState.HEALTHY.value
            else "configuration_only"
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "status": "ready" if self.ready else "degraded",
            "environment": self.environment,
            "scope": self.scope,
            "integrations": dict(self.states),
            "required_missing": list(self.required_missing),
            "capabilities": dict(self.capabilities),
            "capability_reasons": dict(self.capability_reasons),
            "capability_details": dict(self.capability_details),
            "capability_missing": list(self.capability_missing),
            "capabilities_probed": self.probe,
            "dependencies": dict(self.dependencies),
            "dependency_missing": list(self.dependency_missing),
            "unverified": list(self.unverified),
        }


#: Dependencies a deployed process must have. Local and CI runs need none of them.
#:
#: Customer ERPNext is deliberately absent: there is no global customer credential or URL to require.
#: Each customer's Site is reached through that customer's own binding and secret reference.
PRODUCTION_REQUIRED: tuple[str, ...] = (
    "agency_frappe",
    "euron",
    "frappe_press",
    "docling",
    "openbao",
    "temporal",
)

#: What a readiness probe of the global integrations cannot establish. Kept in one place so the
#: documentation, the endpoint and the release gates say the same thing.
READINESS_UNVERIFIED: tuple[str, ...] = (
    "per-customer Purchase Invoice complete-match capability and its real Site-side authorization contract",
    "write, submit and cancel permission of the integration users",
    "operation authorization on the Sites (a read-only DocType probe proves no write permission)",
    "live end-to-end behaviour against a real Frappe, ERPNext or Temporal deployment",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FINPLAT_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        frozen=True,
    )

    environment: Environment = Environment.LOCAL
    service_name: str = "finance-platform"
    log_level: str = "INFO"
    #: Where the durable idempotency records live. Required outside local development: without it
    #: external writes are refused rather than performed without a record.
    idempotency_db_path: str | None = None
    #: Where the durable approval records live. Required outside local development: without it an
    #: approval cannot be recorded, and a submission cannot be authorized.
    approvals_db_path: str | None = None
    #: Where the durable customer registry lives. Required outside local development: without it the
    #: worker has no customer bindings and would authorize nothing.
    registry_db_path: str | None = None

    agency_frappe: AgencyFrappeSettings = Field(default_factory=AgencyFrappeSettings)
    euron: EuronSettings = Field(default_factory=EuronSettings)
    frappe_client: FrappeClientSettings = Field(default_factory=FrappeClientSettings)
    frappe_press: FrappePressSettings = Field(default_factory=FrappePressSettings)
    docling: DoclingSettings = Field(default_factory=DoclingSettings)
    openbao: OpenBaoSettings = Field(default_factory=OpenBaoSettings)
    temporal: TemporalSettings = Field(default_factory=TemporalSettings)

    def sections(self) -> dict[str, _Section]:
        """The integration sections, one per dependency. Shared client settings are not one."""
        return {
            "agency_frappe": self.agency_frappe,
            "euron": self.euron,
            "frappe_press": self.frappe_press,
            "docling": self.docling,
            "openbao": self.openbao,
            "temporal": self.temporal,
        }

    @property
    def requires_capability_probe(self) -> bool:
        return self.environment in (Environment.STAGING, Environment.PRODUCTION)

    def integration_states(self) -> dict[str, IntegrationState]:
        states = {name: section.state() for name, section in self.sections().items()}
        if self.environment in (Environment.STAGING, Environment.PRODUCTION):
            # Agency is a required deployed integration: no URL/Company-only pseudo-configuration
            # may leave the worker's Agency-key separation check disabled. Direct credentials are
            # opt-in by a separate deployment policy; a secret path also requires OpenBao itself.
            source_error = self.agency_frappe.credential_source_error(deployed=True)
            identity_missing = not (self.agency_frappe.integration_user or "").strip()
            if (
                source_error
                or identity_missing
                or self.agency_frappe.state() is not IntegrationState.CONFIGURED
            ):
                states["agency_frappe"] = IntegrationState.INVALID
            elif (
                (self.agency_frappe.secret_path or "").strip()
                and self.openbao.state() is not IntegrationState.CONFIGURED
            ):
                states["agency_frappe"] = IntegrationState.INVALID
        return states

    def _invalid_detail(self, name: str) -> str:
        """The specific reason an integration state is invalid, when one can be named safely."""
        if name != "agency_frappe":
            return ""
        deployed = self.environment in (Environment.STAGING, Environment.PRODUCTION)
        reason = self.agency_frappe.credential_source_error(deployed=deployed)
        if reason:
            return f": {reason}"
        if not (self.agency_frappe.integration_user or "").strip():
            return ": the Agency integration user is not configured"
        return ""

    def readiness(self) -> ReadinessReport:
        states = self.integration_states()
        required = PRODUCTION_REQUIRED if self.requires_capability_probe else ()
        missing = tuple(
            name for name in required if states[name] is not IntegrationState.CONFIGURED
        )
        return ReadinessReport(
            environment=self.environment.value,
            states={name: state.value for name, state in states.items()},
            required_missing=missing,
            capability_probe_required=self.requires_capability_probe,
            unverified=READINESS_UNVERIFIED,
        )

    def validate_for_environment(self) -> None:
        """Fail fast when the configuration would be unsafe for the declared environment."""
        problems: list[str] = []

        # A global customer credential is not part of this model. Rather than ignore the variables a
        # previous deployment may still set, they are refused: silently ignoring them is how a shared
        # credential stays in an environment file long after the code stopped using it.
        retired = sorted(
            name for name in os.environ if name.startswith("FINPLAT_ERPNEXT__")
        )
        if retired:
            problems.append(
                "customer ERPNext credentials are resolved per customer from OpenBao, not from "
                "global settings: remove " + ", ".join(retired)
            )

        if self.log_level.upper() in {"DEBUG", "TRACE"} and self.environment in (
            Environment.STAGING,
            Environment.PRODUCTION,
        ):
            problems.append(
                "debug logging is not allowed outside local development: it risks logging "
                "customer document content"
            )

        for name, state in self.integration_states().items():
            if state is IntegrationState.INVALID:
                # Name the actual violation: "violates its deployment policy" alone leaves the
                # operator guessing which rule failed, and the Agency credential rules are the
                # ones a deployment most often gets wrong.
                problems.append(
                    f"{name} is partially configured or violates its deployment policy"
                    + self._invalid_detail(name)
                )

        if self.environment in (Environment.STAGING, Environment.PRODUCTION):
            for name, section in self.sections().items():
                base_url = getattr(section, "base_url", None)
                if base_url and not base_url.startswith("https://"):
                    problems.append(f"{name} must use https outside local development")

        if self.environment in (Environment.STAGING, Environment.PRODUCTION):
            if not self.idempotency_db_path:
                problems.append(
                    "no durable idempotency store is configured: external writes would have no "
                    "record and are refused"
                )
            if not self.approvals_db_path:
                problems.append(
                    "no durable approval store is configured: a financial approval could not be "
                    "recorded and a submission could not be authorized"
                )
            if not self.registry_db_path:
                problems.append(
                    "no durable customer registry is configured: the worker would run with no "
                    "customer bindings and could authorize nothing"
                )

        report = self.readiness()
        if report.required_missing:
            problems.append(
                "required integrations are not configured: " + ", ".join(report.required_missing)
            )

        if problems:
            raise ConfigurationError("; ".join(problems))


def load_settings(**overrides: object) -> Settings:
    """Load settings from the environment, with optional explicit overrides for tests."""
    settings = Settings(**overrides)  # type: ignore[arg-type]
    settings.validate_for_environment()
    return settings
