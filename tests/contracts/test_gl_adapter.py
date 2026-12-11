"""The real ERPNext GL Entry adapter, end to end.

Every test here goes through `APInvoiceActivities.verify_posting` -> `ErpNextClient.verify_posted` ->
`ErpNextClient.gl_entries` -> the HTTP requests the adapter builds -> the fake Site's responses ->
`domain.gl.verify_gl`. Nothing is handed to the verifier as a hand-built dictionary, because a
hand-built dictionary is exactly what let the adapter's narrow field list pass its unit tests.
"""

import json

import httpx
import pytest

from finance_platform.domain.gl import (
    GL_ENTRY_FIELDS,
    REQUIRED_ENTRY_FIELDS,
    expected_gl,
    verify_gl,
)
from finance_platform.domain.precision import CurrencyPrecision, PrecisionUnavailable
from finance_platform.integrations.base import VerificationError
from finance_platform.integrations.erpnext.client import (
    ErpNextCompanyBinding,
    GLResponseMalformed,
    GLResultIncomplete,
    PostingUnverifiable,
    ErpNextClient,
)
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from tests.harness import PermissiveAuthorizer
from tests.fakes import FakeErpNextSite
from tests.slice_fixtures import build, request, submitted

COMPANY = "Acme Trading LLC"
VOUCHER_TYPE = "Purchase Invoice"
PRECISION = CurrencyPrecision.from_number_format("USD", "#,###.##", source="test")


def client(site: FakeErpNextSite) -> ErpNextClient:
    return ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        authorizer=PermissiveAuthorizer(),
        company_binding=ErpNextCompanyBinding(
            customer_id="cust-a", site="acme.frappe.test", site_base_url="https://erp.example.test",
            secret_path="customers/cust-a/erpnext", legal_entity="ATL",
            company=COMPANY, currency="USD",
        ),
        idempotency=InMemoryIdempotencyStore(),
        client=site.client(),
        sleep=lambda _s: None,
    )


def precision_for(site: FakeErpNextSite, company: str = COMPANY, currency: str = "USD"):
    return client(site).currency_precision(company=company, currency=currency)


def expected_filters(name: str, company: str = COMPANY) -> list[list[str]]:
    return [
        ["voucher_no", "=", name],
        ["voucher_type", "=", VOUCHER_TYPE],
        ["company", "=", company],
    ]


def patch(site: FakeErpNextSite, matcher, response) -> None:
    """Answer one specific request differently, to simulate a Site that misbehaves."""
    original = site.handle

    def handle(request_: httpx.Request) -> httpx.Response:
        if matcher(request_):
            return response(request_)
        return original(request_)

    site.handle = handle  # type: ignore[assignment]


def is_count(request_: httpx.Request) -> bool:
    return request_.url.path.startswith("/api/v2/doctype/") and request_.url.path.endswith("/count")


def is_rows(request_: httpx.Request) -> bool:
    return request_.url.path == "/api/resource/GL Entry"


# -- the field list and the query scope ----------------------------------------------------------
def test_the_adapter_requests_every_field_the_verifier_uses():
    acts, site = build()
    _req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(request(), payload, draft.document_name, info.approval_id)

    assert site.gl_requests, "the adapter never asked for GL entries"
    requested = set(site.gl_requests[0]["fields"])
    assert requested == set(GL_ENTRY_FIELDS)
    assert REQUIRED_ENTRY_FIELDS <= requested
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


def test_every_gl_request_carries_the_exact_three_filters():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    filters = expected_filters(draft.document_name)
    assert site.gl_requests
    for entry in site.gl_requests:
        assert entry["filters"] == filters
    # The count is read before and after the pages, with the same filters.
    assert site.gl_counts == [3, 3]


def test_the_count_uses_the_v2_route_and_its_data_envelope():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    counted = [path for method, path in site.requests if path.endswith("/count")]
    assert counted == ["/api/v2/doctype/GL Entry/count", "/api/v2/doctype/GL Entry/count"]
    deprecated = [path for _method, path in site.requests if "frappe.client.get_count" in path]
    assert deprecated == [], "the deprecated v1 count RPC must not be called"


