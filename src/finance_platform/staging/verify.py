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
    """C10 is not verified by this kit yet, and says so instead of answering.

    A single-use claim, a refused replay and one winner out of concurrent claims are properties of the
    platform's approval store and the Site's posting path together. This kit has neither: there is no
    durable approval store in this deployment and no posting it may make on a staging Site. Returning
    a canned "not refused" would be as wrong as returning a canned success, so the check is reported
    as one that could not be taken.
    """
    raise SiteUnavailable(
        "C10 needs the durable approval store and a posted document on a real Site; this kit does not "
        "implement that check, so it cannot be taken"
    )


def c11(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C11 needs a posting this kit may make, and the approved snapshot it was posted from."""
    raise SiteUnavailable(
        "C11 needs a posted voucher and the approved snapshot it came from; this kit can read a Site "
        "but cannot post to one, so the check cannot be taken"
    )


def c12(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C12 needs the Site's precision answer for both amount fields and a complete GL read."""
    raise SiteUnavailable(
        "C12 needs the Site's precision answer for both GL Entry amount fields and a proven-complete "
        "GL read; this kit does not implement that check yet, so it cannot be taken"
    )


#: The gate profiles this kit can run. C10, C11 and C12 are here so that asking for them says why
#: they cannot be taken, rather than falling through to "no profile".
PROFILES = {"A18": a18, "C10": c10, "C11": c11, "C12": c12}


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
