"""C11 and C12 on captured evidence: what a bundle can prove, and what it never can.

The rule these tests exist to hold is that a gate does not close on a fixture. Every bundle here is a
fixture, and the ones that verify completely come back `IMPLEMENTED_NOT_VERIFIED` rather than `CLOSED`,
because verifying a file proves the verifier and not the Site.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from finance_platform.verification.site_evidence import (
    BLOCKED,
    CLOSED,
    IMPLEMENTED_NOT_VERIFIED,
    OPEN,
    EvidenceError,
    bundle_from_mapping,
    load_bundle,
    verify,
    verify_c11,
    verify_c12,
)
from tests.fakes import precision_message
from tests.unit.test_gl import COMPANY, VOUCHER, correct_entries, financial

CURRENCY = "USD"


def bundle(**overrides) -> dict:
    """A capture shaped like the one a run on a real Site would produce."""
    values = {
        "origin": "fixture",
        "site_url": "https://staging.erp.example.test",
        "frappe_version": "15.30.0",
        "captured_at": "2026-12-11T21:00:00+00:00",
        "capture_method": "platform.staging.collect-evidence C11/C12",
        "company": COMPANY,
        "currency": CURRENCY,
        "voucher_type": "Purchase Invoice",
        "voucher_no": VOUCHER,
        "financial": financial(),
        "precision": {
            "debit": precision_message(COMPANY, CURRENCY, "debit"),
            "credit": precision_message(COMPANY, CURRENCY, "credit"),
        },
        "gl_entries": correct_entries(),
        "count_before": 3,
        "count_after": 3,
        "probe_row_found": False,
    }
    values.update(overrides)
    return values


def live(**overrides) -> dict:
    return bundle(origin="live", **overrides)


def _zero_and_three_decimal_live_captures():
    zero_company = "Zero Decimal Company"
    three_company = "Three Decimal Company"
    zero_currency = "JPY"
    three_currency = "KWD"

    def precision_for(company: str, currency: str, field: str, number_format: str, decimals: int):
        return precision_message(
            company,
            currency,
            field,
            currency_number_format=number_format,
            effective_precision=decimals,
            effective_number_format=number_format,
            smallest_currency_fraction_value="1" if decimals == 0 else "0.001",
        )

    zero_precision = {
        "debit": precision_for(zero_company, zero_currency, "debit", "#.###", 0),
        "credit": precision_for(zero_company, zero_currency, "credit", "#.###", 0),
    }
    three_precision = {
        "debit": precision_for(three_company, three_currency, "debit", "#,###.###", 3),
        "credit": precision_for(three_company, three_currency, "credit", "#,###.###", 3),
    }
    zero = live(
        company=zero_company,
        currency=zero_currency,
        precision=zero_precision,
        gl_entries=[{**row, "company": zero_company} for row in correct_entries()],
    )
    three = live(
        company=three_company,
        currency=three_currency,
        precision=three_precision,
        gl_entries=[{**row, "company": three_company} for row in correct_entries()],
    )
    return bundle_from_mapping(zero), bundle_from_mapping(three)


def _verify_two_captures(captures):
    (outcome,) = verify(
        captures[0],
        gates=("C12",),
        additional_bundles=(captures[1],),
    )
    return outcome


def _update_capture(captures, index, update):
    changed = list(captures)
    raw = changed[index].as_dict()
    update(raw)
    changed[index] = bundle_from_mapping(raw)
    return tuple(changed)


# -- the verifier works, and still refuses to close a gate on a fixture ----
def test_a_complete_fixture_bundle_verifies_but_does_not_close_a_gate():
    outcome = verify_c11(bundle_from_mapping(bundle()))
    assert outcome.status == IMPLEMENTED_NOT_VERIFIED
    # Every verification check passed; the only check that is not ok is the one that says where the
    # bundle came from, which is exactly what keeps the gate open.
    assert [check.name for check in outcome.checks if not check.ok] == ["origin:live"]
    assert "fixture" in outcome.reason


def test_a_complete_live_bundle_closes_c11():
    outcome = verify_c11(bundle_from_mapping(live()))
    assert outcome.status == CLOSED
    assert outcome.closed is True


def test_one_live_company_cannot_close_c12_without_both_precision_cases():
    outcome = verify_c12(bundle_from_mapping(live()))
    assert outcome.status == OPEN
    assert "precision:zero_and_three_decimal_companies" in outcome.reason


def test_both_gates_are_reported_by_verify():
    outcomes = verify(bundle_from_mapping(live()))
    assert [outcome.gate for outcome in outcomes] == ["C11", "C12"]
    assert outcomes[0].status == CLOSED
    assert outcomes[1].status == OPEN


def test_a_gate_this_verifier_does_not_check_is_refused():
    (outcome,) = verify(bundle_from_mapping(live()), gates=("A18",))
    assert outcome.status == IMPLEMENTED_NOT_VERIFIED
    assert "not a Site GL verification" in outcome.reason


# -- a bundle that cannot answer is blocked, not passed ----------------
def test_a_bundle_without_the_precision_answer_is_blocked():
    raw = bundle()
    del raw["precision"]
    with pytest.raises(EvidenceError):
        bundle_from_mapping(raw)


def test_a_precision_answer_for_another_company_is_blocked():
    raw = live(
        precision={
            "debit": precision_message("Another Company LLC", CURRENCY, "debit"),
            "credit": precision_message("Another Company LLC", CURRENCY, "credit"),
        }
    )
    assert verify_c11(bundle_from_mapping(raw)).status == BLOCKED


def test_a_precision_answer_that_does_not_reproduce_is_open():
    raw = live(
        precision={
            "debit": precision_message(COMPANY, CURRENCY, "debit", effective_precision=4),
            "credit": precision_message(COMPANY, CURRENCY, "credit"),
        }
    )
    outcome = verify_c12(bundle_from_mapping(raw))
    assert outcome.status == OPEN
    assert "precision:reproduced" in outcome.reason


def test_a_bundle_with_no_gl_entries_is_refused():
    raw = bundle(gl_entries=[])
    with pytest.raises(EvidenceError):
        bundle_from_mapping(raw)


def test_a_bundle_that_does_not_say_whether_a_probe_row_was_found_is_refused():
    raw = bundle()
    del raw["probe_row_found"]
    with pytest.raises(EvidenceError):
        bundle_from_mapping(raw)


def test_a_bundle_with_an_unknown_origin_is_refused():
    with pytest.raises(EvidenceError):
        bundle_from_mapping(bundle(origin="probably-real"))


@pytest.mark.parametrize("field", ["site_url", "frappe_version", "captured_at", "capture_method"])
def test_a_bundle_that_does_not_identify_its_capture_is_refused(field):
    raw = bundle()
    del raw[field]
    with pytest.raises(EvidenceError):
        bundle_from_mapping(raw)


# -- C11: the ledger has to match the approved effect ------------------
def test_a_gl_set_that_differs_from_the_expected_effect_is_open():
    entries = correct_entries()
    entries[1]["debit"] = 99.00
    entries[1]["debit_in_account_currency"] = 99.00
    outcome = verify_c11(bundle_from_mapping(live(gl_entries=entries)))
    assert outcome.status == OPEN
    assert "gl:matches" in outcome.reason


def test_a_gl_row_from_another_company_is_open():
    entries = correct_entries()
    entries[2]["company"] = "Other Company LLC"
    outcome = verify_c11(bundle_from_mapping(live(gl_entries=entries)))
    assert outcome.status == OPEN


def test_an_unsupported_document_is_blocked_not_closed():
    raw = live(financial=financial(header={**financial()["header"], "is_return": "1"}))
    outcome = verify_c11(bundle_from_mapping(raw))
    assert outcome.status == BLOCKED
    assert "unsupported" in outcome.reason.lower()


# -- C12: precision and Company completeness ---------------------------
def test_a_row_of_another_company_fails_the_company_check():
    entries = correct_entries()
    entries[0]["company"] = "Other Company LLC"
    outcome = verify_c12(bundle_from_mapping(live(gl_entries=entries)))
    assert outcome.status == OPEN
    assert "company:every_row_attributed" in outcome.reason


def test_a_count_that_moved_while_the_set_was_read_is_open():
    outcome = verify_c12(bundle_from_mapping(live(count_before=3, count_after=4)))
    assert outcome.status == OPEN
    assert "count:stable" in outcome.reason


def test_a_row_past_the_reported_count_is_open():
    outcome = verify_c12(bundle_from_mapping(live(probe_row_found=True)))
    assert outcome.status == OPEN
    assert "count:complete" in outcome.reason


def test_fewer_rows_than_the_reported_count_is_open():
    outcome = verify_c12(bundle_from_mapping(live(count_after=4, count_before=4)))
    assert outcome.status == OPEN
    assert "count:complete" in outcome.reason


def test_c12_rejects_a_row_for_a_different_voucher_type():
    entries = correct_entries()
    entries[0]["voucher_type"] = "Journal Entry"
    outcome = verify_c12(bundle_from_mapping(live(gl_entries=entries)))
    assert outcome.status == OPEN
    assert "voucher:every_row_attributed" in outcome.reason


def test_c12_rejects_a_row_for_a_different_voucher_number():
    entries = correct_entries()
    entries[0]["voucher_no"] = "PI-OTHER"
    outcome = verify_c12(bundle_from_mapping(live(gl_entries=entries)))
    assert outcome.status == OPEN
    assert "voucher:every_row_attributed" in outcome.reason


def test_c12_rejects_cancelled_gl_entries():
    entries = correct_entries()
    entries[0]["is_cancelled"] = 1
    outcome = verify_c12(bundle_from_mapping(live(gl_entries=entries)))
    assert outcome.status == OPEN
    assert "gl:no_cancelled_entries" in outcome.reason


def test_a_complete_live_bundle_closes_c12_through_public_verify():
    captures = _zero_and_three_decimal_live_captures()
    outcome = _verify_two_captures(captures)
    assert outcome.status == CLOSED
    assert "precision:zero_and_three_decimal_companies" not in outcome.reason



def test_public_verify_does_not_close_c12_when_all_valid_captures_are_fixtures():
    captures = _zero_and_three_decimal_live_captures()
    fixture_bundles = []
    for capture in captures:
        raw = capture.as_dict()
        raw["origin"] = "fixture"
        fixture_bundles.append(bundle_from_mapping(raw))

    primary_bundle, second_bundle = fixture_bundles
    (outcome,) = verify(
        primary_bundle,
        gates=("C12",),
        additional_bundles=(second_bundle,),
    )

    assert outcome.status == IMPLEMENTED_NOT_VERIFIED
    assert outcome.status != CLOSED
    assert "fixture" in outcome.reason
    assert "live Site captures" in outcome.reason
    checks = {check.name: check.ok for check in outcome.checks}
    assert checks["precision:zero_and_three_decimal_companies"] is True
    assert [check.name for check in outcome.checks if not check.ok] == ["origin:live"]


@pytest.mark.parametrize("value", [False, 0, "0", "No", "false", "N"])
def test_c12_accepts_recognized_not_cancelled_values(value):
    raw = live()
    raw["gl_entries"][0]["is_cancelled"] = value
    outcome = verify_c12(bundle_from_mapping(raw))
    checks = {check.name: check.ok for check in outcome.checks}
    assert checks["capture[0]:gl:cancellation_flags_valid"] is True
    assert checks["capture[0]:gl:no_cancelled_entries"] is True


@pytest.mark.parametrize("value", [True, 1, "1", "Yes", "true", "Y"])
def test_c12_rejects_recognized_cancelled_values(value):
    raw = live()
    raw["gl_entries"][0]["is_cancelled"] = value
    outcome = verify_c12(bundle_from_mapping(raw))
    checks = {check.name: check.ok for check in outcome.checks}
    assert checks["capture[0]:gl:cancellation_flags_valid"] is True
    assert checks["capture[0]:gl:no_cancelled_entries"] is False
    assert outcome.status == OPEN


def test_c12_rejects_a_row_missing_is_cancelled():
    raw = live()
    del raw["gl_entries"][0]["is_cancelled"]
    outcome = verify_c12(bundle_from_mapping(raw))
    assert outcome.status == OPEN
    checks = {check.name: check.ok for check in outcome.checks}
    assert checks["capture[0]:gl:cancellation_flags_valid"] is False


@pytest.mark.parametrize("value", [None, "", "not-a-check", 2, 0.0, {}])
def test_c12_rejects_missing_or_unrecognized_is_cancelled_values(value):
    raw = live()
    raw["gl_entries"][0]["is_cancelled"] = value
    outcome = verify_c12(bundle_from_mapping(raw))
    assert outcome.status == OPEN
    checks = {check.name: check.ok for check in outcome.checks}
    assert checks["capture[0]:gl:cancellation_flags_valid"] is False


def test_public_verify_does_not_close_c12_with_one_live_company():
    (outcome,) = verify(bundle_from_mapping(live()), gates=("C12",))
    assert outcome.status == OPEN
    assert "precision:zero_and_three_decimal_companies" in outcome.reason


def test_public_verify_requires_additional_c12_captures_from_the_same_site():
    captures = _zero_and_three_decimal_live_captures()
    other_site = _update_capture(
        captures,
        1,
        lambda raw: raw.update(site_url="https://another-staging.erp.example.test"),
    )
    outcome = _verify_two_captures(other_site)
    assert outcome.status == OPEN
    assert "site:consistent" in outcome.reason


@pytest.mark.parametrize("capture_index", [0, 1])
def test_public_verify_rejects_a_cancelled_row_in_either_capture(capture_index):
    captures = _zero_and_three_decimal_live_captures()
    changed = _update_capture(
        captures,
        capture_index,
        lambda raw: raw["gl_entries"][0].update(is_cancelled="Yes"),
    )
    outcome = _verify_two_captures(changed)
    assert outcome.status == OPEN
    assert f"capture[{capture_index}]:gl:no_cancelled_entries" in outcome.reason


@pytest.mark.parametrize(
    ("field", "value"),
    [("voucher_type", "Journal Entry"), ("voucher_no", "JV-OTHER")],
)
@pytest.mark.parametrize("capture_index", [0, 1])
def test_public_verify_rejects_wrong_voucher_identity_in_either_capture(capture_index, field, value):
    captures = _zero_and_three_decimal_live_captures()
    changed = _update_capture(
        captures,
        capture_index,
        lambda raw: raw["gl_entries"][0].update({field: value}),
    )
    outcome = _verify_two_captures(changed)
    assert outcome.status == OPEN
    assert f"capture[{capture_index}]:voucher:every_row_attributed" in outcome.reason


@pytest.mark.parametrize("capture_index", [0, 1])
def test_public_verify_rejects_a_missing_cancellation_flag_in_either_capture(capture_index):
    captures = _zero_and_three_decimal_live_captures()

    def remove_flag(raw):
        del raw["gl_entries"][0]["is_cancelled"]

    changed = _update_capture(captures, capture_index, remove_flag)
    outcome = _verify_two_captures(changed)
    assert outcome.status == OPEN
    assert f"capture[{capture_index}]:gl:cancellation_flags_valid" in outcome.reason


@pytest.mark.parametrize("capture_index", [0, 1])
@pytest.mark.parametrize("value", [None, "", "unrecognized"])
def test_public_verify_rejects_invalid_cancellation_values_in_either_capture(capture_index, value):
    captures = _zero_and_three_decimal_live_captures()
    changed = _update_capture(
        captures,
        capture_index,
        lambda raw: raw["gl_entries"][0].update(is_cancelled=value),
    )
    outcome = _verify_two_captures(changed)
    assert outcome.status == OPEN
    assert f"capture[{capture_index}]:gl:cancellation_flags_valid" in outcome.reason


def test_public_verify_keeps_c11_scoped_to_the_original_bundle():
    primary = bundle_from_mapping(live())
    invalid_additional = bundle_from_mapping(
        live(gl_entries=[
            {**row, "debit": 999.00} if index == 0 else row
            for index, row in enumerate(correct_entries())
        ])
    )
    (outcome,) = verify(
        primary,
        gates=("C11",),
        additional_bundles=(invalid_additional,),
    )
    assert outcome.status == CLOSED


# -- reading a bundle from disk ----------------------------------------
def test_a_bundle_round_trips_through_a_file(tmp_path):
    path = tmp_path / "c11-c12.json"
    path.write_text(json.dumps(bundle()), encoding="utf-8")
    assert verify_c11(load_bundle(path)).status == IMPLEMENTED_NOT_VERIFIED


def test_a_file_that_is_not_a_bundle_is_refused(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(EvidenceError):
        load_bundle(path)


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(EvidenceError):
        load_bundle(tmp_path / "absent.json")


def test_the_outcome_serialises_with_its_checks():
    payload = verify_c11(bundle_from_mapping(live())).as_dict()
    assert payload["gate"] == "C11"
    assert payload["status"] == CLOSED
    assert {check["name"] for check in payload["checks"]} >= {"gl:matches", "precision:resolved"}


def test_the_bundle_serialises_without_losing_the_capture_identity():
    restored = bundle_from_mapping(bundle()).as_dict()
    assert restored["site_url"] == "https://staging.erp.example.test"
    assert restored["capture_method"].startswith("platform.staging")
    assert Path(".").exists()
