"""Deployment readiness: configuration, then the capabilities a Site must actually have.

Configuration readiness answers "are the credentials present and complete". It cannot answer "is
the app installed", because that is a fact about a running Site. This module adds the second half:
a probe that asks the Site whether each DocType the adapters use is readable by the configured
credential, so a deployment reports itself not ready instead of failing on the first real request.

Nothing here is evidence of live behaviour: the probe is exercised against transport doubles. A real
answer requires a real Frappe Site.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from finance_platform.config import ReadinessReport, Settings
from finance_platform.integrations.erpnext.agency import (
    AGENCY_REQUIRED_DOCTYPES,
    AgencyErpNext,
)
from finance_platform.integrations.frappe_crm.client import (
    CRM_REQUIRED_DOCTYPES,
    FrappeCrmClient,
)


@dataclass(frozen=True)
class CapabilityCheck:
    name: str
    available: bool
    detail: str = ""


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
        checks.extend(
            _checks("crm", CRM_REQUIRED_DOCTYPES, crm.missing_doctypes(), "CRM DocType")
        )
    if agency is not None:
        checks.extend(
            _checks(
                "agency_erpnext",
                AGENCY_REQUIRED_DOCTYPES,
                agency.missing_doctypes(),
                "DocType",
            )
        )
    return CapabilityReport(tuple(checks))


def _checks(
    prefix: str,
    required: tuple[str, ...],
    missing: tuple[str, ...],
    label: str,
) -> list[CapabilityCheck]:
    absent = set(missing)
    return [
        CapabilityCheck(
            name=f"{prefix}:{doctype}",
            available=doctype not in absent,
            detail="" if doctype not in absent else f"the {label} is not readable",
        )
        for doctype in required
    ]


def deployment_readiness(
    settings: Settings, capabilities: CapabilityReport | None = None
) -> ReadinessReport:
    """Merge configuration readiness with a capability probe, when one was taken."""
    base = settings.readiness()
    if capabilities is None:
        return base
    return ReadinessReport(
        environment=base.environment,
        states=base.states,
        required_missing=base.required_missing,
        capabilities=capabilities.as_dict(),
        capability_missing=capabilities.missing,
    )


__all__ = [
    "CapabilityCheck",
    "CapabilityReport",
    "check_agency_frappe",
    "deployment_readiness",
]
