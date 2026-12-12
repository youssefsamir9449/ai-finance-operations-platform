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

import json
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

    try:
        frappe.init(site=site or SITE, sites_path=SITES_PATH)
        frappe.connect()
    except Exception:
        try:
            frappe.destroy()
        except Exception:
            pass
        raise


def _destroy() -> None:
    import frappe

    frappe.destroy()


def _database_evidence(frappe) -> dict[str, Any]:
    """Use the same version-aware MariaDB inspection as the Site Capability contract."""
    from finance_platform_erpnext import api

    frappe_version = str(getattr(frappe, "__version__", "") or "")
    major = api._version_components(frappe_version, label="Frappe")[0]
    engine, database_version, isolation, snapshot_isolation = api._database_facts(major)
    connection_rows = frappe.db.sql("SELECT CONNECTION_ID() AS connection_id", as_dict=True)
    if len(connection_rows) != 1:
        raise AssertionError("MariaDB did not report exactly one worker connection ID")
    connection_id = connection_rows[0].get("connection_id")
    if connection_id is None or str(connection_id).strip() == "":
        raise AssertionError("MariaDB returned an empty worker connection ID")
    hook_registered, hook_handlers = api._runtime_validate_hook()
    if not hook_registered:
        raise AssertionError("the worker's runtime Purchase Invoice validate hook is not registered")
    return {
        "frappe_version": frappe_version,
        "database_engine": engine,
        "database_version": database_version,
        "transaction_isolation": isolation,
        "innodb_snapshot_isolation": snapshot_isolation,
        "runtime_hook_registered": hook_registered,
        "runtime_hook_handlers": hook_handlers,
        "connection_id": str(connection_id),
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "commit_sha": os.environ.get("GITHUB_SHA", "local"),
    }


def _synchronize_at_reservation_insert(frappe, barrier: threading.Barrier, evidence: dict[str, Any]):
    """Wait after identity.claim's negative lookup and immediately before its INSERT savepoint."""
    database = frappe.db
    original = database.savepoint
    reached = False

    def synchronized_savepoint(name: str) -> None:
        nonlocal reached
        if isinstance(name, str) and name.startswith("fp_identity_") and not reached:
            reached = True
            evidence["reservation_boundary_reached"] = True
            barrier.wait(timeout=30)
        original(name)

    database.savepoint = synchronized_savepoint

    def restore() -> None:
        database.savepoint = original

    return restore


@pytest.fixture(scope="module", autouse=True)
def _reset_concurrency_evidence():
    """Do not let a prior local or self-hosted run contaminate this run's evidence."""
    report = os.environ.get("FINPLAT_CONCURRENCY_EVIDENCE", "concurrency-evidence.json")
    try:
        if os.path.exists(report):
            os.remove(report)
    except OSError as exc:
        pytest.fail(f"could not reset concurrency evidence file {report}: {exc}")
    yield


@pytest.fixture()
def bench():
    """A connected Site, with the app installed and the integration principal configured."""
    pytest.importorskip("frappe")
    _init()
    import frappe

    try:
        if not frappe.db.exists("DocType", IDENTITY_DOCTYPE):
            pytest.skip("the finance_platform_erpnext app is not installed on this Site")
        config = frappe.conf.get("finance_platform_purchase_invoice") or {}
        if config.get("integration_user") != INTEGRATION_USER:
            pytest.skip("the Site's finance_platform_purchase_invoice block does not name this principal")
        frappe.set_user(INTEGRATION_USER)
        from finance_platform_erpnext import api

        capability = api.purchase_invoice_identity_capability()
        if capability.get("ready") is not True:
            pytest.fail("the configured Customer Site does not satisfy the full identity readiness contract")
        evidence = _database_evidence(frappe)
        expected = os.environ.get("FINPLAT_EXPECTED_DB", "").strip().lower()
        if expected and evidence["database_engine"] != expected:
            pytest.fail(
                f"manual run expected database {expected!r}, but the configured Site uses "
                f"{evidence['database_engine']!r}"
            )
        print(f"Frappe Bench evidence: {evidence}")
        yield []
    finally:
        try:
            frappe.db.rollback()
        finally:
            _destroy()