def test_the_site_returns_only_the_fields_that_were_requested():
    acts, site = build()
    _req, _payload, info, draft = submitted(acts, site)

    rows = client(site).find_documents(
        "GL Entry", expected_filters(draft.document_name), fields=["name", "account"]
    )
    assert rows
    assert set(rows[0]) == {"name", "account"}

    full = client(site).gl_entries(
        draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
    )
    assert set(full[0]) == set(GL_ENTRY_FIELDS)


def test_the_full_path_verifies_the_expected_effect_through_the_real_client():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is True, verification.detail
    assert verification.gl_entry_count == 3
    assert site.gl_requests, "the verification did not go through the adapter"


# -- the query scope -----------------------------------------------------------------------------
def test_a_row_of_another_voucher_type_with_the_same_number_is_excluded():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    foreign = dict(rows[0])
    foreign.update({"name": "gle-other-type", "voucher_type": "Journal Entry"})
    rows.append(foreign)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is True, verification.detail
    assert verification.gl_entry_count == 3


def test_a_row_of_another_company_with_the_same_number_is_excluded():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    foreign = dict(rows[0])
    foreign.update({"name": "gle-other-company", "company": "Acme Foods LLC"})
    rows.append(foreign)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is True, verification.detail
    assert verification.gl_entry_count == 3


@pytest.mark.parametrize("missing", ["company", "voucher_type", "voucher_no"])

def test_a_site_ignoring_the_company_filter_cannot_return_foreign_gl_rows():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    original = site.handle

    def ignore_company_filter(request_: httpx.Request) -> httpx.Response:
        response = original(request_)
        if is_rows(request_):
            body = json.loads(response.content)
            if body.get("data"):
                foreign = dict(body["data"][0])
                foreign.update({"name": "gle-foreign-company", "company": "Acme Foods LLC"})
                body["data"] = [foreign]
                return httpx.Response(200, json=body)
        return response

    site.handle = ignore_company_filter  # type: ignore[assignment]
    with pytest.raises(GLResultIncomplete, match="company") :
        client(site).gl_entries(draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE)
    assert any(path == "/api/resource/GL Entry" for _method, path in site.requests)

def test_a_gl_read_without_its_scope_fails_closed(missing):
    site = FakeErpNextSite()
    erp = client(site)
    arguments = {
        "voucher_no": "PI-1",
        "company": COMPANY,
        "voucher_type": VOUCHER_TYPE,
    }
    arguments[missing] = ""
    with pytest.raises(GLResultIncomplete):
        erp.gl_entries(**arguments)
    assert site.requests == [], "a missing filter must never become an unfiltered request"


# -- completeness --------------------------------------------------------------------------------
def test_a_site_that_drops_a_requested_field_fails_closed():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)

    original = site.handle

    def handle(request_: httpx.Request) -> httpx.Response:
        response = original(request_)
        if is_rows(request_):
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
    assert "company" in verification.detail


def test_a_row_the_site_never_counted_fails_closed():
    """A count higher than the rows the Site will return is not a verifiable set."""
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    site.gl_count_override = 9

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "incomplete" in verification.detail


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


def test_a_count_one_row_lower_than_the_data_is_refused():
    """The probe past the counted range is what catches an under-reporting count."""
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    extra = dict(rows[0])
    extra.update({"name": "gle-hidden", "account": "Suspense - ATL", "debit": 1.0, "credit": 0.0})
    rows.append(extra)
    # The count is one short and the page is full, so only the probe past the counted range can
    # notice the extra row.
    site.gl_count_override = 3
    site.gl_page_cap = 3

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is False
    assert "further row exists" in verification.detail


def test_a_count_that_changes_between_reads_is_refused():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    site.gl_count_sequence = [3, 4]

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is False
    assert "changed from 3 to 4" in verification.detail


