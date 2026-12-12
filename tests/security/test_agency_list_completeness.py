"""A complete agency list, or a refusal. There is no third answer.

Every case here is a Site that answers a list read in a way that makes the set unprovable. The walk in
`finance_platform.integrations.erpnext.completeness` has to refuse each one rather than return what it
happened to read, because a caller cannot tell a short list from a complete one once it holds it.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

import pytest

from finance_platform.integrations.base import MalformedResponse
from finance_platform.integrations.erpnext.agency import (
    AGENCY_LIST_MAX_ROWS,
    PROJECT,
    AgencyErpNext,
    AgencySiteTransport,
    ResultIncomplete,
)
from finance_platform.integrations.erpnext.completeness import read_complete
from finance_platform.security.authorization import AgencyAuthorizer, AgencyContext
from tests.frappe_fake import FakeFrappeSite
from tests.harness import agency_actor

AGENCY = "Agency Studio LLC"
OTHER_COMPANY = "Other Company LLC"
SITE_A = "https://agency-a.frappe.test"


class StubReader:
    """A Site whose list answers are scripted, including the answers a Site should never give."""

    def __init__(
        self,
        *,
        count: Any = 0,
        counts: Sequence[Any] | None = None,
        pages: Mapping[int, Any] | None = None,
        page_size_cap: int | None = None,
    ) -> None:
        self.count = count
        self.counts = list(counts) if counts is not None else []
        self.pages = dict(pages or {})
        self.page_size_cap = page_size_cap
        self.count_calls: list[list[Any]] = []
        self.page_calls: list[dict[str, Any]] = []

    def count_documents(self, doctype: str, filters: Sequence[Sequence[Any]]) -> Any:
        self.count_calls.append([list(condition) for condition in filters])
        if self.counts:
            return self.counts.pop(0)
        return self.count

    def find_documents(self, doctype: str, filters: Sequence[Sequence[Any]], **kw: Any) -> Any:
        self.page_calls.append(dict(kw))
        start = int(kw.get("limit_start", 0) or 0)
        answer = self.pages.get(start, [])
        if callable(answer):
            answer = answer(kw)
        if self.page_size_cap is not None and isinstance(answer, list):
            answer = answer[: self.page_size_cap]
        return answer


def rows(*names: str, **extra: Any) -> list[dict[str, Any]]:
    return [{"name": name, "company": AGENCY, **extra} for name in names]


def read(reader: StubReader, *, fields: Sequence[str] = ("name", "company"), max_rows: int = 10):
    return read_complete(
        reader,
        doctype=PROJECT,
        filters=[["company", "=", AGENCY]],
        fields=list(fields),
        operation="list Project",
        max_rows=max_rows,
    )


# -- the complete answer ------------------------------------------------
def test_a_complete_multi_page_result_is_returned_in_order():
    reader = StubReader(
        count=3,
        pages={0: rows("PROJ-0001", "PROJ-0002"), 2: rows("PROJ-0003")},
    )
    assert [row["name"] for row in read(reader)] == ["PROJ-0001", "PROJ-0002", "PROJ-0003"]
    assert [call["limit_start"] for call in reader.page_calls] == [0, 2, 3]


def test_an_empty_complete_result_is_an_answer_not_an_error():
    reader = StubReader(count=0)
    assert read(reader) == []
    # No page is walked; the only request is the probe that looks for a row past the reported zero.
    assert reader.page_calls == [
        {"fields": ["name"], "limit": 1, "limit_start": 0, "order_by": "name asc"}
    ]


def test_a_server_that_returns_short_pages_still_completes():
    reader = StubReader(
        count=3,
        pages={0: rows("PROJ-0001"), 1: rows("PROJ-0002"), 2: rows("PROJ-0003")},
        page_size_cap=1,
    )
    assert len(read(reader)) == 3


def test_every_page_and_both_counts_use_the_same_filters():
    reader = StubReader(count=2, pages={0: rows("PROJ-0001", "PROJ-0002")})
    read(reader)
    expected = [["company", "=", AGENCY]]
    assert reader.count_calls == [expected, expected]
    for call in reader.page_calls:
        assert call["limit_start"] >= 0


def test_the_walk_asks_for_a_stable_order():
    reader = StubReader(count=1, pages={0: rows("PROJ-0001")})
    read(reader)
    assert {call["order_by"] for call in reader.page_calls} == {"name asc"}


# -- counts that cannot be trusted --------------------------------------
def test_an_initial_count_that_is_too_high_is_refused():
    reader = StubReader(count=4, pages={0: rows("PROJ-0001", "PROJ-0002"), 2: []})
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_final_count_that_differs_from_the_initial_one_is_refused():
    reader = StubReader(counts=[2, 3], pages={0: rows("PROJ-0001", "PROJ-0002")})
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_row_beyond_the_reported_count_is_refused():
    reader = StubReader(
        count=2,
        pages={0: rows("PROJ-0001", "PROJ-0002"), 2: rows("PROJ-0003")},
    )
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_probe_that_returns_more_than_one_row_is_refused():
    reader = StubReader(
        count=1,
        pages={0: rows("PROJ-0001"), 1: rows("PROJ-0002", "PROJ-0003")},
    )
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_probe_row_without_an_identity_is_refused():
    reader = StubReader(count=1, pages={0: rows("PROJ-0001"), 1: [{"company": AGENCY}]})
    with pytest.raises(ResultIncomplete):
        read(reader)


@pytest.mark.parametrize("count", ["2", None, -1, 2.5, True])
def test_a_malformed_count_is_refused(count: Any):
    with pytest.raises(ResultIncomplete):
        read(StubReader(count=count))


def test_a_malformed_count_response_is_refused():
    class Broken(StubReader):
        def count_documents(self, doctype, filters):  # type: ignore[no-untyped-def]
            raise MalformedResponse("agency_frappe", "count", "the body was not an object")

    with pytest.raises(ResultIncomplete):
        read(Broken())


# -- rows that cannot be attributed -------------------------------------
def test_a_duplicate_row_across_pages_is_refused():
    reader = StubReader(
        count=3,
        pages={0: rows("PROJ-0001", "PROJ-0002"), 2: rows("PROJ-0002")},
    )
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_row_without_its_identity_is_refused():
    reader = StubReader(count=1, pages={0: [{"company": AGENCY}]})
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_row_without_a_requested_field_is_refused():
    reader = StubReader(count=1, pages={0: [{"name": "PROJ-0001"}]})
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_malformed_list_response_is_refused_rather_than_read_as_empty():
    reader = StubReader(count=1, pages={0: None})
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_row_that_is_not_an_object_is_refused():
    reader = StubReader(count=1, pages={0: ["PROJ-0001"]})
    with pytest.raises(ResultIncomplete):
        read(reader)


def test_a_malformed_list_response_from_the_site_is_refused():
    class Broken(StubReader):
        def find_documents(self, doctype, filters, **kw):  # type: ignore[no-untyped-def]
            raise MalformedResponse("agency_frappe", "list", "data was null")

    with pytest.raises(ResultIncomplete):
        read(Broken(count=1))


# -- limits -------------------------------------------------------------
def test_a_result_beyond_the_documented_maximum_is_refused_rather_than_truncated():
    reader = StubReader(count=AGENCY_LIST_MAX_ROWS + 1)
    with pytest.raises(ResultIncomplete):
        read(StubReader(count=AGENCY_LIST_MAX_ROWS + 1), max_rows=AGENCY_LIST_MAX_ROWS)


def test_the_identity_field_must_be_requested():
    with pytest.raises(ResultIncomplete):
        read(StubReader(count=0), fields=("company",))


def test_a_page_size_of_zero_is_refused_before_anything_is_sent():
    reader = StubReader(count=1)
    with pytest.raises(ResultIncomplete):
        read_complete(
            reader,
            doctype=PROJECT,
            filters=[],
            fields=["name"],
            operation="list Project",
            page_size=0,
        )
    assert reader.count_calls == []


# -- through the transport: the Company filter is the transport's --------
def _transport(fake: FakeFrappeSite) -> AgencySiteTransport:
    return AgencySiteTransport(
        SITE_A,
        api_key="integration-key",
        api_secret="integration-secret",
        client=fake.client(),
        sleep=lambda _s: None,
        authorizer=AgencyAuthorizer(
            AgencyContext(actor=agency_actor(), site=SITE_A, company=AGENCY)
        ),
    )


def _client(fake: FakeFrappeSite) -> AgencyErpNext:
    transport = _transport(fake)
    return AgencyErpNext(
        transport,
        company=AGENCY,
        site=SITE_A,
        actor=agency_actor(),
        authorizer=transport.authorizer,
    )


def test_a_complete_read_is_scoped_to_the_agency_company_on_every_request():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = [
        {"name": "PROJ-0001", "company": AGENCY},
        {"name": "PROJ-0002", "company": OTHER_COMPANY},
    ]
    listed = _client(fake).list_complete(PROJECT, [])
    assert [row["name"] for row in listed] == ["PROJ-0001"]
    scoped = [["company", "=", AGENCY]]
    for _method, path, params, _payload in fake.requests:
        assert json.loads(params["filters"]) == scoped, path


def test_a_complete_read_refuses_a_duplicated_document_on_the_site():
    """Two documents with one identity is impossible; two matches for one pre-read is not."""
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = [
        {"name": "PROJ-0001", "company": AGENCY, "project_name": "Acme"},
        {"name": "PROJ-0002", "company": AGENCY, "project_name": "Acme"},
    ]
    client = _client(fake)
    with pytest.raises(Exception) as raised:
        client._first_name(PROJECT, [["project_name", "=", "Acme"]], company=AGENCY)
    assert "cannot tell which one" in str(raised.value)


def test_an_ordinary_page_makes_no_claim_about_the_rest_of_the_set():
    fake = FakeFrappeSite()
    fake.rows[PROJECT] = [{"name": f"PROJ-{index:04d}", "company": AGENCY} for index in range(5)]
    page = _client(fake).list_page(PROJECT, [], fields=["name"], limit=2)
    assert [row["name"] for row in page] == ["PROJ-0000", "PROJ-0001"]
    assert [method for method, _path, _params, _payload in fake.requests] == ["GET"]
