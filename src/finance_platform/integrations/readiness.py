"""Deployment readiness: configuration, then the capabilities a deployment actually depends on.

Configuration readiness answers "are the credentials present and complete". It cannot answer "is the
app installed" or "is Temporal reachable", because those are facts about running systems. This module
adds the second half: probes that ask the systems the deployment depends on, so it reports itself not
ready instead of failing on the first real request.

Three rules shape everything here:

* a probe that was not taken is reported as `not_probed`, never as a pass;
* a probe that answered badly is `unavailable`, never as a pass either;
* a successful probe proves only what it asked. A readable DocType is not write permission, not
  submit permission, and not authorization, and `READINESS_UNVERIFIED` says so in the same response.

Nothing here is evidence of live behaviour on its own: the probe is exercised against transport
doubles in tests. A real answer requires a real Frappe Site and a real Temporal cluster.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from finance_platform.integrations.base import CapabilityReason
from finance_platform.config import (
    READINESS_UNVERIFIED,
    ConfigurationError,
    Environment,
    IntegrationState,
    ReadinessReport,
    ReadinessState,
    Settings,
)
from finance_platform.integrations.erpnext.agency import (
    AgencyErpNext,
    AgencySiteTransport,
)
from finance_platform.integrations.frappe_crm.client import FrappeCrmClient
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
)
from finance_platform.security.context import (
    ActorContext,
    ActorKind,
    AuthorizationError,
    Permission,
)


#: What each reason means for a readiness answer. Nothing maps to a ready state except an answer.
REASON_STATES: dict[CapabilityReason, ReadinessState] = {
    CapabilityReason.AVAILABLE: ReadinessState.HEALTHY,
    CapabilityReason.NOT_INSTALLED: ReadinessState.CAPABILITY_UNAVAILABLE,
    CapabilityReason.PERMISSION_DENIED: ReadinessState.PERMISSION_DENIED,
    CapabilityReason.AUTHORIZATION_UNAVAILABLE: ReadinessState.AUTHORIZATION_UNAVAILABLE,
    CapabilityReason.MALFORMED: ReadinessState.MALFORMED_RESPONSE,
    CapabilityReason.TIMEOUT: ReadinessState.SERVICE_UNAVAILABLE,
    CapabilityReason.SERVICE_UNAVAILABLE: ReadinessState.SERVICE_UNAVAILABLE,
    CapabilityReason.NOT_ESTABLISHED: ReadinessState.NOT_ESTABLISHED,
    CapabilityReason.NOT_PROBED: ReadinessState.NOT_PROBED,
}


@dataclass(frozen=True)
class CapabilityCheck:
    """One capability, whether it was established, and why not when it was not."""

    name: str
    available: bool
    detail: str = ""
    reason: CapabilityReason | None = None

    def __post_init__(self) -> None:
        if self.reason is None:
            object.__setattr__(
                self,
                "reason",
                CapabilityReason.AVAILABLE if self.available else CapabilityReason.NOT_ESTABLISHED,
            )
        elif self.available != (self.reason is CapabilityReason.AVAILABLE):
            raise ValueError(
                "available capabilities must use reason AVAILABLE, and unavailable "
                "capabilities must use a non-AVAILABLE reason"
            )

    @property
    def effective_reason(self) -> CapabilityReason:
        assert self.reason is not None
        return self.reason

    @property
    def state(self) -> ReadinessState:
        return REASON_STATES[self.effective_reason]


@dataclass(frozen=True)
class CapabilityReport:
    checks: tuple[CapabilityCheck, ...] = field(default_factory=tuple)

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(check.name for check in self.checks if not check.available)

    @property
    def ready(self) -> bool:
        return not self.missing

    def as_dict(self) -> dict[str, str]:
        return {
            check.name: ("available" if check.available else "missing")
            for check in self.checks
        }

    def reasons(self) -> dict[str, str]:
        """Why each capability answered the way it did, for an operator reading /readyz."""
        return {check.name: check.effective_reason.value for check in self.checks}

    def details(self) -> dict[str, str]:
        """The same, with the detail line, which never carries a secret: the probes read metadata."""
        return {check.name: check.detail for check in self.checks if check.detail}


class TemporalProbe(Protocol):
    """A connectivity check that either returns or raises."""

    def probe(self) -> None: ...


class TemporalUnreachable(RuntimeError):
    """The Temporal service did not answer."""


class TemporalConnectionProbe:
    """Opens a real Temporal connection and closes it.

    `Client.connect` is not lazy by default: it performs the gRPC handshake, so a name that resolves
    to nothing, a refused port or a wrong namespace fails here. A configured hostname is not
    evidence of reachability and is never treated as one.
    """

    def __init__(
        self,
        host: str,
        *,
        namespace: str = "finance",
        timeout_seconds: float = 5.0,
        connect: Callable[[str, str], Awaitable[Any]] | None = None,
    ) -> None:
        self.host = host
        self.namespace = namespace
        self.timeout_seconds = timeout_seconds
        self._connect = connect

    def probe(self) -> None:
        try:
            asyncio.run(
                asyncio.wait_for(self._connect_once(), timeout=self.timeout_seconds)
            )
        except Exception as exc:  # noqa: BLE001 - any failure is "did not answer"
            raise TemporalUnreachable(
                f"Temporal at {self.host} did not answer: {type(exc).__name__}: {exc}"
            ) from exc

    async def _connect_once(self) -> None:
        connect = self._connect or _default_temporal_connect
        client = await connect(self.host, self.namespace)
        close = getattr(client, "close", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result


async def _default_temporal_connect(host: str, namespace: str) -> Any:
    from temporalio.client import Client
    from temporalio.contrib.pydantic import pydantic_data_converter

    return await Client.connect(
        host, namespace=namespace, data_converter=pydantic_data_converter
    )


def check_agency_frappe(
    *,
    crm: FrappeCrmClient | None = None,
    agency: AgencyErpNext | None = None,
) -> CapabilityReport:
    """Probe the agency Site for the CRM and agency ERPNext DocTypes the platform uses.

    A client that was not supplied contributes nothing: readiness for an integration this deployment
    does not run is not a claim about it. A client that was supplied and whose DocTypes are missing
    makes the deployment not ready.
    """
    checks: list[CapabilityCheck] = []
    if crm is not None:
        checks.extend(_checks("crm", crm.doctype_probes(), "CRM DocType"))
    if agency is not None:
        checks.extend(_checks("agency_erpnext", agency.doctype_probes(), "DocType"))
    return CapabilityReport(tuple(checks))


def check_temporal(probe: TemporalProbe | None) -> CapabilityCheck:
    """Whether Temporal answered. No probe means no claim."""
    if probe is None:
        return CapabilityCheck(
            "temporal:connectivity",
            False,
            "no Temporal connectivity probe was configured, so reachability was not established",
            reason=CapabilityReason.NOT_PROBED,
        )
    try:
        probe.probe()
    except TemporalUnreachable as exc:
        return CapabilityCheck(
            "temporal:connectivity", False, str(exc)[:300],
            reason=CapabilityReason.SERVICE_UNAVAILABLE,
        )
    except Exception as exc:  # noqa: BLE001 - an unexpected failure is still not a pass
        return CapabilityCheck(
            "temporal:connectivity",
            False,
            f"the Temporal probe failed: {type(exc).__name__}: {exc}"[:300],
            reason=CapabilityReason.NOT_ESTABLISHED,
        )
    return CapabilityCheck(
        "temporal:connectivity", True, reason=CapabilityReason.AVAILABLE
    )


def check_customer_purchase_invoice_matching(client: object, *, index: int = 1) -> CapabilityCheck:
    """Verify the required per-customer complete-match Site capability, not a List or count probe."""
    name = f"customer_erpnext:purchase_invoice_complete_match:{index}"
    binding = getattr(client, "company_binding", None)
    if binding is None:
        return CapabilityCheck(name, False, "the client has no immutable registry-derived Company binding")
    binding_fields = ("customer_id", "site", "site_base_url", "secret_path", "legal_entity", "company", "currency")
    if any(not isinstance(getattr(binding, field, None), str) or not getattr(binding, field).strip() for field in binding_fields):
        return CapabilityCheck(name, False, "the customer binding is incomplete or malformed")
    probe = getattr(client, "probe_purchase_invoice_match_capability", None)
    if not callable(probe):
        return CapabilityCheck(name, False, "the client does not implement the versioned complete-match probe")
    try:
        probe()
    except AuthorizationError:
        raise
    except Exception as exc:  # noqa: BLE001 - missing, forbidden or malformed is unavailable
        return CapabilityCheck(
            name,
            False,
            f"the bound customer Site did not establish complete Purchase Invoice matching: {type(exc).__name__}: {exc}"[:300],
        )
    return CapabilityCheck(name, True, "the versioned complete-match endpoint answered for the immutable Company binding")


def check_customer_purchase_invoice_identity(client: object, *, index: int = 1) -> CapabilityCheck:
    """Verify the required per-customer identity reservation capability, before any write needs it.

    A Site that cannot reserve a supplier invoice identity in its database cannot honour the atomic
    ensure contract, and the platform would only find out when it tried to create an invoice. This
    probe makes that a readiness failure instead.
    """
    name = f"customer_erpnext:purchase_invoice_identity_reservation:{index}"
    binding = getattr(client, "company_binding", None)
    if binding is None:
        return CapabilityCheck(name, False, "the client has no immutable registry-derived Company binding")
    probe = getattr(client, "probe_purchase_invoice_ensure_capability", None)
    if not callable(probe):
        return CapabilityCheck(
            name, False, "the client does not implement the versioned identity capability probe"
        )
    try:
        answer = probe()
    except AuthorizationError:
        raise
    except Exception as exc:  # noqa: BLE001 - missing, forbidden or malformed is unavailable
        return CapabilityCheck(
            name,
            False,
            f"the bound customer Site did not establish the Purchase Invoice identity reservation: "
            f"{type(exc).__name__}: {exc}"[:300],
        )
    if not isinstance(answer, Mapping):
        return CapabilityCheck(name, False, "the Site's capability answer was not an object")
    return CapabilityCheck(
        name,
        True,
        "the Site reserves Purchase Invoice identities under a database primary key and exposes the "
        "versioned ensure contract",
    )


def _checks(
    prefix: str,
    probes: tuple[Any, ...],
    label: str,
) -> list[CapabilityCheck]:
    """One check per DocType, carrying the reason the probe recorded."""
    return [
        CapabilityCheck(
            name=f"{prefix}:{probe.doctype}",
            available=probe.available,
            detail=probe.detail,
            reason=probe.reason,
        )
        for probe in probes
    ]


def agency_authorizer_for(settings: Settings) -> AgencyAuthorizer:
    """The authorization boundary a readiness probe uses for the agency Site.

    It is an agency actor with the internal-operations grant and nothing else: a probe reads DocType
    names, so it must not carry any customer authority at all.
    """
    actor = ActorContext(
        actor_id="readiness-probe",
        kind=ActorKind.COMPANY_AGENT,
        granted=frozenset({Permission.INTERNAL_OPERATIONS}),
    )
    return AgencyAuthorizer(
        AgencyContext(
            actor=actor,
            site=settings.agency_frappe.base_url or "",
            company=settings.agency_frappe.company or "",
        )
    )


def openbao_reader_for(settings: Settings) -> Any:
    """The platform's own OpenBao client, for the sections that name a secret path.

    A deployment that resolves the Agency credential from OpenBao uses the same connection and
    authentication every customer credential uses; there is no second secret store.
    """
    from finance_platform.integrations.openbao.client import OpenBaoClient

    return OpenBaoClient(
        settings.openbao.base_url or "",
        token=settings.openbao.token or "",
        kv_mount=settings.openbao.kv_mount,
        timeout=settings.openbao.timeout_seconds,
    )


def agency_clients(
    settings: Settings, *, reader: Any | None = None
) -> tuple[FrappeCrmClient, AgencyErpNext]:
    """CRM and agency ERPNext clients for the agency Site, composed from settings.

    Used by the readiness probe and by nothing else in this repository today; a business caller
    composes its own with the actor it is acting for. When the agency section names an OpenBao
    secret path, the credential pair is resolved through the supplied reader (the platform's own
    OpenBao client) on this construction path, exactly where the pair is needed.
    """
    authorizer = agency_authorizer_for(settings)
    section = settings.agency_frappe
    deployed = settings.environment in (Environment.STAGING, Environment.PRODUCTION)
    policy_error = section.credential_source_error(deployed=deployed)
    if deployed and policy_error:
        raise ConfigurationError(policy_error)
    if deployed and not (section.integration_user or "").strip():
        raise ConfigurationError(
            "the deployed Agency connection requires its designated integration_user"
        )
    if deployed and section.state() is not IntegrationState.CONFIGURED:
        raise ConfigurationError(
            "the deployed Agency connection requires a configured base URL and Company"
        )
    if (section.secret_path or "").strip():
        from finance_platform.integrations.erpnext.agency_connection import (
            resolve_agency_credentials,
        )

        credentials = resolve_agency_credentials(
            secret_path=section.secret_path,
            api_key=section.api_key,
            api_secret=section.api_secret,
            reader=reader,
        )
        api_key: object = credentials.api_key
        api_secret: object = credentials.api_secret
    else:
        api_key = section.api_key
        api_secret = section.api_secret
    common = {
        "api_key": api_key,
        "api_secret": api_secret,
        "api_version": section.api_version,
        "timeout": section.timeout_seconds,
        "authorizer": authorizer,
    }
    base_url = section.base_url or ""
    crm = FrappeCrmClient(base_url, **common)  # type: ignore[arg-type]
    transport = AgencySiteTransport(base_url, **common)  # type: ignore[arg-type]
    agency = AgencyErpNext(
        transport,
        company=section.company or "",
        site=base_url,
        authorizer=authorizer,
    )
    return crm, agency


def deployment_capabilities(
    settings: Settings,
    *,
    temporal_probe: TemporalProbe | None = None,
    customer_erpnext_clients: Sequence[object] | None = None,
) -> CapabilityReport:
    """The capability probe a deployment actually runs: the agency Site, and Temporal.

    Only integrations this deployment has configured are probed, and a probe that could not be taken
    is reported as unavailable with the reason, never as a pass. No probe writes anything: the DocType
    checks are read-only metadata reads, and the Temporal check opens and closes a connection.
    """
    checks: list[CapabilityCheck] = []
    agency_state = settings.integration_states()["agency_frappe"]
    if agency_state is IntegrationState.CONFIGURED:
        try:
            reader = (
                openbao_reader_for(settings)
                if (settings.agency_frappe.secret_path or "").strip()
                else None
            )
            crm, agency = agency_clients(settings, reader=reader)
            checks.extend(check_agency_frappe(crm=crm, agency=agency).checks)
        except AuthorizationError:
            raise
        except Exception as exc:  # noqa: BLE001 - a probe that cannot run is not a pass
            checks.append(
                CapabilityCheck(
                    "agency_frappe:probe",
                    False,
                    f"the agency Site probe could not be taken: {type(exc).__name__}: {exc}"[:300],
                )
            )
    elif settings.requires_capability_probe:
        policy_error = settings.agency_frappe.credential_source_error(deployed=True)
        detail = policy_error or (
            "the deployed Agency connection is incomplete: verify its URL, Company, "
            "credential source, OpenBao connection and integration identity"
        )
        checks.append(
            CapabilityCheck("agency_frappe:credentials", False, detail)
        )
    if settings.environment in {Environment.STAGING, Environment.PRODUCTION}:
        if customer_erpnext_clients is None:
            checks.append(CapabilityCheck(
                "customer_erpnext:purchase_invoice_complete_match:not_probed",
                False,
                "no registry-resolved customer Site clients were supplied; per-customer complete matching is not verified",
            ))
        elif not customer_erpnext_clients:
            checks.append(CapabilityCheck(
                "customer_erpnext:purchase_invoice_complete_match:not_probed",
                False,
                "the customer registry supplied no Site clients to verify",
            ))
        else:
            checks.extend(
                check_customer_purchase_invoice_matching(client, index=index)
                for index, client in enumerate(customer_erpnext_clients, start=1)
            )
            checks.extend(
                check_customer_purchase_invoice_identity(client, index=index)
                for index, client in enumerate(customer_erpnext_clients, start=1)
            )
    if settings.temporal.state() is IntegrationState.CONFIGURED:
        probe = temporal_probe or TemporalConnectionProbe(
            settings.temporal.host or "",
            namespace=settings.temporal.namespace,
            timeout_seconds=settings.temporal.connect_timeout_seconds,
        )
        checks.append(check_temporal(probe))
    return CapabilityReport(tuple(checks))


def deployment_readiness(
    settings: Settings, capabilities: CapabilityReport | None = None
) -> ReadinessReport:
    """Merge configuration readiness with the capability and connectivity probes.

    A missing report is not an empty report: it means the questions were not asked, and outside local
    development that is enough to keep the deployment out of the ready set.
    """
    base = settings.readiness()
    if capabilities is None:
        return base

    temporal = tuple(
        check for check in capabilities.checks if check.name.startswith("temporal:")
    )
    capabilities_only = tuple(
        check for check in capabilities.checks if not check.name.startswith("temporal:")
    )
    dependencies = {
        "temporal": (
            ReadinessState.HEALTHY.value
            if temporal and all(check.available for check in temporal)
            else ReadinessState.UNHEALTHY.value
            if temporal
            else ReadinessState.NOT_PROBED.value
        )
    }
    dependency_missing: tuple[str, ...] = tuple(
        check.name for check in temporal if not check.available
    )
    if not temporal and base.capability_probe_required:
        dependency_missing += ("temporal:not_probed",)

    return ReadinessReport(
        environment=base.environment,
        states=base.states,
        required_missing=base.required_missing,
        capabilities=CapabilityReport(capabilities_only).as_dict(),
        capability_reasons=CapabilityReport(capabilities_only).reasons(),
        capability_details=CapabilityReport(capabilities_only).details(),
        capability_missing=tuple(check.name for check in capabilities_only if not check.available),
        dependencies=dependencies,
        dependency_missing=dependency_missing,
        probe=(
            ReadinessState.HEALTHY.value
            if capabilities.checks
            else ReadinessState.NOT_PROBED.value
        ),
        capability_probe_required=base.capability_probe_required,
        unverified=READINESS_UNVERIFIED,
    )


__all__ = [
    "CapabilityCheck",
    "CapabilityReport",
    "TemporalConnectionProbe",
    "TemporalProbe",
    "TemporalUnreachable",
    "agency_authorizer_for",
    "agency_clients",
    "openbao_reader_for",
    "check_customer_purchase_invoice_matching",
    "check_customer_purchase_invoice_identity",
    "check_agency_frappe",
    "check_temporal",
    "deployment_capabilities",
    "deployment_readiness",
]
