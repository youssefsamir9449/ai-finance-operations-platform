"""The property this whole follow-up exists for: one identity, one committed invoice.

These tests need a real Frappe bench with ERPNext installed and its database reachable. They are the
only evidence that closes the race - a fake Site, a sequential request or a Python lock proves
nothing about two database transactions - so they skip, loudly, when no bench is configured, and a
skip is never a pass.

Run them on the staging host:

    export FINPLAT_FRAPPE_SITES_PATH=/home/frappe/frappe-bench/sites
    export FINPLAT_FRAPPE_SITE=staging.example.test
    export FINPLAT_FRAPPE_COMPANY="Example Company"
    export FINPLAT_FRAPPE_SUPPLIER="Example Supplier"
    export FINPLAT_FRAPPE_INTEGRATION_USER=finplat-integration@example.test
    pytest tests/integration/test_purchase_invoice_identity_concurrency.py -m live -q

Every test uses a fresh supplier invoice number, so a run does not collide with earlier runs, and
removes the invoices and reservations it created. A reservation is permanent in production; deleting
one here is the test cleaning up after itself, and it is the only place that is allowed.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any

import pytest

pytestmark = pytest.mark.live

SITES_PATH = os.environ.get("FINPLAT_FRAPPE_SITES_PATH", "")
SITE = os.environ.get("FINPLAT_FRAPPE_SITE", "")
COMPANY = os.environ.get("FINPLAT_FRAPPE_COMPANY", "")
SUPPLIER = os.environ.get("FINPLAT_FRAPPE_SUPPLIER", "")
INTEGRATION_USER = os.environ.get("FINPLAT_FRAPPE_INTEGRATION_USER", "")

needs_bench = pytest.mark.skipif(
    not (SITES_PATH and SITE and COMPANY and SUPPLIER and INTEGRATION_USER),
    reason=(
        "no Frappe bench is configured (FINPLAT_FRAPPE_SITES_PATH, FINPLAT_FRAPPE_SITE, "
        "FINPLAT_FRAPPE_COMPANY, FINPLAT_FRAPPE_SUPPLIER, FINPLAT_FRAPPE_INTEGRATION_USER)"
    ),
)

IDENTITY_DOCTYPE = "Finance Platform Purchase Invoice Identity"


# -- the bench ---------------------------------------------------------
def _init(site: str | None = None) -> None:
    import frappe

    frappe.init(site=site or SITE, sites_path=SITES_PATH)
    frappe.connect()


def _destroy() -> None:
    import frappe

    frappe.destroy()


@pytest.fixture()
def bench():
    """A connected Site, with the app installed and the integration principal configured."""
    pytest.importorskip("frappe")
    _init()
    import frappe

    if not frappe.db.exists("DocType", IDENTITY_DOCTYPE):
        _destroy()
        pytest.skip("the finance_platform_erpnext app is not installed on this Site")
    config = frappe.conf.get("finance_platform_purchase_invoice") or {}
    if config.get("integration_user") != INTEGRATION_USER:
        _destroy()
        pytest.skip("the Site's finance_platform_purchase_invoice block does not name this principal")
    created: list[str] = []
    yield created
    _destroy()


def _cleanup(bill_no: str) -> None:
    """Remove what these tests created. A reservation is permanent everywhere else."""
    _init()
    import frappe

    for name in frappe.get_all(
        "Purchase Invoice", filters={"bill_no": bill_no}, pluck="name"
    ):
        frappe.db.delete(IDENTITY_DOCTYPE, {"purchase_invoice": name})
        frappe.delete_doc("Purchase Invoice", name, force=True, ignore_permissions=True)
    frappe.db.delete(IDENTITY_DOCTYPE, {"bill_no": bill_no})
    frappe.db.commit()
    _destroy()


def _fresh_bill_no() -> str:
    return f"FP-RACE-{uuid.uuid4().hex[:12]}"


def _document(bill_no: str, **overrides: Any) -> dict[str, Any]:
    document = {
        "doctype": "Purchase Invoice",
        "company": COMPANY,
        "supplier": SUPPLIER,
        "bill_no": bill_no,
        "posting_date": "2026-01-01",
        "items": [{"item_code": "_Test Item", "qty": 1, "rate": 100}],
    }
    document.update(overrides)
    return document


def _ensure_in_thread(bill_no: str, results: list, index: int, *, delay: float = 0.0) -> None:
    """One independent transaction: its own connection, its own request."""
    try:
        _init()
        import frappe

        from finance_platform_erpnext import api

        frappe.set_user(INTEGRATION_USER)
        if delay:
            time.sleep(delay)
        results[index] = api.ensure_purchase_invoice_draft(
            company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
        )
    except Exception as exc:  # noqa: BLE001 - the outcome of a loser is part of what is asserted
        results[index] = exc
    finally:
        _destroy()


def _run_together(bill_no: str, *, native: bool = False, delay: float = 0.05) -> list:
    results: list = [None, None]
    threads = [
        threading.Thread(target=_ensure_in_thread, args=(bill_no, results, 0)),
        threading.Thread(
            target=_native_create_in_thread if native else _ensure_in_thread,
            args=(bill_no, results, 1),
        ),
    ]
    for thread in threads:
        thread.start()
        time.sleep(delay)
    for thread in threads:
        thread.join(timeout=60)
    return results


def _native_create_in_thread(bill_no: str, results: list, index: int) -> None:
    """A normal Desk/REST creation: the framework's own document lifecycle, no platform call."""
    try:
        _init()
        import frappe

        frappe.set_user(INTEGRATION_USER)
        document = frappe.get_doc(_document(bill_no))
        document.insert()
        results[index] = document.name
    except Exception as exc:  # noqa: BLE001 - losing the race is an expected outcome here
        results[index] = exc
    finally:
        _destroy()


