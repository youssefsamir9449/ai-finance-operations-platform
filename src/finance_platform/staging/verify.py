"""Verify: the Site-dependent gates, and the only statuses they can honestly report.

Each gate is a list of checks that have to be taken *on the Site*. When the Site cannot be reached the
gate is `BLOCKED`; when a check was taken and failed the gate is `OPEN`; when every check was taken and
passed the gate is `CLOSED`. Nothing here can turn an unreachable Site into a pass, and the gates that
are not Site verifications are refused rather than guessed at.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping

import json
from pathlib import Path

from finance_platform.domain.gl import GL_ENTRY_FIELDS, UnsupportedTreatment, expected_gl, verify_gl
from finance_platform.domain.precision import (
    CurrencyPrecision,
    PrecisionConfiguration,
    PrecisionUnavailable,
    resolve_gl_entry_precision,
)
from finance_platform.staging.config import NON_SITE_GATES, StagingConfig
from finance_platform.staging.site import SiteOperator, SiteUnavailable

#: The documented precision contract. The kit asks the Site the question the platform asks it, for each
#: GL Entry amount field, and re-derives the answer rather than reading a field it hopes is there.
PRECISION_METHOD = "finance_platform.api.get_company_gl_precision"

#: The GL rows are read with every field the expected-effect contract uses, in a stable order.
GL_ENTRY = "GL Entry"
GL_FIELDS = list(GL_ENTRY_FIELDS)
GL_PAGE_SIZE = 100
GL_MAX_ROWS = 500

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
    """C10 is not verified by this kit, and says so instead of answering.

    A single-use claim, a refused replay and one winner out of concurrent claims are properties of the
    platform's approval store and the Site's posting path together. This kit has neither a durable
    approval store to claim in nor a posting it may make, so the check cannot be taken here.
    """
    raise SiteUnavailable(
        "C10 needs the platform's durable approval store and a posted document on a real Site; this "
        "kit can read a Site but cannot exercise either, so the check cannot be taken"
    )


def _posting(config: StagingConfig):  # type: ignore[no-untyped-def]
    if config.posting is None:
        raise SiteUnavailable(
            "no posting under test is configured, so there is no voucher whose ledger effect could be "
            "verified"
        )
    return config.posting


def _precision(operator: SiteOperator, posting) -> tuple[CurrencyPrecision, Mapping, Mapping]:  # type: ignore[no-untyped-def]
    """The Site's own answer for both GL Entry amount fields, re-derived and required to agree."""
    answers = {}
    for field_name in ("debit", "credit"):
        answer = operator.call(
            PRECISION_METHOD,
            params={
                "company": posting.company,
                "currency": posting.currency,
                "field": field_name,
            },
        )
        if not isinstance(answer, Mapping):
            raise SiteUnavailable(
                f"the precision method answered for {field_name} with something that is not an object"
            )
        answers[field_name] = answer
    try:
        debit = PrecisionConfiguration.from_site_response(
            answers["debit"], company=posting.company, currency=posting.currency, field_name="debit"
        )
        credit = PrecisionConfiguration.from_site_response(
            answers["credit"], company=posting.company, currency=posting.currency, field_name="credit"
        )
        resolved = resolve_gl_entry_precision(debit, credit)
    except PrecisionUnavailable as exc:
        raise SiteUnavailable(f"the Site's precision answer cannot be used: {exc}") from exc
    return resolved, answers["debit"], answers["credit"]


def _gl_filters(posting) -> list[list]:  # type: ignore[no-untyped-def]
    return [
        ["voucher_type", "=", posting.voucher_type],
        ["voucher_no", "=", posting.voucher_no],
        ["company", "=", posting.company],
    ]


def _complete_gl(operator: SiteOperator, posting) -> tuple[list[dict], int, bool, int]:  # type: ignore[no-untyped-def]
    """Every GL row for the voucher, with the count before, the probe after, and the count again.

    A single read cannot prove a set is complete, so the walk is the one the platform's GL reader does:
    count, pages in a stable order, one row probed past the count, and the count re-read.
    """
    filters = _gl_filters(posting)
    initial = operator.count(GL_ENTRY, filters=filters)
    if initial > GL_MAX_ROWS:
        raise SiteUnavailable(
            f"the Site reports {initial} GL rows for {posting.voucher_no}, beyond the {GL_MAX_ROWS} "
            "this contract reads in full"
        )
    rows: list[dict] = []
    while len(rows) < initial:
        page = operator.read(
            GL_ENTRY,
            filters=filters,
            fields=GL_FIELDS,
            limit=min(GL_PAGE_SIZE, initial - len(rows)),
            limit_start=len(rows),
            order_by="name asc",
        )
        if not page:
            raise SiteUnavailable(
                f"the Site reported {initial} GL rows for {posting.voucher_no} and returned "
                f"{len(rows)}; the set is incomplete"
            )
        rows.extend(dict(row) for row in page)
    beyond = operator.read(
        GL_ENTRY,
        filters=filters,
        fields=["name"],
        limit=1,
        limit_start=initial,
        order_by="name asc",
    )
    final = operator.count(GL_ENTRY, filters=filters)
    return rows, initial, bool(beyond), final