def _cleanup(bill_no: str) -> None:
    """Remove what these tests created. A reservation is permanent everywhere else."""
    _init()
    import frappe

    try:
        for name in frappe.get_all(
            "Purchase Invoice", filters={"bill_no": bill_no}, pluck="name"
        ):
            frappe.db.delete(IDENTITY_DOCTYPE, {"purchase_invoice": name})
            frappe.delete_doc("Purchase Invoice", name, force=True, ignore_permissions=True)
        frappe.db.delete(IDENTITY_DOCTYPE, {"bill_no": bill_no})
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        raise
    finally:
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


def _run_worker(
    bill_no: str,
    results: list,
    evidence: list[dict[str, Any]],
    index: int,
    barrier: threading.Barrier,
    operation,
) -> None:
    """Run one document operation in a genuinely independent Frappe transaction."""
    frappe = None
    restore_savepoint = None
    connected = False
    state = evidence[index]
    try:
        _init()
        import frappe as frappe_module

        frappe = frappe_module
        connected = True
        frappe.set_user(INTEGRATION_USER)
        state.update(_database_evidence(frappe))
        # Bound lock waits so a failed contention test cannot strand a non-daemon worker forever.
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 35")
        expected = os.environ.get("FINPLAT_EXPECTED_DB", "").strip().lower()
        if expected and state["database_engine"] != expected:
            raise AssertionError(
                f"manual run expected database {expected!r}, got {state['database_engine']!r}"
            )
        restore_savepoint = _synchronize_at_reservation_insert(frappe, barrier, state)
        value = operation(frappe)
        # Direct Python invocation is not an HTTP request. Commit only after the whole operation succeeds.
        frappe.db.commit()
        state["committed"] = True
        results[index] = value
    except Exception as exc:  # noqa: BLE001 - expected loser outcomes are asserted by the controller
        results[index] = exc
        state["error"] = f"{type(exc).__name__}: {exc}"
        if connected and frappe is not None:
            try:
                frappe.db.rollback()
                state["rolled_back"] = True
            except Exception as rollback_error:  # noqa: BLE001
                state["rollback_error"] = f"{type(rollback_error).__name__}: {rollback_error}"
    finally:
        if connected and frappe is not None:
            try:
                if restore_savepoint is not None:
                    restore_savepoint()
            except Exception as restore_error:  # noqa: BLE001
                state["restore_error"] = f"{type(restore_error).__name__}: {restore_error}"
            try:
                # Also close a post-commit read transaction before destroying this worker's connection.
                frappe.db.rollback()
                state["connection_rolled_back_before_destroy"] = True
            except Exception as rollback_error:  # noqa: BLE001
                state["final_rollback_error"] = f"{type(rollback_error).__name__}: {rollback_error}"
            try:
                _destroy()
                state["destroyed"] = True
            except Exception as destroy_error:  # noqa: BLE001
                state["destroy_error"] = f"{type(destroy_error).__name__}: {destroy_error}"


def _ensure_in_thread(
    bill_no: str, results: list, index: int, barrier: threading.Barrier, evidence: list[dict[str, Any]]
) -> None:
    """One independent Atomic Ensure transaction."""
    def ensure(frappe):
        from finance_platform_erpnext import api

        return api.ensure_purchase_invoice_draft(
            company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
        )

    _run_worker(bill_no, results, evidence, index, barrier, ensure)


def _native_create_in_thread(
    bill_no: str, results: list, index: int, barrier: threading.Barrier, evidence: list[dict[str, Any]]
) -> None:
    """A native Frappe document lifecycle, independent from the Atomic Ensure request."""
    def create(frappe):
        document = frappe.get_doc(_document(bill_no))
        document.insert()
        return document.name

    _run_worker(bill_no, results, evidence, index, barrier, create)


