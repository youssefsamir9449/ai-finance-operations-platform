"""C11 and C12: verify a captured Site evidence bundle, and say what it does not prove.

C11 asks whether the GL ERPNext actually created matches the effect an approved posting implies. C12
asks whether the Company's monetary precision is resolved from the Site rather than assumed, and
whether the GL set is complete for that Company. Both are questions about a real Site, and neither can
be answered from a test double.

What this module does is take the evidence a run on a real Site produced - the precision method's own
answer, the approved snapshot, the GL rows as they were read, and the counts around them - and verify
it with the same code the platform uses at runtime (`domain.precision`, `domain.gl`). What it refuses
to do is pretend that a bundle is real:

* a bundle says where it came from. A bundle marked `fixture` never closes a gate, however well it
  verifies, because verifying a fixture proves the verifier and not the Site.
* a bundle that is missing the precision answer, the Company, the voucher identity or the counts is
  `BLOCKED`: there is nothing to verify, which is not the same as nothing being wrong.
* a bundle that verifies but whose checks disagree is `OPEN`, with the failing check named.

The capture procedure is in `docs/operations/c11-c12-verification.md`. Nothing in this module contacts
a Site.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from finance_platform.domain.gl import ExpectedEntry, UnsupportedTreatment, expected_gl, verify_gl
from finance_platform.domain.precision import (
    CurrencyPrecision,
    PrecisionConfiguration,
    PrecisionUnavailable,
    resolve_gl_entry_precision,
)

CLOSED = "CLOSED"
OPEN = "OPEN"
BLOCKED = "BLOCKED"
IMPLEMENTED_NOT_VERIFIED = "IMPLEMENTED_NOT_VERIFIED"

#: Where a bundle came from. Only `live` can close a gate, and even then only an operator's attestation
#: that the capture was taken from the staging Site makes it evidence rather than a file.
ORIGINS = ("live", "fixture")


class EvidenceError(Exception):
    """The bundle is not the shape this verifier can read, so nothing can be concluded from it."""


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class GateOutcome:
    gate: str
    status: str
    checks: tuple[Check, ...]
    reason: str = ""

    @property
    def closed(self) -> bool:
        return self.status == CLOSED

    def as_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "status": self.status,
            "reason": self.reason,
            "checks": [
                {"name": check.name, "ok": check.ok, "detail": check.detail}
                for check in self.checks
            ],
        }


@dataclass(frozen=True)
class EvidenceBundle:
    """One capture: who answered, what was posted, and what the ledger held afterwards."""

    origin: str
    site_url: str
    frappe_version: str
    captured_at: str
    capture_method: str
    company: str
    currency: str
    voucher_type: str
    voucher_no: str
    financial: Mapping[str, Any]
    #: The Site's own answer for both GL Entry amount fields: {"debit": {...}, "credit": {...}}.
    precision: Mapping[str, Any]
    gl_entries: tuple[Mapping[str, Any], ...]
    count_before: int
    count_after: int
    probe_row_found: bool

    @property
    def live(self) -> bool:
        return self.origin == "live"

    def as_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "site_url": self.site_url,
            "frappe_version": self.frappe_version,
            "captured_at": self.captured_at,
            "capture_method": self.capture_method,
            "company": self.company,
            "currency": self.currency,
            "voucher_type": self.voucher_type,
            "voucher_no": self.voucher_no,
            "financial": dict(self.financial),
            "precision": dict(self.precision),
            "gl_entries": [dict(row) for row in self.gl_entries],
            "count_before": self.count_before,
            "count_after": self.count_after,
            "probe_row_found": self.probe_row_found,
        }


def _text(source: Mapping[str, Any], key: str) -> str:
    value = source.get(key)
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(f"the bundle does not carry a usable {key!r}")
    return value.strip()


def _count(source: Mapping[str, Any], key: str) -> int:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise EvidenceError(f"the bundle does not carry a usable {key!r}")
    return value


def bundle_from_mapping(raw: Mapping[str, Any]) -> EvidenceBundle:
    """Read a bundle strictly. A missing field is a refusal, never a default."""
    if not isinstance(raw, Mapping):
        raise EvidenceError("the bundle is not an object")
    origin = _text(raw, "origin")
    if origin not in ORIGINS:
        raise EvidenceError(f"origin must be one of {ORIGINS}, not {origin!r}")
    entries = raw.get("gl_entries")
    if not isinstance(entries, list) or not entries:
        raise EvidenceError("the bundle carries no GL entries, so nothing can be verified")
    for index, row in enumerate(entries):
        if not isinstance(row, Mapping):
            raise EvidenceError(f"gl_entries[{index}] is not an object")
    financial = raw.get("financial")
    precision = raw.get("precision")
    if not isinstance(financial, Mapping):
        raise EvidenceError("the bundle carries no approved snapshot")
    if not isinstance(precision, Mapping):
        raise EvidenceError("the bundle carries no precision answer from the Site")
    probe = raw.get("probe_row_found")
    if not isinstance(probe, bool):
        raise EvidenceError("the bundle does not say whether a row was found past the reported count")
    return EvidenceBundle(
        origin=origin,
        site_url=_text(raw, "site_url"),
        frappe_version=_text(raw, "frappe_version"),
        captured_at=_text(raw, "captured_at"),
        capture_method=_text(raw, "capture_method"),
        company=_text(raw, "company"),
        currency=_text(raw, "currency"),
        voucher_type=_text(raw, "voucher_type"),
        voucher_no=_text(raw, "voucher_no"),
        financial=financial,
        precision=precision,
        gl_entries=tuple(entries),
        count_before=_count(raw, "count_before"),
        count_after=_count(raw, "count_after"),
        probe_row_found=probe,
    )


def load_bundle(path: str | Path) -> EvidenceBundle:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EvidenceError(f"the evidence bundle could not be read: {exc}") from exc
    return bundle_from_mapping(raw)


def _precision(bundle: EvidenceBundle) -> CurrencyPrecision:
    """The Site's own precision answer, re-derived and required to agree across both amount fields.

    A capture that carries only one field's answer is not enough: the two fields can disagree on a
    Site, and choosing one for both is exactly what the runtime refuses to do.
    """
    answers = bundle.precision
    debit_answer = answers.get("debit")
    credit_answer = answers.get("credit")
    if not isinstance(debit_answer, Mapping) or not isinstance(credit_answer, Mapping):
        raise PrecisionUnavailable(
            "the capture does not carry the Site's answer for both GL Entry amount fields"
        )
    debit = PrecisionConfiguration.from_site_response(
        debit_answer, company=bundle.company, currency=bundle.currency, field_name="debit"
    )
    credit = PrecisionConfiguration.from_site_response(
        credit_answer, company=bundle.company, currency=bundle.currency, field_name="credit"
    )
    return resolve_gl_entry_precision(debit, credit)


def _identity_checks(bundle: EvidenceBundle) -> list[Check]:
    return [
        Check("site:identified", bool(bundle.site_url and bundle.frappe_version),
              f"{bundle.site_url} Frappe {bundle.frappe_version}"),
        Check("capture:attributed", bool(bundle.captured_at and bundle.capture_method),
              f"{bundle.capture_method} at {bundle.captured_at}"),
        Check("origin:live", bundle.live,
              "captured from a real Site" if bundle.live
              else "this bundle is a fixture: it proves the verifier, not the Site"),
    ]


def _status(gate: str, checks: list[Check], *, blocked: str = "") -> GateOutcome:
    """Decide the gate from the verification checks. Where the bundle came from is a separate question.

    `origin:live` is recorded for the reader but is not one of the checks: a fixture that verifies has
    proved the verifier, and `_origin_status` turns that into `IMPLEMENTED_NOT_VERIFIED` rather than a
    failure of the evidence.
    """
    if blocked:
        return GateOutcome(gate, BLOCKED, tuple(checks), blocked)
    decisive = [check for check in checks if check.name != "origin:live"]
    if all(check.ok for check in decisive):
        return GateOutcome(gate, CLOSED, tuple(checks))
    failed = [check.name for check in decisive if not check.ok]
    return GateOutcome(gate, OPEN, tuple(checks), "failing checks: " + ", ".join(failed))


def _origin_status(outcome: GateOutcome, bundle: EvidenceBundle) -> GateOutcome:
    """A gate does not close on a fixture, however well the fixture verifies."""
    if outcome.status != CLOSED or bundle.live:
        return outcome
    return GateOutcome(
        outcome.gate,
        IMPLEMENTED_NOT_VERIFIED,
        outcome.checks,
        "every check passed, but the bundle is a fixture; the gate needs a capture from the Site",
    )


def verify_c11(bundle: EvidenceBundle) -> GateOutcome:
    """The GL ERPNext created matches the effect the approved snapshot implies."""
    checks = _identity_checks(bundle)
    try:
        precision = _precision(bundle)
    except (PrecisionUnavailable, EvidenceError) as exc:
        checks.append(Check("precision:resolved", False, str(exc)))
        return GateOutcome("C11", BLOCKED, tuple(checks), f"the precision could not be resolved: {exc}")
    checks.append(Check("precision:resolved", True, f"{precision.decimals} decimals from {precision.source}"))
    try:
        expected = expected_gl(bundle.financial, precision=precision)
    except UnsupportedTreatment as exc:
        checks.append(Check("expected:computed", False, str(exc)))
        return GateOutcome("C11", BLOCKED, tuple(checks), f"the expected effect is unsupported: {exc}")
    checks.append(Check("expected:computed", True, f"{len(expected)} expected postings"))
    verification = verify_gl(
        list(bundle.gl_entries),
        expected,
        company=bundle.company,
        voucher_no=bundle.voucher_no,
        precision=precision,
        voucher_type=bundle.voucher_type,
    )
    checks.append(
        Check("gl:matches", verification.verified, verification.detail)
    )
    return _origin_status(_status("C11", checks), bundle)


def verify_c12(bundle: EvidenceBundle) -> GateOutcome:
    """The precision came from the Site, and the GL set is complete for the Company."""
    checks = _identity_checks(bundle)
    debit_answer = bundle.precision.get("debit")
    reported = debit_answer.get("effective_precision") if isinstance(debit_answer, Mapping) else None
    try:
        precision = _precision(bundle)
    except (PrecisionUnavailable, EvidenceError) as exc:
        # C12 does not need the precision to check the Company and the counts, so the failure is a
        # failed check rather than an unanswerable gate: the Site's answer did not reproduce.
        checks.append(Check("precision:reproduced", False, str(exc)))
    else:
        checks.append(
            Check(
                "precision:from_site",
                bool(precision.source),
                f"{precision.decimals} decimals, source: {precision.source}",
            )
        )
        checks.append(
            Check(
                "precision:reproduced",
                reported == precision.decimals,
                f"the Site reported {reported!r}, re-derived {precision.decimals}",
            )
        )
    foreign = [
        row
        for row in bundle.gl_entries
        if str(row.get("company") or "") != bundle.company
    ]
    checks.append(
        Check(
            "company:every_row_attributed",
            not foreign,
            "every GL row belongs to the Company" if not foreign
            else f"{len(foreign)} row(s) belong to another Company",
        )
    )
    checks.append(
        Check(
            "count:stable",
            bundle.count_before == bundle.count_after,
            f"count {bundle.count_before} -> {bundle.count_after} while the set was read",
        )
    )
    checks.append(
        Check(
            "count:complete",
            len(bundle.gl_entries) == bundle.count_after and not bundle.probe_row_found,
            f"{len(bundle.gl_entries)} row(s) read for a reported {bundle.count_after}, "
            f"probe row found: {bundle.probe_row_found}",
        )
    )
    return _origin_status(_status("C12", checks), bundle)


def verify(bundle: EvidenceBundle, *, gates: tuple[str, ...] = ("C11", "C12")) -> tuple[GateOutcome, ...]:
    outcomes: list[GateOutcome] = []
    for gate in gates:
        if gate == "C11":
            outcomes.append(verify_c11(bundle))
        elif gate == "C12":
            outcomes.append(verify_c12(bundle))
        else:
            outcomes.append(
                GateOutcome(gate, IMPLEMENTED_NOT_VERIFIED, (), f"{gate} is not a Site GL verification")
            )
    return tuple(outcomes)


__all__ = [
    "BLOCKED",
    "CLOSED",
    "IMPLEMENTED_NOT_VERIFIED",
    "OPEN",
    "EvidenceBundle",
    "EvidenceError",
    "GateOutcome",
    "bundle_from_mapping",
    "load_bundle",
    "verify",
    "verify_c11",
    "verify_c12",
]