def test_an_empty_middle_page_is_refused():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    site.gl_page_cap = 1

    def empty_second_page(request_: httpx.Request) -> bool:
        return is_rows(request_) and request_.url.params.get("limit_start") == "1"

    patch(site, empty_second_page, lambda _r: httpx.Response(200, json={"data": []}))

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "incomplete" in verification.detail


def test_a_complete_set_that_fits_the_sites_page_cap_still_verifies():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    site.gl_page_cap = 3

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is True, verification.detail


def test_a_gl_set_larger_than_the_contract_allows_is_refused():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    site.gl_count_override = 2001

    with pytest.raises(GLResultIncomplete):
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )
    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "2001" in verification.detail


def test_paging_is_stable_and_duplicates_are_refused():
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    site.gl_entries[draft.document_name] = [rows[0], rows[0], rows[1]]
    site.gl_page_cap = 1
    with pytest.raises(GLResultIncomplete):
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"message": 3},
        {"data": "3"},
        {"data": True},
        {"data": None},
        {"data": -1},
        {"data": 3.5},
        {},
    ],
)
def test_a_malformed_count_response_fails_closed(payload):
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    patch(site, is_count, lambda _r: httpx.Response(200, json=payload))

    with pytest.raises(GLResultIncomplete):
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )


def test_a_failing_count_request_fails_closed():
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    patch(site, is_count, lambda _r: httpx.Response(500, text="unavailable"))

    with pytest.raises(Exception):
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )


def test_an_unexpected_probe_response_fails_closed():
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)

    def probe(request_: httpx.Request) -> bool:
        return is_rows(request_) and request_.url.params.get("limit_page_length") == "1"

    patch(site, probe, lambda _r: httpx.Response(200, json={"data": [{"name": "gle-extra"}]}))

    with pytest.raises(GLResultIncomplete):
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )


def test_a_stable_valid_result_is_returned_in_full():
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    entries = client(site).gl_entries(
        draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
    )
    assert len(entries) == 3
    assert {row["voucher_no"] for row in entries} == {draft.document_name}
    assert {row["company"] for row in entries} == {COMPANY}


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
        company=COMPANY,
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
        company=COMPANY,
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


# -- one verification path -----------------------------------------------------------------------
def test_the_client_has_no_balance_only_success_path():
    """A balanced journal allocated to the wrong account is refused by every public path."""
    acts, site = build()
    _req, payload, info, draft = submitted(acts, site)
    site.gl_entries[draft.document_name][1]["account"] = "Other Expenses - ATL"

    precision = precision_for(site)
    verification = client(site).verify_posted(
        VOUCHER_TYPE,
        draft.document_name,
        financial=payload.financial_projection(),
        precision=precision,
        company=COMPANY,
    )
    assert verification.verified is False
    assert "missing posting" in verification.detail
    assert "unexpected posting" in verification.detail

    with pytest.raises(VerificationError):
        client(site).require_posted(
            VOUCHER_TYPE,
            draft.document_name,
            financial=payload.financial_projection(),
            precision=precision,
            company=COMPANY,
        )

    activity = acts.verify_posting(request(), payload, draft.document_name, info.approval_id)
    assert activity.verified is False


def test_the_client_refuses_to_verify_without_the_approved_content():
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    with pytest.raises(PostingUnverifiable):
        client(site).verify_posted(
            VOUCHER_TYPE,
            draft.document_name,
            financial={},
            precision=precision_for(site),
            company=COMPANY,
        )
    with pytest.raises(PostingUnverifiable):
        client(site).verify_posted(
            VOUCHER_TYPE,
            draft.document_name,
            financial={"totals": {}},
            precision=precision_for(site),
            company="",
        )


def test_the_client_verifies_the_same_contract_the_activity_does():
    acts, site = build()
    _req, payload, info, draft = submitted(acts, site)

    direct = client(site).verify_posted(
        VOUCHER_TYPE,
        draft.document_name,
        financial=payload.financial_projection(),
        precision=precision_for(site),
        company=COMPANY,
    )
    through_activity = acts.verify_posting(
        request(), payload, draft.document_name, info.approval_id
    )
    assert direct.verified is through_activity.verified is True
    assert direct.gl_entry_count == through_activity.gl_entry_count