def _run_together(bill_no: str, *, native: bool = False) -> tuple[list, list[dict[str, Any]]]:
    results: list = [None, None]
    evidence: list[dict[str, Any]] = [{}, {}]
    barrier = threading.Barrier(2, timeout=30)
    worker = _native_create_in_thread if native else _ensure_in_thread
    threads = [
        threading.Thread(
            target=_ensure_in_thread, args=(bill_no, results, 0, barrier, evidence), name="atomic-ensure-0"
        ),
        threading.Thread(
            target=worker, args=(bill_no, results, 1, barrier, evidence), name="identity-racer-1"
        ),
    ]
    try:
        deadline = time.monotonic() + 65
        started = []
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
        except Exception:
            barrier.abort()
            for thread in started:
                thread.join()
            raise

        for thread in started:
            thread.join(timeout=max(0, deadline - time.monotonic()))
            if thread.is_alive():
                barrier.abort()
        alive = [thread.name for thread in started if thread.is_alive()]
        if alive:
            # Workers have bounded database lock waits. Drain them before failing so the test never
            # leaves a live non-daemon thread or an open worker connection behind.
            for thread in started:
                if thread.is_alive():
                    thread.join()
            still_alive = [thread.name for thread in started if thread.is_alive()]
            raise AssertionError(
                f"concurrency workers exceeded the 65-second deadline: {alive}; "
                f"still alive after cleanup: {still_alive}"
            )
    finally:
        if barrier.n_waiting:
            barrier.abort()

    assert not barrier.broken, "reservation-boundary barrier broke or timed out"
    assert all(item.get("reservation_boundary_reached") for item in evidence), evidence
    assert all(item.get("destroyed") for item in evidence), evidence
    assert all(item.get("connection_rolled_back_before_destroy") is True for item in evidence), evidence
    assert all("rollback_error" not in item and "final_rollback_error" not in item for item in evidence), evidence
    assert all("destroy_error" not in item and "restore_error" not in item for item in evidence), evidence
    assert len({item.get("connection_id") for item in evidence}) == 2, evidence
    assert all(item.get("connection_id") for item in evidence), evidence
    assert all(item.get("database_engine") for item in evidence), evidence
    assert all(item.get("database_version") for item in evidence), evidence
    assert all(item.get("frappe_version") for item in evidence), evidence
    for item in evidence:
        isolation = item["transaction_isolation"].replace("-", " ").strip().upper()
        assert item["innodb_snapshot_isolation"] in {"OFF", "not_available"}, item
        assert item["runtime_hook_registered"] is True, item
        assert item["database_engine"] == "mariadb", (
            "ERPNext v15/v16 PostgreSQL Sites are unsupported and must fail capability readiness",
            item,
        )
        assert isolation == "REPEATABLE READ", item
    print(f"Concurrent transaction evidence: {evidence}")
    return results, evidence


def _record_concurrency_evidence(
    scenario: str,
    bill_no: str,
    results: list[Any],
    workers: list[dict[str, Any]],
    invoices: list[str],
    reservations: list[str],
    *,
    note: str | None = None,
) -> None:
    """Persist auditable outcomes for each real database concurrency scenario."""
    def describe(result: Any) -> dict[str, Any]:
        if isinstance(result, dict):
            return {
                "kind": "ensure_response",
                "outcome": result.get("outcome"),
                "purchase_invoice": result.get("name"),
            }
        if isinstance(result, BaseException):
            return {
                "kind": "exception",
                "exception_type": type(result).__name__,
                "message": str(result),
            }
        if isinstance(result, str):
            return {"kind": "string_result", "value": result}
        return {"kind": "unknown", "value": str(result)}

    primary = workers[0] if workers else {}
    record = {
        "scenario": scenario,
        "bill_no": bill_no,
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "commit_sha": os.environ.get("GITHUB_SHA", "local"),
        "frappe_version": primary.get("frappe_version"),
        "database_engine": primary.get("database_engine"),
        "database_version": primary.get("database_version"),
        "transaction_isolation": sorted(
            {str(worker.get("transaction_isolation") or "") for worker in workers}
        ),
        "innodb_snapshot_isolation": sorted(
            {str(worker.get("innodb_snapshot_isolation") or "") for worker in workers}
        ),
        "runtime_hook_registered": all(worker.get("runtime_hook_registered") is True for worker in workers),
        "runtime_hook_handlers": sorted({handler for worker in workers for handler in worker.get("runtime_hook_handlers", [])}),
        "workers": workers,
        "operations": [describe(result) for result in results],
        "persisted": {
            "purchase_invoice_count": len(invoices),
            "reservation_count": len(reservations),
            "purchase_invoice_names": sorted(invoices),
            "reservation_names": sorted(reservations),
        },
        "note": note,
    }
    report_path = os.environ.get("FINPLAT_CONCURRENCY_EVIDENCE", "concurrency-evidence.json")
    temporary_path = f"{report_path}.tmp"
    try:
        if os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as stream:
                previous = json.load(stream)
            if not isinstance(previous, dict) or not isinstance(previous.get("scenarios"), list):
                raise ValueError("existing evidence must be an object containing a scenarios list")
        else:
            previous = {"scenarios": []}
        if any(
            isinstance(item, dict) and item.get("scenario") == scenario
            for item in previous["scenarios"]
        ):
            raise ValueError(f"scenario {scenario!r} is already recorded")
        previous["scenarios"].append(record)
        with open(temporary_path, "w", encoding="utf-8") as stream:
            json.dump(previous, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary_path, report_path)
    except (OSError, ValueError) as exc:
        try:
            if os.path.exists(temporary_path):
                os.remove(temporary_path)
        except OSError:
            pass
        raise AssertionError(f"could not persist concurrency evidence to {report_path}: {exc}") from exc
    print(f"Purchase Invoice concurrency evidence: {json.dumps(record, sort_keys=True)}")