def _committed(bill_no: str) -> tuple[list[str], list[str]]:
    _init()
    import frappe

    invoices = frappe.get_all("Purchase Invoice", filters={"bill_no": bill_no}, pluck="name")
    reservations = frappe.get_all(IDENTITY_DOCTYPE, filters={"bill_no": bill_no}, pluck="name")
    _destroy()
    return invoices, reservations


# -- A. two platform requests race -------------------------------------
@needs_bench
def test_two_independent_ensure_requests_commit_one_invoice(bench):
    bill_no = _fresh_bill_no()
    try:
        results = _run_together(bill_no)
        invoices, reservations = _committed(bill_no)

        assert len(invoices) == 1, invoices
        assert len(reservations) == 1, reservations
        outcomes = sorted(
            result["outcome"] for result in results if isinstance(result, dict)
        )
        assert outcomes == ["created", "existing"], results
        names = {result["name"] for result in results if isinstance(result, dict)}
        assert names == set(invoices)
    finally:
        _cleanup(bill_no)


# -- B. a native Frappe create races the endpoint ----------------------
@needs_bench
def test_a_native_create_racing_the_endpoint_still_commits_one_invoice(bench):
    bill_no = _fresh_bill_no()
    try:
        results = _run_together(bill_no, native=True)
        invoices, reservations = _committed(bill_no)

        assert len(invoices) == 1, invoices
        assert len(reservations) == 1, reservations
        loser = next(result for result in results if isinstance(result, Exception))
        # The loser is refused by the Site's own validation, whichever path it took.
        assert "reserved" in str(loser) or "identity" in str(loser).lower(), loser
    finally:
        _cleanup(bill_no)


# -- C. different identities stay independent --------------------------
@needs_bench
def test_a_different_supplier_or_company_is_a_different_identity(bench):
    bill_no = _fresh_bill_no()
    try:
        _init()
        import frappe

        from finance_platform_erpnext import api

        frappe.set_user(INTEGRATION_USER)
        first = api.ensure_purchase_invoice_draft(
            company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
        )
        # Same number, another supplier: allowed.
        other_supplier = frappe.get_all("Supplier", pluck="name", limit=1)
        if other_supplier and other_supplier[0] != SUPPLIER:
            second = api.ensure_purchase_invoice_draft(
                company=COMPANY,
                bill_no=bill_no,
                supplier=other_supplier[0],
                document=_document(bill_no, supplier=other_supplier[0]),
            )
            assert second["outcome"] == "created"
            assert second["name"] != first["name"]
        frappe.db.commit()
        _destroy()
    finally:
        _cleanup(bill_no)


# -- D. a rolled-back transaction leaves nothing -----------------------
@needs_bench
def test_a_reservation_does_not_survive_a_rolled_back_transaction(bench):
    bill_no = _fresh_bill_no()
    try:
        _init()
        import frappe

        from finance_platform_erpnext import api, identity

        frappe.set_user(INTEGRATION_USER)
        # Reserve, then roll the whole transaction back before the invoice is written.
        identity.claim(company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, purchase_invoice="PI-NEVER")
        frappe.db.rollback()
        _destroy()

        invoices, reservations = _committed(bill_no)
        assert invoices == []
        assert reservations == []

        # A later, complete request creates exactly one invoice.
        results = _run_together(bill_no)
        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 1
        assert len(reservations) == 1
        assert [r for r in results if isinstance(r, dict)][0]["outcome"] in {"created", "existing"}
    finally:
        _cleanup(bill_no)


# -- E. existing and invalid reservations ------------------------------
@needs_bench
def test_a_submitted_owner_refuses_without_creating_another_invoice(bench):
    bill_no = _fresh_bill_no()
    try:
        _init()
        import frappe

        from finance_platform_erpnext import api

        frappe.set_user(INTEGRATION_USER)
        created = api.ensure_purchase_invoice_draft(
            company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
        )
        frappe.get_doc("Purchase Invoice", created["name"]).submit()
        frappe.db.commit()
        with pytest.raises(frappe.ValidationError):
            api.ensure_purchase_invoice_draft(
                company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
            )
        frappe.db.rollback()
        _destroy()
        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 1
        assert len(reservations) == 1
    finally:
        _cleanup(bill_no)