def _snapshot(posting) -> Mapping:  # type: ignore[no-untyped-def]
    path = Path(posting.snapshot_path)
    if not path.is_file():
        raise SiteUnavailable(
            f"the approved snapshot at {path} is not available, so the expected effect cannot be "
            "established"
        )
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SiteUnavailable(f"the approved snapshot at {path} is not valid JSON: {exc}") from exc
    if not isinstance(snapshot, Mapping):
        raise SiteUnavailable(f"the approved snapshot at {path} is not an object")
    return snapshot


def c11(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C11: the ledger holds the effect the approved snapshot implies, on this Site."""
    posting = _posting(config)
    precision, _debit, _credit = _precision(operator, posting)
    snapshot = _snapshot(posting)
    checks = [
        GateCheck(
            "precision:resolved",
            True,
            f"{precision.decimals} decimals from {precision.source}",
        )
    ]
    try:
        expected = expected_gl(snapshot, precision=precision)
    except UnsupportedTreatment as exc:
        raise SiteUnavailable(f"the approved snapshot is not a document this contract models: {exc}") from exc
    checks.append(GateCheck("expected:computed", True, f"{len(expected)} expected postings"))

    voucher = operator.read(
        posting.voucher_type,
        filters=[["name", "=", posting.voucher_no], ["company", "=", posting.company]],
        fields=["name", "docstatus"],
    )
    if not voucher:
        raise SiteUnavailable(
            f"{posting.voucher_type} {posting.voucher_no} is not on the Site in {posting.company}"
        )
    docstatus = voucher[0].get("docstatus")
    checks.append(
        GateCheck(
            "posted",
            str(docstatus) == "1",
            f"docstatus {docstatus!r} on {posting.voucher_type} {posting.voucher_no}",
        )
    )

    rows, initial, probe, final = _complete_gl(operator, posting)
    checks.append(
        GateCheck(
            "gl:complete",
            len(rows) == initial == final and not probe,
            f"{len(rows)} row(s) read, count {initial} -> {final}, row past the count: {probe}",
        )
    )
    verification = verify_gl(
        rows,
        expected,
        company=posting.company,
        voucher_no=posting.voucher_no,
        precision=precision,
        voucher_type=posting.voucher_type,
    )
    checks.append(GateCheck("gl:matches_expected_effect", verification.verified, verification.detail))
    return checks


def c12(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C12: the precision came from the Site and reproduces, and the GL set is complete for the Company."""
    posting = _posting(config)
    precision, debit_answer, credit_answer = _precision(operator, posting)
    checks = [
        GateCheck("precision:from_site", bool(precision.source), precision.source),
        GateCheck(
            "precision:both_fields_agree",
            True,
            f"debit and credit both resolve to {precision.decimals} decimals",
        ),
        GateCheck(
            "precision:reported_matches",
            debit_answer.get("effective_precision") == precision.decimals
            and credit_answer.get("effective_precision") == precision.decimals,
            f"the Site reported {debit_answer.get('effective_precision')!r} and "
            f"{credit_answer.get('effective_precision')!r}, re-derived {precision.decimals}",
        ),
    ]
    rows, initial, probe, final = _complete_gl(operator, posting)
    foreign = [row for row in rows if str(row.get("company") or "") != posting.company]
    checks.append(
        GateCheck(
            "company:every_row_attributed",
            not foreign,
            "every GL row belongs to the Company"
            if not foreign
            else f"{len(foreign)} row(s) belong to another Company",
        )
    )
    checks.append(
        GateCheck(
            "count:stable",
            initial == final,
            f"count {initial} -> {final} while the set was read",
        )
    )
    checks.append(
        GateCheck(
            "count:complete",
            len(rows) == final and not probe,
            f"{len(rows)} row(s) read for a reported {final}, row past the count: {probe}",
        )
    )
    return checks


#: The gate profiles this kit can run. C10, C11 and C12 are here so that asking for them says why
#: they cannot be taken, rather than falling through to "no profile".
PROFILES = {"A18": a18, "C10": c10, "C11": c11, "C12": c12}

#: Every gate this kit knows by name. A gate outside this set is a usage error, not a BLOCKED gate:
#: reporting an unknown name as blocked would let a typo look like a gate that exists and could not be
#: taken.
KNOWN_GATES = tuple(PROFILES) + tuple(NON_SITE_GATES)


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
    if checks and all(check.ok for check in checks):
        return GateResult(gate=gate, status=CLOSED, checks=tuple(checks))
    # A gate that ran and failed names what failed: an OPEN with no reason is a report an operator
    # cannot act on, and a check that disappeared is worse than one that failed.
    failed = [check.name for check in checks if not check.ok]
    return GateResult(
        gate=gate,
        status=OPEN,
        checks=tuple(checks),
        reason="failing checks: " + ", ".join(failed) if failed else "no check was taken",
    )


def verify_all(
    config: StagingConfig, *, operator: SiteOperator | None, gates: tuple[str, ...] | None = None
) -> tuple[GateResult, ...]:
    wanted = gates or config.gates
    return tuple(verify(gate, config, operator=operator) for gate in wanted)
