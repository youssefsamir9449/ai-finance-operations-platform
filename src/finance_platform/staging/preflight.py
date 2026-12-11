"""Preflight: what the Site is, before anything is changed.

Every check here is a read. Nothing is installed, created or modified, and a check that cannot be taken
is a failure rather than a pass: the point of a preflight is to find out before deploying, not to report
a green line for a Site it never reached.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from finance_platform.staging.config import FORBIDDEN_ROLES, StagingConfig

#: The extension methods a preflight may call. They answer questions; the deploy steps
#: (`install`, `remove`, `ensure_permissions`) change the Site, so a preflight never calls them - it
#: only records that they are declared and leaves calling them to `deploy`.
READ_ONLY_METHODS: tuple[str, ...] = (
    "version",
    "user_roles",
    "company_isolation",
    "approval_single_use",
    "posting_effect",
    "gl_completeness",
)
from finance_platform.staging.site import (
    SecretUnavailable,
    SiteOperator,
    SiteUnavailable,
    credential_for,
)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if not check.ok)


def run_preflight(
    config: StagingConfig,
    *,
    operator: SiteOperator | None,
    environ: Mapping[str, str] | None = None,
) -> PreflightReport:
    """Inspect the environment and the Site. Reads only; never changes anything."""
    checks: list[Check] = []

    # 1. The credentials the configuration references have to be present in this run.
    for user in config.users:
        try:
            credential_for(user.secret_ref, environ=environ)
        except SecretUnavailable as exc:
            checks.append(Check(f"credential:{user.name}", False, str(exc)))
        else:
            checks.append(Check(f"credential:{user.name}", True, "the reference resolves in this run"))

    # 2. No integration user may hold a role the platform refuses to grant.
    for user in config.users:
        forbidden = sorted(set(user.roles) & FORBIDDEN_ROLES)
        checks.append(
            Check(
                f"roles:{user.name}",
                not forbidden,
                "no privileged role" if not forbidden else f"asks for {', '.join(forbidden)}",
            )
        )

    if operator is None:
        checks.append(
            Check(
                "site:reachable",
                False,
                "no Site operator was configured, so nothing was probed and nothing is claimed",
            )
        )
        return PreflightReport(tuple(checks))

    # 3. The Site answers, and it is the version the kit was written for.
    try:
        facts = operator.probe()
    except SiteUnavailable as exc:
        checks.append(Check("site:reachable", False, str(exc)))
        return PreflightReport(tuple(checks))
    checks.append(Check("site:reachable", True, f"{facts.site} answered as Frappe {facts.frappe_version}"))
    checks.append(
        Check(
            "site:frappe_major",
            facts.major == config.frappe_major,
            f"Frappe {facts.frappe_version} against the pinned major {config.frappe_major}",
        )
    )

    # 4. The extension the gates call: present, at the declared version, with its methods.
    installed = facts.app_versions.get(config.extension.name)
    checks.append(
        Check(
            "extension:installed",
            installed is not None,
            f"{config.extension.name} {installed or 'is not installed'}",
        )
    )
    checks.append(
        Check(
            "extension:version",
            installed == config.extension.version,
            f"installed {installed or 'nothing'}, expected {config.extension.version}",
        )
    )
    for method in config.extension.methods:
        name = method.rsplit(".", 1)[-1]
        if name not in READ_ONLY_METHODS:
            checks.append(
                Check(
                    f"method:{method}",
                    True,
                    "declared; it changes the Site, so only deploy calls it",
                )
            )
            continue
        checks.append(_probe_method(operator, method))

    # 5. The Companies and the integration users the configuration names exist on the Site.
    checks.append(_check_companies(operator, config))
    checks.extend(_check_users(operator, config))
    return PreflightReport(tuple(checks))


def _probe_method(operator: SiteOperator, method: str) -> Check:
    try:
        operator.call(method, params={"probe": 1})
    except SiteUnavailable as exc:
        return Check(f"method:{method}", False, str(exc))
    return Check(f"method:{method}", True, "answered")


def _check_companies(operator: SiteOperator, config: StagingConfig) -> Check:
    try:
        rows = operator.read("Company", filters=[], fields=["name"])
    except SiteUnavailable as exc:
        return Check("companies", False, str(exc))
    present = {str(row.get("name")) for row in rows}
    missing = sorted(company.name for company in config.companies if company.name not in present)
    return Check(
        "companies",
        not missing,
        "every configured Company exists" if not missing else f"missing {', '.join(missing)}",
    )


def _check_users(operator: SiteOperator, config: StagingConfig) -> list[Check]:
    checks: list[Check] = []
    for user in config.users:
        try:
            rows = operator.read("User", filters=[["name", "=", user.name]], fields=["name", "enabled"])
        except SiteUnavailable as exc:
            checks.append(Check(f"user:{user.name}", False, str(exc)))
            continue
        if not rows:
            checks.append(Check(f"user:{user.name}", False, "the user does not exist on the Site"))
            continue
        enabled = rows[0].get("enabled")
        checks.append(
            Check(
                f"user:{user.name}",
                bool(enabled) if enabled is not None else True,
                "exists" if enabled in (None, 1, True) else "exists but is disabled",
            )
        )
    return checks