@needs_bench
def test_a_reservation_naming_a_missing_invoice_fails_closed(bench):
    bill_no = _fresh_bill_no()
    try:
        _init()
        import frappe

        from finance_platform_erpnext import api, identity

        frappe.set_user(INTEGRATION_USER)
        identity.claim(company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, purchase_invoice="PI-MISSING")
        frappe.db.commit()
        with pytest.raises(frappe.ValidationError):
            api.ensure_purchase_invoice_draft(
                company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
            )
        _destroy()
        invoices, _reservations = _committed(bill_no)
        assert invoices == []
    finally:
        _cleanup(bill_no)


# -- F. the backfill ---------------------------------------------------
@needs_bench
def test_the_backfill_reserves_existing_invoices_and_reruns_safely(bench):
    bill_no = _fresh_bill_no()
    try:
        _init()
        import frappe

        from finance_platform_erpnext.patches.v1_0 import backfill_purchase_invoice_identities as patch

        frappe.set_user(INTEGRATION_USER)
        frappe.get_doc(_document(bill_no)).insert()
        frappe.db.commit()
        _destroy()

        _init()
        patch.execute()
        patch.execute()
        _destroy()

        _invoices, reservations = _committed(bill_no)
        assert len(reservations) == 1
    finally:
        _cleanup(bill_no)


@needs_bench
def test_the_backfill_refuses_a_site_that_already_holds_duplicates(bench):
    bill_no = _fresh_bill_no()
    try:
        # Two invoices with one identity can only be created before the app reserves identities, so
        # this test writes them the way such a Site already holds them: through the document lifecycle
        # with the reservation removed afterwards.
        _init()
        import frappe

        from finance_platform_erpnext.patches.v1_0 import backfill_purchase_invoice_identities as patch

        frappe.set_user("Administrator")
        names = []
        for _ in range(2):
            document = frappe.get_doc(_document(bill_no))
            document.insert()
            names.append(document.name)
        frappe.db.delete(IDENTITY_DOCTYPE, {"bill_no": bill_no})
        frappe.db.commit()
        _destroy()

        _init()
        conflicts = patch._conflicts()
        mine = [item for item in conflicts if item["bill_no"] == bill_no]
        assert mine and sorted(mine[0]["documents"]) == sorted(names)
        with pytest.raises(frappe.ValidationError):
            patch.execute()
        _destroy()

        _invoices, reservations = _committed(bill_no)
        assert reservations == [], "the patch must write nothing when the Site holds duplicates"
    finally:
        _cleanup(bill_no)


# -- G. authorization --------------------------------------------------
@needs_bench
@pytest.mark.parametrize(
    "call",
    [
        {"company": "A Company That Is Not Allowlisted", "bill_no": "X", "supplier": SUPPLIER},
        {"company": COMPANY, "bill_no": "", "supplier": SUPPLIER},
        {"company": COMPANY, "bill_no": "X", "supplier": ""},
    ],
)
def test_the_endpoint_refuses_an_identity_it_may_not_reserve(bench, call):
    _init()
    import frappe

    from finance_platform_erpnext import api

    try:
        frappe.set_user(INTEGRATION_USER)
        with pytest.raises(frappe.ValidationError):
            api.ensure_purchase_invoice_draft(
                document=_document(call.get("bill_no") or "X"), **call
            )
        frappe.db.rollback()
    finally:
        _destroy()


@needs_bench
def test_another_user_cannot_call_the_endpoint(bench):
    _init()
    import frappe

    from finance_platform_erpnext import api

    try:
        other = frappe.get_all("User", filters={"name": ("!=", INTEGRATION_USER)}, pluck="name", limit=1)
        if not other:
            pytest.skip("the Site has no second user to try")
        frappe.set_user(other[0])
        with pytest.raises(frappe.PermissionError):
            api.ensure_purchase_invoice_draft(
                company=COMPANY,
                bill_no=_fresh_bill_no(),
                supplier=SUPPLIER,
                document=_document("X"),
            )
        frappe.db.rollback()
    finally:
        _destroy()


@needs_bench
def test_the_capability_answer_matches_the_installed_app(bench):
    _init()
    import frappe

    from finance_platform_erpnext import api

    try:
        frappe.set_user(INTEGRATION_USER)
        answer = api.purchase_invoice_identity_capability()
        assert answer["ensure_contract"] == "finance-platform.purchase-invoice-ensure.v1"
        assert answer["uniqueness"] == "database primary key of the identity DocType"
        assert answer["database"] in {"mariadb", "postgres"}
    finally:
        _destroy()
