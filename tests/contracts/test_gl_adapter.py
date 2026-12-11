"""The real ERPNext GL Entry adapter, end to end.

Every test here goes through `APInvoiceActivities.verify_posting` -> `ErpNextClient.gl_entries` ->
the HTTP request the adapter builds -> the fake Site's response -> `domain.gl.verify_gl`. Nothing is
handed to the verifier as a hand-built dictionary, because a hand-built dictionary is exactly what
let the adapter's narrow field list pass its unit tests.
"""

import json

import httpx
import pytest

from finance_platform.domain.gl import (
    GL_ENTRY_FIELDS,
    REQUIRED_ENTRY_FIELDS,
    verify_gl,
    expected_gl,
)
from finance_platform.domain.precision import CurrencyPrecision
from finance_platform.integrations.erpnext.client import ErpNextClient, GLResultIncomplete
from tests.fakes import FakeErpNextSite
from tests.slice_fixtures import build, request, submitted, WORKFLOW

PRECISION = CurrencyPrecision.from_number_format("USD", "#,###.##", source="test:Currency/USD")


def client(site: FakeErpNextSite) -> ErpNextClient:
    return ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        client=site.client(),
        sleep=lambda _s: None,
    )


# -- the field list ------------------------------------------------------------------------------
def test_the_adapter_requests_every_field_the_verifier_uses():
    acts, site = build()
    _req, _payload, info, draft = submitted(acts, site)
    acts.verify_posting(request(), _payload, draft.document_name, info.approval_id)

    assert site.gl_requests, "the adapter never asked for GL entries"
    requested = set(site.gl_requests[0]["fields"])
    assert requested == set(GL_ENTRY_FIELDS)
    assert REQUIRED_ENTRY_FIELDS <= requested
    # Every field the expected-effect contract reads has to be requested, or it arrives empty.
    for field in (
        "company",
        "voucher_type",
        "voucher_no",
        "account",
        "debit",
        "credit",
        "party_type",
        "party",
        "cost_center",
        "project",
        "is_cancelled",
        "posting_date",
        "account_currency",
    ):
        assert field in requested


def test_the_site_returns_only_the_fields_that_were_requested():
    acts, site = build()
    _req, _payload, info, draft = submitted(acts, site)

    rows = client(site).find_documents(
        "GL Entry", [["voucher_no", "=", draft.document_name]], fields=["name", "account"]
    )
    assert rows
    assert set(rows[0]) == {"name", "account"}

    full = client(site).gl_entries(draft.document_name)
    assert set(full[0]) == set(GL_ENTRY_FIELDS)


def test_the_full_path_verifies_the_expected_effect_through_the_real_client():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is True, verification.detail
    assert verification.gl_entry_count == 3
    assert site.gl_requests, "the verification did not go through the adapter"


def test_a_site_that_drops_a_requested_field_fails_closed():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    original = site.handle

    def handle(request_: httpx.Request) -> httpx.Response:
        response = original(request_)
        if request_.url.path.endswith("/api/resource/GL Entry"):
            body = json.loads(response.content)
            body["data"] = [
                {key: value for key, value in row.items() if key != "company"}
                for row in body["data"]
            ]
            return httpx.Response(200, json=body)
        return response

    site.handle = handle  # type: ignore[assignment]
    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "could not be established completely" in verification.detail
    assert "company" in verification.detail


def test_a_row_the_site_never_counted_fails_closed():
    """A Site that reports more rows than it will return is not a Site whose set can be verified."""
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    original = site.handle

    def handle(request_: httpx.Request) -> httpx.Response:
        if request_.url.path == "/api/method/frappe.client.get_count":
            return httpx.Response(200, json={"message": 9})
        return original(request_)

    site.handle = handle  # type: ignore[assignment]
    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "incomplete" in verification.detail