def _committed(bill_no: str) -> tuple[list[str], list[str]]:
    _init()
    import frappe

    try:
        invoices = frappe.get_all("Purchase Invoice", filters={"bill_no": bill_no}, pluck="name")
        reservations = frappe.get_all(IDENTITY_DOCTYPE, filters={"bill_no": bill_no}, pluck="name")
        frappe.db.rollback()
        return invoices, reservations
    finally:
        _destroy()


# -- A. two platform requests race -------------------------------------
@needs_bench
def test_two_independent_ensure_requests_commit_one_invoice(bench):
    bill_no = _fresh_bill_no()
    try:
        results, evidence = _run_together(bill_no)
        invoices, reservations = _committed(bill_no)

        assert len(invoices) == 1, invoices
        assert len(reservations) == 1, reservations
        outcomes = sorted(
            result["outcome"] for result in results if isinstance(result, dict)
        )
        assert outcomes == ["created", "existing"], results
        assert all(item.get("committed") is True for item in evidence), evidence
        names = {result["name"] for result in results if isinstance(result, dict)}
        assert names == set(invoices)
        _record_concurrency_evidence(
            "platform_ensure_vs_platform_ensure", bill_no, results, evidence, invoices, reservations
        )
    finally:
        _cleanup(bill_no)


# -- B. a native Frappe create races the endpoint ----------------------
@needs_bench
def test_a_native_create_racing_the_endpoint_still_commits_one_invoice(bench):
    bill_no = _fresh_bill_no()
    try:
        results, evidence = _run_together(bill_no, native=True)
        invoices, reservations = _committed(bill_no)

        assert len(invoices) == 1, invoices
        assert len(reservations) == 1, reservations
        native_result = results[1]
        ensure_result = results[0]
        if isinstance(native_result, Exception):
            # Atomic Ensure won; native Frappe validation refused the second identity.
            assert "reserved" in str(native_result) or "identity" in str(native_result).lower(), native_result
            assert evidence[1].get("rolled_back") is True, evidence
            assert evidence[0].get("committed") is True, evidence
            assert isinstance(ensure_result, dict) and ensure_result["outcome"] == "created", results
        else:
            # Native Frappe won; Atomic Ensure must recover it as the existing Draft.
            assert isinstance(native_result, str) and native_result in invoices, results
            assert isinstance(ensure_result, dict) and ensure_result["outcome"] == "existing", results
            assert ensure_result["name"] == native_result
            assert evidence[1].get("committed") is True, evidence
            assert evidence[0].get("committed") is True, evidence
        _record_concurrency_evidence(
            "native_document_insert_vs_atomic_ensure", bill_no, results, evidence, invoices, reservations
        )
    finally:
        _cleanup(bill_no)


