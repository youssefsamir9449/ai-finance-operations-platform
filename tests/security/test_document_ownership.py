"""Document ownership: the receipt must match the request, and the object must belong to the customer.

Two identities in one payload (request and receipt) are checked at construction, and the object key is
attributed to a customer at read time. A key prefix is a convention; this is the check that turns it
into an authorization decision.
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError
from temporalio.exceptions import ApplicationError

from finance_platform.domain.finance_processes.ap_invoice import (
    APInvoiceRequest,
    DocumentReceipt,
    InvoiceLine,
)
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.erpnext.client import ErpNextClient
from finance_platform.storage import (
    DocumentOwnershipError,
    InMemoryObjectStore,
    document_key_owner,
    read_document,
)
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from tests.fakes import FakeErpNextSite, FakeExtractor
from tests.harness import posting_gateway, service
from tests.slice_fixtures import DOCUMENT, registry

KEY_A = "customers/cust-a/documents/" + hashlib.sha256(DOCUMENT).hexdigest() + "/inv.pdf"
KEY_B = "customers/cust-b/documents/" + hashlib.sha256(DOCUMENT).hexdigest() + "/inv.pdf"
DIGEST = hashlib.sha256(DOCUMENT).hexdigest()


class SpyStore(InMemoryObjectStore):
    """Records every read, so a refused call can be shown never to have touched the object."""

    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []

    def get(self, key: str) -> bytes:
        self.reads.append(key)
        return super().get(key)


def line() -> InvoiceLine:
    return InvoiceLine(
        description="Consulting hours",
        quantity=Decimal("10"),
        unit_price=Decimal("10.00"),
        net_amount=Decimal("100.00"),
        tax_rate=Decimal("14"),
        tax_amount=Decimal("14.00"),
        expense_account="Expenses - ATL",
        cost_center="Main - ATL",
    )


def receipt(**overrides) -> DocumentReceipt:  # type: ignore[no-untyped-def]
    values = dict(
        customer_id="cust-a",
        process_id="proc-1",
        object_key=KEY_A,
        sha256=DIGEST,
        filename="inv.pdf",
        mime_type="application/pdf",
        received_at="2026-12-11T09:00:00+00:00",
    )
    values.update(overrides)
    return DocumentReceipt(**values)


def request(**overrides) -> APInvoiceRequest:  # type: ignore[no-untyped-def]
    values = dict(
        process_id="proc-1",
        correlation_id="fin-own-1",
        customer_id="cust-a",
        legal_entity="ATL",
        document=receipt(),
        supplier_ref="SUP-1",
        supplier_invoice_number="INV-1",
        invoice_date=date(2026, 12, 1),
        currency="USD",
        lines=(line(),),
        net_total=Decimal("100.00"),
        tax_total=Decimal("14.00"),
        grand_total=Decimal("114.00"),
        prepared_by="client-finance-agent",
        prepared_by_assertion="test-assertion:client-finance-agent",
        reviewed_by_assertion="test-assertion:risk-quality-agent",
    )
    values.update(overrides)
    return APInvoiceRequest(**values)


def activities() -> tuple[APInvoiceActivities, SpyStore, FakeExtractor]:
    store = SpyStore()
    store.put(KEY_A, DOCUMENT, content_type="application/pdf")
    store.put(KEY_B, DOCUMENT, content_type="application/pdf")
    reg = registry()
    gateway, actor = posting_gateway(reg)
    extractor = FakeExtractor()
    acts = APInvoiceActivities(
        registry=reg,
        extractor=extractor,
        euron_factory=lambda customer_id: (_ for _ in ()).throw(AssertionError("not used")),
        erpnext_factory=lambda binding: ErpNextClient(
            "https://erp.example.test",
            api_key="key",
            api_secret="secret",
            client=FakeErpNextSite().client(),
            sleep=lambda _s: None,
            idempotency=InMemoryIdempotencyStore(),
        ),
        approvals=service(),
        store=store,
        gateway=gateway,
        service_account=actor,
    )
    return acts, store, extractor


# -- the request boundary ------------------------------------------------
def test_a_receipt_for_another_customer_is_refused_when_the_request_is_built():
    with pytest.raises(ValidationError) as exc:
        request(document=receipt(customer_id="cust-b"))
    assert "different customer" in str(exc.value)


def test_a_receipt_for_another_process_is_refused_when_the_request_is_built():
    with pytest.raises(ValidationError) as exc:
        request(document=receipt(process_id="proc-2"))
    assert "different process" in str(exc.value)


def test_a_receipt_without_its_identity_is_refused():
    for field in ("customer_id", "process_id", "object_key", "sha256", "filename"):
        with pytest.raises(ValidationError):
            receipt(**{field: "  "})


# -- the storage boundary ------------------------------------------------
@pytest.mark.parametrize(
    "key",
    [
        "customers/cust-a/../cust-b/documents/" + DIGEST + "/inv.pdf",
        "customers/cust-a/documents/" + DIGEST + "/../../../cust-b/inv.pdf",
        "/customers/cust-a/documents/" + DIGEST + "/inv.pdf",
        "customers//documents/" + DIGEST + "/inv.pdf",
        "customers/cust-a/documents/" + DIGEST + "/inv.pdf/extra",
        "customers\\cust-a\\documents\\" + DIGEST + "\\inv.pdf",
        "customers/cust-a/documents/./inv.pdf",
        "",
    ],
)
def test_a_malformed_or_deceptive_key_is_refused(key):
    with pytest.raises(DocumentOwnershipError):
        document_key_owner(key)


def test_a_key_for_another_customer_is_refused():
    store = SpyStore()
    store.put(KEY_B, DOCUMENT, content_type="application/pdf")
    with pytest.raises(DocumentOwnershipError):
        read_document(store, customer_id="cust-a", object_key=KEY_B)
    assert store.reads == []


def test_a_valid_key_is_attributed_and_read():
    store = SpyStore()
    store.put(KEY_A, DOCUMENT, content_type="application/pdf")
    assert document_key_owner(KEY_A) == "cust-a"
    assert read_document(store, customer_id="cust-a", object_key=KEY_A) == DOCUMENT


def test_content_that_does_not_match_the_receipt_is_refused():
    store = SpyStore()
    store.put(KEY_A, b"not the invoice", content_type="application/pdf")
    with pytest.raises(DocumentOwnershipError):
        read_document(store, customer_id="cust-a", object_key=KEY_A, expected_sha256=DIGEST)


# -- through the activity ------------------------------------------------
def test_another_customers_object_is_never_read_by_the_activity():
    acts, store, extractor = activities()
    # The receipt is valid for cust-a, but it points at cust-b's object.
    crossed = request(document=receipt(object_key=KEY_B))
    with pytest.raises(ApplicationError) as exc:
        acts.extract_document(crossed)
    assert exc.value.type == "DocumentOwnershipRefused"
    assert KEY_B not in store.reads
    assert extractor.calls == []


def test_a_document_whose_bytes_do_not_match_the_receipt_is_not_extracted():
    acts, _store, extractor = activities()
    tampered = request(document=receipt(sha256="0" * 64))
    with pytest.raises(ApplicationError) as exc:
        acts.extract_document(tampered)
    assert exc.value.type == "DocumentOwnershipRefused"
    assert extractor.calls == []


def test_the_ownership_refusal_does_not_echo_the_other_customers_key():
    acts, _store, _extractor = activities()
    crossed = request(document=receipt(object_key=KEY_B))
    with pytest.raises(ApplicationError) as exc:
        acts.extract_document(crossed)
    assert "cust-b" not in str(exc.value)


def test_a_valid_document_is_extracted():
    acts, store, extractor = activities()
    extraction = acts.extract_document(request())
    assert extraction.source_sha256 == DIGEST
    assert store.reads == [KEY_A]
    assert extractor.calls == ["inv.pdf"]


def test_evidence_chains_are_keyed_by_customer_and_process():
    """Two customers' process 1 must not share one evidence chain."""
    acts, _store, _extractor = activities()
    acts.record_evidence(request(customer_id="cust-a", process_id="proc-1"), "step", "a")
    acts.record_evidence(
        request(
            customer_id="cust-b",
            process_id="proc-1",
            document=receipt(customer_id="cust-b", object_key=KEY_B),
        ),
        "step",
        "b",
    )
    assert set(acts._evidence) == {("cust-a", "proc-1"), ("cust-b", "proc-1")}
