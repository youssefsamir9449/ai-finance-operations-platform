"""Configuration loading and environment safety checks.

Every integration is optional at the type level and required at the deployment level: a
production process refuses to start when a dependency it needs is not configured, rather than
failing on the first request.
"""

from __future__ import annotations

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
    key/secret held in OpenBao, never an employee account and never an Administrator. See
    docs/integrations/frappe-crm.md and docs/architecture/architecture-decisions/ADR-0015.
    """

    base_url: str | None = None
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None
    api_version: Literal["v1", "v2"] = "v2"
    timeout_seconds: float = Field(default=20.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url, self.api_key, self.api_secret))


class EuronSettings(_Section):
    base_url: str | None = None
    api_key: SecretStr | None = None
    project_id: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url, self.api_key, self.project_id))


class ErpNextSettings(_Section):
    base_url: str | None = None
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None
    #: Which Frappe HTTP API the Site exposes. v2 is the framework's current surface.
    api_version: Literal["v1", "v2"] = "v2"
    timeout_seconds: float = Field(default=20.0, gt=0)

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.base_url, self.api_key, self.api_secret))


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
    host: str = "localhost:7233"
    namespace: str = "finance"
    task_queue: str = "finance-processes"

    def state(self) -> IntegrationState:
        return _state(required=True, values=(self.host,))


@dataclass(frozen=True)
class ReadinessReport:
    """Per-dependency readiness, reported by /readyz and used at startup.

    Two different questions are kept apart. `states` and `required_missing` answer whether this
    deployment is configured; `capabilities` and `capability_missing` answer whether the Site it
    talks to actually has the apps and DocTypes the platform uses. A deployment is ready only when
    both are satisfied, and a capability probe that was never taken is reported as absent rather
    than assumed to pass.
    """

    environment: str
    states: dict[str, str] = field(default_factory=dict)
    required_missing: tuple[str, ...] = ()
    capabilities: dict[str, str] = field(default_factory=dict)
    capability_missing: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.required_missing and not self.capability_missing

    def as_dict(self) -> dict[str, object]:
        return {
            "status": "ready" if self.ready else "degraded",
            "environment": self.environment,
            "integrations": dict(self.states),
            "required_missing": list(self.required_missing),
            "capabilities": dict(self.capabilities),
            "capability_missing": list(self.capability_missing),
        }


#: Dependencies a deployed process must have. Local and CI runs need none of them.
PRODUCTION_REQUIRED: tuple[str, ...] = (
    "agency_frappe",
    "euron",
    "erpnext",
    "frappe_press",
    "docling",
    "openbao",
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

    agency_frappe: AgencyFrappeSettings = Field(default_factory=AgencyFrappeSettings)
    euron: EuronSettings = Field(default_factory=EuronSettings)
    erpnext: ErpNextSettings = Field(default_factory=ErpNextSettings)
    frappe_press: FrappePressSettings = Field(default_factory=FrappePressSettings)
    docling: DoclingSettings = Field(default_factory=DoclingSettings)
    openbao: OpenBaoSettings = Field(default_factory=OpenBaoSettings)
    temporal: TemporalSettings = Field(default_factory=TemporalSettings)

    def sections(self) -> dict[str, _Section]:
        return {
            "agency_frappe": self.agency_frappe,
            "euron": self.euron,
            "erpnext": self.erpnext,
            "frappe_press": self.frappe_press,
            "docling": self.docling,
            "openbao": self.openbao,
            "temporal": self.temporal,
        }

    def integration_states(self) -> dict[str, IntegrationState]:
        return {name: section.state() for name, section in self.sections().items()}

    def readiness(self) -> ReadinessReport:
        states = self.integration_states()
        required = PRODUCTION_REQUIRED if self.environment in (
            Environment.STAGING,
            Environment.PRODUCTION,
        ) else ()
        missing = tuple(
            name for name in required if states[name] is not IntegrationState.CONFIGURED
        )
        return ReadinessReport(
            environment=self.environment.value,
            states={name: state.value for name, state in states.items()},
            required_missing=missing,
        )

    def validate_for_environment(self) -> None:
        """Fail fast when the configuration would be unsafe for the declared environment."""
        problems: list[str] = []

        if self.log_level.upper() in {"DEBUG", "TRACE"} and self.environment in (
            Environment.STAGING,
            Environment.PRODUCTION,
        ):
            problems.append(
                "debug logging is not allowed outside local development: it risks logging "
                "customer document content"
            )

        for name, section in self.sections().items():
            if section.state() is IntegrationState.INVALID:
                problems.append(f"{name} is partially configured")

        if self.environment in (Environment.STAGING, Environment.PRODUCTION):
            for name, section in self.sections().items():
                base_url = getattr(section, "base_url", None)
                if base_url and not base_url.startswith("https://"):
                    problems.append(f"{name} must use https outside local development")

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