# -- C. identity dimensions remain independent -------------------------
def _create_temporary_supplier() -> str:
    """Create one disposable Supplier using the configured Supplier's valid setup values."""
    _init()
    import frappe

    try:
        configured = frappe.db.get_value(
            "Supplier", SUPPLIER, ["supplier_group", "country"], as_dict=True
        )
        if not configured or not configured.get("supplier_group"):
            pytest.fail("the configured Supplier does not provide a valid Supplier Group fixture")
        frappe.set_user("Administrator")
        supplier = frappe.get_doc(
            {
                "doctype": "Supplier",
                "supplier_name": f"Finance Platform Concurrency {uuid.uuid4().hex[:12]}",
                "supplier_group": configured["supplier_group"],
                "supplier_type": "Company",
                "country": configured.get("country"),
            }
        )
        supplier.insert(ignore_permissions=True)
        frappe.db.commit()
        return supplier.name
    except Exception:
        frappe.db.rollback()
        raise
    finally:
        _destroy()


def _delete_temporary_supplier(supplier_name: str) -> None:
    """Delete only the disposable Supplier created by this test."""
    _init()
    import frappe

    try:
        frappe.set_user("Administrator")
        if frappe.db.exists("Supplier", supplier_name):
            frappe.delete_doc("Supplier", supplier_name, force=True, ignore_permissions=True)
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        raise
    finally:
        _destroy()


@needs_bench
def test_same_company_invoice_number_with_different_suppliers_has_distinct_identities(bench):
    bill_no = _fresh_bill_no()
    temporary_supplier = None
    try:
        temporary_supplier = _create_temporary_supplier()
        _init()
        import frappe

        from finance_platform_erpnext import api

        try:
            frappe.set_user(INTEGRATION_USER)
            first = api.ensure_purchase_invoice_draft(
                company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
            )
            second = api.ensure_purchase_invoice_draft(
                company=COMPANY,
                bill_no=bill_no,
                supplier=temporary_supplier,
                document=_document(bill_no, supplier=temporary_supplier),
            )
            assert first["outcome"] == "created"
            assert second["outcome"] == "created"
            assert second["name"] != first["name"]
            frappe.db.commit()
        finally:
            frappe.db.rollback()
            _destroy()

        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 2, invoices
        assert len(reservations) == 2, reservations
    finally:
        _cleanup(bill_no)
        if temporary_supplier:
            _delete_temporary_supplier(temporary_supplier)


@needs_bench
def test_same_supplier_invoice_number_in_different_allowlisted_companies_has_distinct_identities(bench):
    bill_no = _fresh_bill_no()
    second_company = os.environ.get("FINPLAT_FRAPPE_SECOND_COMPANY", "").strip()
    if not second_company:
        pytest.fail("FINPLAT_FRAPPE_SECOND_COMPANY is required for Company-scoped identity verification")
    if second_company == COMPANY:
        pytest.fail("FINPLAT_FRAPPE_SECOND_COMPANY must differ from FINPLAT_FRAPPE_COMPANY")
    _init()
    import frappe

    from finance_platform_erpnext import api

    try:
        config = frappe.conf.get("finance_platform_purchase_invoice") or {}
        allowlist = config.get("companies")
        if not isinstance(allowlist, (list, tuple)) or second_company not in allowlist:
            pytest.fail("the integration principal is not configured with the second test Company allowlisted")
        if not frappe.db.exists("Company", second_company):
            pytest.fail(f"the configured second test Company {second_company!r} does not exist")
        frappe.set_user(INTEGRATION_USER)
        first = api.ensure_purchase_invoice_draft(
            company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
        )
        second = api.ensure_purchase_invoice_draft(
            company=second_company,
            bill_no=bill_no,
            supplier=SUPPLIER,
            document=_document(bill_no, company=second_company),
        )
        assert first["outcome"] == "created"
        assert second["outcome"] == "created"
        assert first["name"] != second["name"]
        frappe.db.commit()
    finally:
        frappe.db.rollback()
        _destroy()

    try:
        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 2, invoices
        assert len(reservations) == 2, reservations
        _init()
        import frappe
        rows = frappe.get_all(
            "Purchase Invoice",
            filters={"bill_no": bill_no},
            fields=["name", "company", "supplier"],
        )
        assert {row["company"] for row in rows} == {COMPANY, second_company}
        assert {row["supplier"] for row in rows} == {SUPPLIER}
    finally:
        try:
            frappe.db.rollback()
        except Exception:
            pass
        _destroy()
        _cleanup(bill_no)