# -- precision, recorded as evidence -------------------------------------------------------------
def test_the_precision_used_is_recorded_in_the_evidence():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    record = [r for r in acts._evidence_log(req).records if r.kind.startswith("posting_")][-1]
    precision = record.detail["precision"]
    assert precision["decimals"] == 2
    assert precision["minor_unit"] == "0.01"
    assert precision["currency"] == "USD"
    assert precision["resolution"] == "global.number_format"
    assert precision["number_format"] == "#,###.##"
    assert "GL Entry.debit" in precision["source"]
    assert record.detail["tolerance"] == "0.01"
    assert record.detail["company"] == COMPANY
    assert record.detail["voucher_type"] == VOUCHER_TYPE


def test_the_precision_endpoint_is_asked_for_the_company_and_its_currency():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert site.precision_requests == [
        {"company": COMPANY, "currency": "USD", "field": "debit"},
        {"company": COMPANY, "currency": "USD", "field": "credit"},
    ]


def test_the_adapter_never_reads_system_settings_or_defaultvalue_directly():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    paths = [path for _method, path in site.requests]
    assert not [p for p in paths if "System Settings" in p]
    assert not [p for p in paths if "Currency" in p]
    assert not [p for p in paths if "DefaultValue" in p]


@pytest.mark.parametrize(
    "site_kwargs",
    [
        {"precision_status": 403},
        {"precision_status": 500},
        {"precision_response": {"currency": "USD"}},
        {"precision_response": "not-an-object"},
        {"precision_overrides": {"company": "Acme Foods LLC"}},
        {"precision_overrides": {"currency": "EUR"}},
        {"precision_overrides": {"effective_precision": 3}},
        {"precision_overrides": {"global_number_format": "#,##0.00"}},
        {"precision_overrides": {"use_number_format_from_currency": 1}},
        {"precision_overrides": {"global_currency_precision": {"configured": True, "value": None}}},
        {"precision_overrides": {"field": {"doctype": "Sales Invoice", "fieldname": "debit"}}},
    ],
)
def test_an_unusable_precision_answer_fails_closed(site_kwargs):
    site = FakeErpNextSite(**site_kwargs)
    acts, site = build(site)
    req, payload, info, draft = submitted(acts, site)

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)
    assert verification.verified is False
    assert "precision could not be resolved" in verification.detail


# -- strict list and probe response validation ----------------------------------------------------
def probe_matcher(request_: httpx.Request) -> bool:
    return is_rows(request_) and request_.url.params.get("limit_page_length") == "1"


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"data": []}, None),
        ({"data": [{"name": "GLE-EXTRA-001"}]}, GLResultIncomplete),
        ({"data": None}, GLResponseMalformed),
        ({}, GLResponseMalformed),
        ({"data": {}}, GLResponseMalformed),
        ({"data": "[]"}, GLResponseMalformed),
        ({"data": 0}, GLResponseMalformed),
        ({"data": [None]}, GLResponseMalformed),
        ({"data": [{}]}, GLResponseMalformed),
        ({"data": [{"name": ""}]}, GLResponseMalformed),
        ({"data": [{"name": "GLE-1"}, {"name": "GLE-2"}]}, GLResponseMalformed),
    ],
)
def test_the_additional_row_probe_response_is_validated_strictly(payload, expected):
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    patch(site, probe_matcher, lambda _r: httpx.Response(200, json=payload))

    if expected is None:
        entries = client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )
        assert len(entries) == 3
        return

    with pytest.raises(GLResultIncomplete) as exc:
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )
    # The two refusals are not interchangeable: an unreadable answer is not an incomplete set.
    assert type(exc.value) is expected, str(exc.value)