# -- completeness beyond the first page ----------------------------------------------------------
def test_an_extra_entry_beyond_the_first_page_is_not_omitted():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    extra = dict(rows[0])
    extra.update(
        {
            "name": "gle-beyond-the-page",
            "account": "Suspense - ATL",
            "debit": 1.0,
            "credit": 0.0,
            "party_type": "",
            "party": "",
        }
    )
    rows.append(extra)
    # The Site only ever returns three rows per page, so a single request would stop at the first.
    site.gl_page_cap = 3

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is False
    assert "unexpected posting" in verification.detail
    assert len(site.gl_requests) >= 2, "the adapter did not page past the first request"


def test_a_complete_set_that_fits_the_sites_page_cap_still_verifies():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    site.gl_page_cap = 3

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is True, verification.detail


def test_a_gl_set_larger_than_the_contract_allows_is_refused():
    site = FakeErpNextSite()
    erp = client(site)
    site.gl_entries["PI-1"] = [
        {field: 0 for field in GL_ENTRY_FIELDS} | {"name": f"gle-{index}"} for index in range(4)
    ]
    with pytest.raises(GLResultIncomplete):
        erp.gl_entries("PI-1", max_entries=3)


def test_paging_is_stable_and_duplicates_are_refused():
    site = FakeErpNextSite()
    erp = client(site)
    row = {field: 0 for field in GL_ENTRY_FIELDS} | {"name": "gle-1"}
    site.gl_entries["PI-1"] = [row, row]
    site.gl_page_cap = 1
    with pytest.raises(GLResultIncomplete):
        erp.gl_entries("PI-1")


# -- identity fields are mandatory, not wildcards ------------------------------------------------
def _rows(site, name):
    return [
        {field: row.get(field) for field in GL_ENTRY_FIELDS}
        for row in site.gl_entries[name]
    ]


def _expected(payload):
    return expected_gl(payload.financial_projection(), precision=PRECISION)


@pytest.mark.parametrize("field", ["company", "voucher_no", "voucher_type", "account"])
def test_a_row_that_blanked_an_identity_field_cannot_pass(field):
    acts, site = build()
    _req, payload, info, draft = submitted(acts, site)
    rows = _rows(site, draft.document_name)
    rows[1][field] = ""

    result = verify_gl(
        rows,
        _expected(payload),
        company="Acme Trading LLC",
        voucher_no=draft.document_name,
        precision=PRECISION,
    )
    assert result.verified is False
    assert any("cannot be attributed" in reason for reason in result.reasons)


@pytest.mark.parametrize("field", ["company", "voucher_no", "voucher_type"])
def test_a_row_missing_an_identity_field_is_never_a_wildcard(field):
    acts, site = build()
    _req, payload, info, draft = submitted(acts, site)
    rows = _rows(site, draft.document_name)
    rows[1].pop(field)

    result = verify_gl(
        rows,
        _expected(payload),
        company="Acme Trading LLC",
        voucher_no=draft.document_name,
        precision=PRECISION,
    )
    assert result.verified is False
    assert any("does not carry" in reason for reason in result.reasons)


def test_a_cancelled_entry_on_the_submitted_voucher_fails_verification():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    cancelled = dict(site.gl_entries[draft.document_name][1])
    cancelled.update({"name": "gle-cancelled", "is_cancelled": 1})
    site.gl_entries[draft.document_name].append(cancelled)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is False
    assert "cancelled" in verification.detail


def test_the_precision_used_is_recorded_in_the_evidence():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    record = [r for r in acts._evidence_log(req).records if r.kind.startswith("posting_")][-1]
    assert record.detail["precision"]["decimals"] == 2
    assert record.detail["precision"]["minor_unit"] == "0.01"
    assert record.detail["precision"]["source"] == "erpnext:Currency/USD.number_format"
    assert record.detail["tolerance"] == "0.01"


def test_a_site_that_does_not_use_the_currency_number_format_cannot_be_verified():
    site = FakeErpNextSite(use_currency_number_format=False)
    acts, _ = build(site)
    req, payload, info, draft = submitted(acts, site)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "precision could not be resolved" in verification.detail