@needs_bench
def test_exact_duplicate_identity_returns_the_single_existing_draft_owner(bench):
    bill_no = _fresh_bill_no()
    try:
        _init()
        import frappe

        from finance_platform_erpnext import api

        try:
            frappe.set_user(INTEGRATION_USER)
            first = api.ensure_purchase_invoice_draft(
                company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
            )
            second = api.ensure_purchase_invoice_draft(
                company=COMPANY, bill_no=bill_no, supplier=SUPPLIER, document=_document(bill_no)
            )
            assert first["outcome"] == "created"
            assert second["outcome"] == "existing"
            assert second["name"] == first["name"]
            frappe.db.commit()
        finally:
            frappe.db.rollback()
            _destroy()
        invoices, reservations = _committed(bill_no)
        assert invoices == [first["name"]]
        assert len(reservations) == 1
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
        rollback_evidence = _database_evidence(frappe)
        frappe.db.rollback()
        _destroy()

        invoices, reservations = _committed(bill_no)
        assert invoices == []
        assert reservations == []
        _record_concurrency_evidence(
            "explicit_transaction_rollback", bill_no, ["claim rolled back"], [rollback_evidence],
            invoices, reservations, note="The reservation and invoice are both absent from a separate connection.",
        )

        # A later, complete request creates exactly one invoice.
        results, evidence = _run_together(bill_no)
        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 1
        assert len(reservations) == 1
        assert [r for r in results if isinstance(r, dict)][0]["outcome"] in {"created", "existing"}
        assert all(item.get("committed") is True for item in evidence), evidence
        _record_concurrency_evidence(
            "post_rollback_retry", bill_no, results, evidence, invoices, reservations
        )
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
        frappe.db.rollback()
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
        try:
            patch.execute()
            patch.execute()
            # Direct patch invocation is not the Frappe patch runner; commit its successful writes explicitly.
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            raise
        finally:
            _destroy()

        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 1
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

        try:
            frappe.set_user("Administrator")
            names = []
            first = frappe.get_doc(_document(bill_no))
            first.insert()
            names.append(first.name)
            second_bill_no = f"{bill_no}-LEGACY"
            second = frappe.get_doc(_document(second_bill_no))
            second.insert()
            names.append(second.name)

            # Recreate the legacy pre-app state: two valid invoices whose identity now collides,
            # with the reservations removed. set_value bypasses validate intentionally for test setup.
            frappe.db.set_value(
                "Purchase Invoice", second.name, "bill_no", bill_no, update_modified=False
            )
            for name in names:
                frappe.db.delete(IDENTITY_DOCTYPE, {"purchase_invoice": name})
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            raise
        finally:
            _destroy()

        _init()
        database = None
        try:
            database = _database_evidence(frappe)
            conflicts = patch._conflicts()
            mine = [item for item in conflicts if item["bill_no"] == bill_no]
            assert mine and sorted(mine[0]["documents"]) == sorted(names)
            with pytest.raises(frappe.ValidationError) as refusal:
                patch.execute()
        finally:
            # An operator-run patch is rolled back by the patch runner. This test calls execute()
            # directly, so it must explicitly discard the failed transaction before closing it.
            frappe.db.rollback()
            _destroy()

        invoices, reservations = _committed(bill_no)
        assert len(invoices) == 2
        assert reservations == [], "the patch must write nothing when the Site holds duplicates"
        _record_concurrency_evidence(
            "backfill_existing_duplicates",
            bill_no,
            [refusal.value],
            [database],
            invoices,
            reservations,
            note="Backfill refused before inserting reservations; both legacy invoices remained unchanged.",
        )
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
        assert answer["database"] == "mariadb"
    finally:
        _destroy()
