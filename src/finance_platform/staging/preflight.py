"""Preflight: what the Site is, before anything is changed.

Every check here is a read. Nothing is installed, created or modified, and a check that cannot be taken
is a failure rather than a pass: the point of a preflight is to find out before deploying, not to report
a green line for a Site it never reached.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from finance_platform.staging.config import FORBIDDEN_ROLES, StagingConfig

#: The extension methods a preflight may call, and the arguments each one actually accepts. A probe
#: parameter that the method does not take is not a probe: it is a failed call that a looser reader
#: would report as "the method is missing". The deploy methods (`apply_permissions`, `restore_state`)
#: change the Site, so a preflight never calls them - it records that they are declared and leaves
#: calling them to `deploy`.
READ_ONLY_METHODS: tuple[str, ...] = (
    "version",
    "user_roles",
    "company_permissions",
    "isolation",
    "user_state",
)
from finance_platform.staging.site import (
    SecretUnavailable,
    SecretReader,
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
    openbao: SecretReader | None = None,
) -> PreflightReport:
    """Inspect the environment and the Site. Reads only; never changes anything."""
    checks: list[Check] = []

    # 1. The credentials the configuration references have to be present in this run.
    for user in config.users:
        try:
            credential_for(user.secret_ref, environ=environ, openbao=openbao)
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
        checks.append(_probe_method(operator, config, method))

    # 5. The extension's own version, which is the one the kit compares against its configuration.
    checks.append(_extension_reported_version(operator, config))

    # 6. The Companies and the integration users the configuration names exist on the Site.
    checks.append(_check_companies(operator, config))
    checks.extend(_check_users(operator, config))
    return PreflightReport(tuple(checks))


def _users_argument(config: StagingConfig) -> str:
    """The argument shape every user-scoped read method takes, exactly as the kit sends it."""
    import json

    return json.dumps(
        [
            {
                "user": user.name,
                "roles": list(user.roles),
                "companies": [company.name for company in config.companies],
            }
            for user in config.users
        ]
    )


def _method_arguments(config: StagingConfig, name: str) -> dict[str, object]:
    """The arguments each read-only method actually accepts."""
    if name == "version":
        return {}
    if name == "user_roles":
        return {"user": config.users[0].name}
    return {"users": _users_argument(config)}


def _answer_is_usable(name: str, answer: object) -> tuple[bool, str]:
    """Whether the method answered with the shape its contract says, not merely with a 200."""
    if name == "version":
        if not isinstance(answer, Mapping):
            return False, "the version method answered without an object"
        version = answer.get("version")
        if not isinstance(version, str) or not version.strip():
            return False, "the version method answered without a version"
        return True, f"reported version {version}"
    if name == "user_roles":
        if not isinstance(answer, list) or not all(isinstance(role, str) for role in answer):
            return False, "user_roles answered without a list of roles"
        return True, f"{len(answer)} role(s)"
    if name == "company_permissions":
        if not isinstance(answer, Mapping):
            return False, "company_permissions answered without an object"
        return True, f"{len(answer)} user(s)"
    if name == "user_state":
        if not isinstance(answer, Mapping):
            return False, "user_state answered without an object"
        for user, state in answer.items():
            if not isinstance(state, Mapping) or "roles" not in state or "companies" not in state:
                return False, f"the state for {user} is not a roles-and-companies object"
        return True, f"{len(answer)} user(s)"
    if name == "isolation":
        if not isinstance(answer, Mapping) or "isolated" not in answer:
            return False, "isolation answered without an isolation result"
        if not isinstance(answer.get("isolated"), bool):
            return False, "the isolation result is not a boolean"
        return True, "isolated" if answer["isolated"] else "not isolated"
    return False, f"{name} has no contract this preflight knows"


def _probe_method(operator: SiteOperator, config: StagingConfig, method: str) -> Check:
    """Call one read-only method with the arguments it takes, and read its answer strictly."""
    name = method.rsplit(".", 1)[-1]
    try:
        answer = operator.call(method, params=_method_arguments(config, name))
    except SiteUnavailable as exc:
        return Check(f"method:{method}", False, str(exc))
    usable, detail = _answer_is_usable(name, answer)
    return Check(f"method:{method}", usable, detail)


def _extension_reported_version(operator: SiteOperator, config: StagingConfig) -> Check:
    """What the app itself says its version is, beside what the Bench reports for it."""
    try:
        answer = operator.call(f"{config.extension.name}.api.version")
    except SiteUnavailable as exc:
        return Check("extension:reported_version", False, str(exc))
    reported = answer.get("version") if isinstance(answer, Mapping) else None
    return Check(
        "extension:reported_version",
        reported == config.extension.version,
        f"the app reports {reported or 'nothing'}, expected {config.extension.version}",
    )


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
