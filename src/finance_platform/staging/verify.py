"""Verify: the Site-dependent gates, and the only statuses they can honestly report.

Each gate is a list of checks that have to be taken *on the Site*. When the Site cannot be reached the
gate is `BLOCKED`; when a check was taken and failed the gate is `OPEN`; when every check was taken and
passed the gate is `CLOSED`. Nothing here can turn an unreachable Site into a pass, and the gates that
are not Site verifications are refused rather than guessed at.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping

from finance_platform.staging.config import NON_SITE_GATES, StagingConfig
from finance_platform.staging.site import SiteOperator, SiteUnavailable

CLOSED = "CLOSED"
OPEN = "OPEN"
BLOCKED = "BLOCKED"
IMPLEMENTED_NOT_VERIFIED = "IMPLEMENTED_NOT_VERIFIED"


@dataclass(frozen=True)
class GateCheck:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class GateResult:
    gate: str
    status: str
    checks: tuple[GateCheck, ...]
    reason: str = ""

    @property
    def closed(self) -> bool:
        return self.status == CLOSED


def _site_read(
    operator: SiteOperator, doctype: str, *, filters: list[list], fields: list[str]
) -> list[dict]:
    return operator.read(doctype, filters=filters, fields=fields)


def a18(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """A18: the integration users' roles, Company isolation and the absence of privileged grants."""
    checks: list[GateCheck] = []
    for user in config.users:
        roles = operator.call(
            f"{config.extension.name}.user_roles", params={"user": user.name}
        )
        held = {str(role) for role in (roles or [])}
        missing = sorted(set(user.roles) - held)
        extra = sorted(held - set(user.roles))
        checks.append(
            GateCheck(
                f"roles:{user.name}",
                not missing and not extra,
                "roles match the configuration"
                if not missing and not extra
                else f"missing {missing}, unexpected {extra}",
            )
        )
    isolation = operator.call(
        f"{config.extension.name}.company_isolation",
        params={"users": [user.name for user in config.users]},
    )
    checks.append(
        GateCheck(
            "company_isolation",
            bool(isolation and isolation.get("isolated")),
            "each integration user is restricted to its Company"
            if isolation and isolation.get("isolated")
            else f"not isolated: {isolation!r}",
        )
    )
    return checks


def c10(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C10: an approval is single-use and cannot be replayed or raced on a real Site."""
    result = operator.call(f"{config.extension.name}.approval_single_use")
    checks = [
        GateCheck("single_use", bool(result.get("second_use_refused")), str(result.get("detail", ""))),
        GateCheck("replay", bool(result.get("replay_refused")), str(result.get("detail", ""))),
        GateCheck(
            "concurrency", bool(result.get("concurrent_claims") == 1), str(result.get("detail", ""))
        ),
    ]
    return checks


def c11(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C11: a posted voucher produces the expected GL effect on the Site."""
    result = operator.call(
        f"{config.extension.name}.posting_effect",
        params={"companies": [company.name for company in config.companies]},
    )
    return [
        GateCheck("posted", bool(result.get("posted")), str(result.get("detail", ""))),
        GateCheck(
            "expected_effect", bool(result.get("matches_expected")), str(result.get("detail", ""))
        ),
    ]


def c12(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C12: the precision extension answers, and completeness of a paged GL read is proven."""
    checks: list[GateCheck] = []
    for company in config.companies:
        answer = operator.call(
            "finance_platform.api.get_company_gl_precision",
            params={"company": company.name, "currency": company.currency, "field": "debit"},
        )
        checks.append(
            GateCheck(
                f"precision:{company.name}",
                bool(answer and "precision" in answer),
                "the precision method answered" if answer else "no answer",
            )
        )
    completeness = operator.call(f"{config.extension.name}.gl_completeness")
    checks.append(
        GateCheck(
            "gl_completeness",
            bool(completeness and completeness.get("count_matches")),
            str((completeness or {}).get("detail", "")),
        )
    )
    return checks


PROFILES: Mapping[str, Callable[[StagingConfig, SiteOperator], list[GateCheck]]] = {
    "A18": a18,
    "C10": c10,
    "C11": c11,
    "C12": c12,
}


def verify(
    gate: str, config: StagingConfig, *, operator: SiteOperator | None
) -> GateResult:
    """Take the evidence for one gate, or say precisely why it could not be taken."""
    if gate in NON_SITE_GATES:
        return GateResult(
            gate=gate,
            status=IMPLEMENTED_NOT_VERIFIED,
            checks=(),
            reason=(
                f"{gate} is not a Site verification: it is evidence about the platform's own stores and "
                "identity provider, and this kit does not verify it"
            ),
        )
    profile = PROFILES.get(gate)
    if profile is None:
        return GateResult(
            gate=gate, status=BLOCKED, checks=(), reason=f"{gate} has no verification profile here"
        )
    if operator is None:
        return GateResult(
            gate=gate,
            status=BLOCKED,
            checks=(),
            reason="no Site operator was configured, so no evidence could be taken",
        )
    try:
        checks = profile(config, operator)
    except SiteUnavailable as exc:
        return GateResult(gate=gate, status=BLOCKED, checks=(), reason=str(exc))
    status = CLOSED if checks and all(check.ok for check in checks) else OPEN
    return GateResult(gate=gate, status=status, checks=tuple(checks))


def verify_all(
    config: StagingConfig, *, operator: SiteOperator | None, gates: tuple[str, ...] | None = None
) -> tuple[GateResult, ...]:
    wanted = gates or config.gates
    return tuple(verify(gate, config, operator=operator) for gate in wanted)