def test_a_null_page_response_is_malformed_not_an_empty_page():
    acts, site = build()
    _req, _payload, _info, draft = submitted(acts, site)
    patch(site, is_rows, lambda _r: httpx.Response(200, json={"data": None}))

    with pytest.raises(GLResponseMalformed) as exc:
        client(site).gl_entries(
            draft.document_name, company=COMPANY, voucher_type=VOUCHER_TYPE
        )
    assert "list" in str(exc.value)


@pytest.mark.parametrize(
    "payload",
    [{"data": None}, {}, {"data": {}}, {"data": "[]"}, {"data": [None]}, {"data": [3]}],
)
def test_a_malformed_list_response_never_becomes_an_empty_result(payload):
    site = FakeErpNextSite()
    patch(site, is_rows, lambda _r: httpx.Response(200, json=payload))
    with pytest.raises(GLResponseMalformed):
        client(site).find_documents("GL Entry", expected_filters("PI-1"))


def test_an_under_reported_count_with_a_null_probe_never_verifies():
    """A short count plus a probe that cannot be read must never pass as complete."""
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    rows = site.gl_entries[draft.document_name]
    extra = dict(rows[0])
    extra.update({"name": "gle-hidden", "account": "Suspense - ATL", "debit": 1.0, "credit": 0.0})
    rows.append(extra)
    site.gl_count_override = 3
    site.gl_page_cap = 3
    patch(site, probe_matcher, lambda _r: httpx.Response(200, json={"data": None}))

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is False
    assert "malformed" in verification.detail
    assert "GLResultIncomplete" not in verification.detail


def test_an_under_reported_count_with_a_valid_empty_probe_still_verifies():
    acts, site = build()
    req, payload, info, draft = submitted(acts, site)
    site.gl_count_override = 3
    patch(site, probe_matcher, lambda _r: httpx.Response(200, json={"data": []}))

    verification = acts.verify_posting(req, payload, draft.document_name, info.approval_id)

    assert verification.verified is True, verification.detail


# -- the two amount fields are resolved from their own metadata -----------------------------------
def debit_metadata(**overrides) -> dict:
    field = {
        "doctype": "GL Entry",
        "fieldname": "debit",
        "fieldtype": "Currency",
        "options": "Company:company:default_currency",
        "precision": None,
    }
    field.update(overrides)
    return field


def test_a_site_that_answers_the_credit_field_with_debit_metadata_is_refused():
    acts, site = build()
    _req, _payload, _info, _draft = submitted(acts, site)
    site.precision_field_overrides = {"credit": {"field": debit_metadata()}}

    with pytest.raises(PrecisionUnavailable) as exc:
        precision_for(site)
    assert "credit" in str(exc.value)


def test_a_site_whose_two_amount_fields_resolve_to_different_precisions_is_refused():
    acts, site = build()
    _req, _payload, _info, _draft = submitted(acts, site)
    site.precision_field_overrides = {
        "credit": {"field": debit_metadata(fieldname="credit", precision=4), "effective_precision": 4,
                   "effective_number_format": ""}
    }

    with pytest.raises(PrecisionUnavailable) as exc:
        precision_for(site)
    assert "debit" in str(exc.value) and "credit" in str(exc.value)


def test_a_site_whose_amount_field_is_not_a_company_currency_field_is_refused():
    acts, site = build()
    _req, _payload, _info, _draft = submitted(acts, site)
    site.precision_field_overrides = {"debit": {"field": debit_metadata(options="currency")}}

    with pytest.raises(PrecisionUnavailable) as exc:
        precision_for(site)
    assert "Company:company:default_currency" in str(exc.value)


def test_a_site_whose_amount_field_is_not_a_currency_field_is_refused():
    acts, site = build()
    _req, _payload, _info, _draft = submitted(acts, site)
    site.precision_field_overrides = {"debit": {"field": debit_metadata(fieldtype="Float")}}

    with pytest.raises(PrecisionUnavailable) as exc:
        precision_for(site)
    assert "Float" in str(exc.value)
