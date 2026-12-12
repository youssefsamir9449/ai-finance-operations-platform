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
from typing import Any, Mapping, cast

from finance_platform.domain.gl import UnsupportedTreatment, expected_gl, verify_gl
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


def _is_cancelled(value: Any) -> bool:
    """Read an explicit Frappe Check value without treating unknown data as false."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return value == 1
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"0", "no", "false", "n"}:
            return False
        if normalized in {"1", "yes", "true", "y"}:
            return True
    raise EvidenceError("is_cancelled is missing or is not a recognized Frappe Check value")


def bundle_from_mapping(raw: Any) -> EvidenceBundle:
    """Read a bundle strictly. A missing field is a refusal, never a default."""
    if not isinstance(raw, Mapping):
        raise EvidenceError("the bundle is not an object")
    raw = cast(Mapping[str, Any], raw)
    origin = _text(raw, "origin")
    if origin not in ORIGINS:
        raise EvidenceError(f"origin must be one of {ORIGINS}, not {origin!r}")
    entries_raw: Any = raw.get("gl_entries")
    if not isinstance(entries_raw, list) or not entries_raw:
        raise EvidenceError("the bundle carries no GL entries, so nothing can be verified")
    entries: list[Any] = cast(list[Any], entries_raw)
    typed_entries: list[Mapping[str, Any]] = []
    for index, row in enumerate(entries):
        if not isinstance(row, Mapping):
            raise EvidenceError(f"gl_entries[{index}] is not an object")
        typed_entries.append(cast(Mapping[str, Any], row))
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
        financial=cast(Mapping[str, Any], financial),
        precision=cast(Mapping[str, Any], precision),
        gl_entries=tuple(typed_entries),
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
        cast(Mapping[str, Any], debit_answer),
        company=bundle.company,
        currency=bundle.currency,
        field_name="debit",
    )
    credit = PrecisionConfiguration.from_site_response(
        cast(Mapping[str, Any], credit_answer),
        company=bundle.company,
        currency=bundle.currency,
        field_name="credit",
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


def verify_c12(
    bundle: EvidenceBundle,
    *,
    additional_bundles: tuple[EvidenceBundle, ...] = (),
) -> GateOutcome:
    """Verify complete GL captures and require zero- and three-decimal Company coverage.

    Each capture is checked independently. C12 closes only when the evidence includes two distinct
    Companies on the same Site: one whose Site-resolved precision is zero and one whose precision is
    three decimals. A single otherwise-valid capture is not evidence of both configurations.
    """
    captures = (bundle, *additional_bundles)
    checks: list[Check] = [
        Check(
            "site:identified",
            all(item.site_url and item.frappe_version for item in captures),
            "every capture identifies its Site and Frappe version",
        ),
        Check(
            "capture:attributed",
            all(item.captured_at and item.capture_method for item in captures),
            "every capture records its time and method",
        ),
        Check(
            "origin:live",
            all(item.live for item in captures),
            "all captures came from a real Site" if all(item.live for item in captures)
            else "at least one bundle is a fixture: it proves the verifier, not the Site",
        ),
        Check(
            "site:consistent",
            len({(item.site_url, item.frappe_version) for item in captures}) == 1,
            "all captures identify the same Site and Frappe version",
        ),
    ]
    precision_by_company: dict[str, int] = {}
    for index, capture in enumerate(captures):
        prefix = f"capture[{index}]:"
        debit_answer: Any = capture.precision.get("debit")
        reported: Any = (
            cast(Mapping[str, Any], debit_answer).get("effective_precision")
            if isinstance(debit_answer, Mapping)
            else None
        )
        try:
            precision = _precision(capture)
        except (PrecisionUnavailable, EvidenceError) as exc:
            checks.append(Check(prefix + "precision:reproduced", False, str(exc)))
        else:
            precision_by_company[capture.company] = precision.decimals
            checks.append(
                Check(
                    prefix + "precision:from_site",
                    bool(precision.source),
                    f"{capture.company}: {precision.decimals} decimals from {precision.source}",
                )
            )
            checks.append(
                Check(
                    prefix + "precision:reproduced",
                    reported == precision.decimals,
                    f"the Site reported {reported!r}, re-derived {precision.decimals}",
                )
            )

        foreign = [
            row for row in capture.gl_entries
            if str(row.get("company") or "") != capture.company
        ]
        checks.append(
            Check(
                prefix + "company:every_row_attributed",
                not foreign,
                "every GL row belongs to the Company" if not foreign
                else f"{len(foreign)} row(s) belong to another Company",
            )
        )
        wrong_voucher = [
            row for row in capture.gl_entries
            if str(row.get("voucher_type") or "") != capture.voucher_type
            or str(row.get("voucher_no") or "") != capture.voucher_no
        ]
        checks.append(
            Check(
                prefix + "voucher:every_row_attributed",
                not wrong_voucher,
                "every GL row belongs to the requested voucher"
                if not wrong_voucher
                else f"{len(wrong_voucher)} row(s) belong to a different voucher type or number",
            )
        )
        cancelled: list[int] = []
        invalid_cancellation: list[int] = []
        for row_index, row in enumerate(capture.gl_entries):
            if "is_cancelled" not in row:
                invalid_cancellation.append(row_index)
                continue
            try:
                row_cancelled = _is_cancelled(row["is_cancelled"])
            except EvidenceError:
                invalid_cancellation.append(row_index)
            else:
                if row_cancelled:
                    cancelled.append(row_index)
        checks.append(
            Check(
                prefix + "gl:cancellation_flags_valid",
                not invalid_cancellation,
                "every GL row carries a recognized is_cancelled value"
                if not invalid_cancellation
                else f"{len(invalid_cancellation)} row(s) have missing or invalid is_cancelled values",
            )
        )
        checks.append(
            Check(
                prefix + "gl:no_cancelled_entries",
                not cancelled,
                "no GL row is cancelled" if not cancelled
                else f"{len(cancelled)} cancelled GL row(s) are present",
            )
        )
        checks.append(
            Check(
                prefix + "count:stable",
                capture.count_before == capture.count_after,
                f"count {capture.count_before} -> {capture.count_after} while the set was read",
            )
        )
        checks.append(
            Check(
                prefix + "count:complete",
                len(capture.gl_entries) == capture.count_after and not capture.probe_row_found,
                f"{len(capture.gl_entries)} row(s) read for a reported {capture.count_after}, "
                f"probe row found: {capture.probe_row_found}",
            )
        )

    has_zero = any(decimals == 0 for decimals in precision_by_company.values())
    has_three = any(decimals == 3 for decimals in precision_by_company.values())
    distinct_companies = len(precision_by_company) >= 2
    checks.append(
        Check(
            "precision:zero_and_three_decimal_companies",
            has_zero and has_three and distinct_companies,
            "captures cover distinct zero- and three-decimal Companies"
            if has_zero and has_three and distinct_companies
            else "C12 requires Site-resolved precision evidence for two distinct Companies: "
            f"zero decimals present={has_zero}, three decimals present={has_three}, "
            f"Companies covered={len(precision_by_company)}",
        )
    )
    outcome = _status("C12", checks)
    if outcome.status == CLOSED and not all(item.live for item in captures):
        return GateOutcome(
            "C12",
            IMPLEMENTED_NOT_VERIFIED,
            outcome.checks,
            "every check passed, but at least one bundle is a fixture; C12 needs live Site captures",
        )
    return outcome


def verify(
    bundle: EvidenceBundle,
    *,
    gates: tuple[str, ...] = ("C11", "C12"),
    additional_bundles: tuple[EvidenceBundle, ...] = (),
) -> tuple[GateOutcome, ...]:
    outcomes: list[GateOutcome] = []
    for gate in gates:
        if gate == "C11":
            outcomes.append(verify_c11(bundle))
        elif gate == "C12":
            outcomes.append(verify_c12(bundle, additional_bundles=additional_bundles))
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
