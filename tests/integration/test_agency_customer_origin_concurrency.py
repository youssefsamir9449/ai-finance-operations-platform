"""The immutable Customer origin on a real Frappe 16 / MariaDB Agency Site.

These are the only tests that can close the origin race. The fake-Site suite proves what the
client and the lifecycle do with the endpoint's answers; it cannot prove that the endpoint's
`FOR UPDATE` row lock is real, that two concurrent claims serialize on one row, or that the loser
sees the winner's committed origin. That needs the actual MariaDB runtime, the actual installed
`finance_platform_staging` app, the actual `Customer` DocType with its `crm_deal` field, and the
real `claim_origin` implementation, so these tests skip loudly when no disposable Agency Site is
configured - and a skip is never a pass.

Run them on the self-hosted Agency bench host:

    export FINPLAT_AGENCY_SITES_PATH=/srv/frappe/agency-bench/sites
    export FINPLAT_AGENCY_SITE=agency.example.test
    export FINPLAT_AGENCY_COMPANY='the-exact-existing-company-name'
    export FINPLAT_AGENCY_INTEGRATION_USER=finplat-agency@example.test
    export FINPLAT_AGENCY_BASE_URL=http://127.0.0.1:8000
    export FINPLAT_AGENCY_INTEGRATION_TOKEN='api-key:api-secret'
    export FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1
    export FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1
    pytest tests/integration/test_agency_customer_origin_concurrency.py -m live -q

Both attestation flags are required for every test here, exactly as the staging live acceptance
requires them: the first authorizes mutating tests, the second is the operator's explicit
statement that this exact Site is isolated and disposable. A manual run against a production
Agency Site or any customer Site is never acceptable.

Two layers run against the real Site, and they prove different things:

- Layer A (the race): two threads, each with its own `frappe.init`/`frappe.connect` (a genuinely
  independent MariaDB connection, proven by a distinct `CONNECTION_ID()`), synchronized at a
  barrier immediately before the locking read, so both requests reach the row lock at the same
  moment. The winner commits; the loser waits on the row lock, then reads and returns the winner's
  origin. Direct Python invocation is not an HTTP request: each worker commits only after its
  whole operation succeeds and rolls back on failure, which is the request-transaction semantics
  the endpoint relies on.
- Layer B (the endpoint): the real HTTP method
  `/api/method/finance_platform_staging.customer_origin.claim_origin` through Frappe's request
  dispatcher, with the integration account's real credentials: authentication, argument
  validation, the allowlist authorization boundary, the refused cases, the response shape, and
  two racing HTTP claims whose outcome the row lock alone decides. The HTTP layer needs the Site
  URL and the integration token; when the mutating attestations are present but either is
  missing, these tests fail closed instead of skipping, because an authorized mutating run
  without its complete configuration is a misconfiguration, not a lesser acceptance.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

import pytest

pytestmark = pytest.mark.live

SITES_PATH = os.environ.get("FINPLAT_AGENCY_SITES_PATH", "")
SITE = os.environ.get("FINPLAT_AGENCY_SITE", "")
COMPANY = os.environ.get("FINPLAT_AGENCY_COMPANY", "")
INTEGRATION_USER = os.environ.get("FINPLAT_AGENCY_INTEGRATION_USER", "")
BASE_URL = os.environ.get("FINPLAT_AGENCY_BASE_URL", "").rstrip("/")
INTEGRATION_TOKEN = os.environ.get("FINPLAT_AGENCY_INTEGRATION_TOKEN", "")
MUTATION_ALLOWED = os.environ.get("FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS", "") == "1"
DISPOSABLE_CONFIRMED = os.environ.get("FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED", "") == "1"

APP = "finance_platform_staging"
CLAIM_METHOD = f"{APP}.customer_origin.claim_origin"
CLAIM_PATH = f"/api/method/{CLAIM_METHOD}"
INTEGRATION_ALLOWLIST_KEY = "finance_platform_staging_integration_users"

needs_agency_site = pytest.mark.skipif(
    not (SITES_PATH and SITE and COMPANY and INTEGRATION_USER),
    reason=(
        "no disposable Agency Site is configured (FINPLAT_AGENCY_SITES_PATH, "
        "FINPLAT_AGENCY_SITE, FINPLAT_AGENCY_COMPANY, FINPLAT_AGENCY_INTEGRATION_USER)"
    ),
)
needs_mutation_authorization = pytest.mark.skipif(
    not (MUTATION_ALLOWED and DISPOSABLE_CONFIRMED),
    reason=(
        "the mutating Agency origin tests require both explicit attestations: "
        "FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1 and FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1"
    ),
)

required_scenarios = {
    "two_concurrent_claims_one_winner",
    "repeat_claims_are_idempotent_and_never_overwrite",
    "missing_customer_refused",
    "malformed_deal_refused",
    "nonexistent_deal_refused",
    "unauthorized_caller_refused",
    "interrupted_request_rolls_back_no_persisted_claim",
    "non_transactional_storage_refused",
    "http_endpoint_claims_repeats_and_no_overwrite",
    "http_two_concurrent_claims_one_winner",
}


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
    rows = frappe.db.sql("SELECT CONNECTION_ID() AS connection_id", as_dict=True)
    if len(rows) != 1 or not rows[0].get("connection_id"):
        raise AssertionError("MariaDB did not report exactly one non-empty worker connection ID")
    isolation_rows = frappe.db.sql(
        "SELECT @@transaction_isolation AS isolation", as_dict=True
    )
    isolation = str((isolation_rows[0] or {}).get("isolation") or "")
    if isolation.replace("-", " ").strip().upper() != "REPEATABLE READ":
        raise AssertionError(f"the session is not REPEATABLE READ: {isolation!r}")
    return {
        "frappe_version": str(getattr(frappe, "__version__", "") or ""),
        "database_engine": str(getattr(frappe.db, "db_type", "") or ""),
        "database_version": str(frappe.db.sql("SELECT VERSION() AS v", as_dict=True)[0].get("v")),
        "transaction_isolation": isolation,
        "connection_id": str(rows[0].get("connection_id")),
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "commit_sha": os.environ.get("GITHUB_SHA", "local"),
    }


def _observe_environment() -> dict[str, Any]:
    """Record what the runtime actually reports - never a value copied from the lock.

    The workflow gate compares these observations against the repository's lock; this module
    observes and does not compare, so the evidence is observation and the contract check is a
    separate, independent step.
    """
    _init()
    try:
        import frappe

        from finance_platform_staging import __version__ as extension_version

        engine_rows = frappe.db.sql(
            "select engine from information_schema.tables "
            "where table_schema = database() and table_name = 'tabCustomer'",
            as_dict=True,
        )
        if not engine_rows:
            raise AssertionError("tabCustomer is missing from MariaDB; its engine is unknown")
        observed = {
            "workflow_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
            "commit_sha": os.environ.get("GITHUB_SHA", "local"),
            "frappe_version": str(getattr(frappe, "__version__", "") or ""),
            "erpnext_version": str(frappe.get_attr("erpnext.__version__") or ""),
            "crm_version": str(frappe.get_attr("crm.__version__") or ""),
            "extension_version": str(extension_version or ""),
            "database_engine": str(getattr(frappe.db, "db_type", "") or ""),
            "database_version": str(
                frappe.db.sql("SELECT VERSION() AS v", as_dict=True)[0].get("v")
            ),
            "tabcustomer_engine": str((engine_rows[0] or {}).get("engine") or ""),
        }
        isolation_rows = frappe.db.sql(
            "SELECT @@transaction_isolation AS isolation", as_dict=True
        )
        observed["transaction_isolation"] = str(
            (isolation_rows[0] or {}).get("isolation") or ""
        )
        frappe.db.rollback()
        return observed
    finally:
        _destroy()


def _record_environment() -> dict[str, Any]:
    """Persist the observed environment once; the workflow gate holds it against the lock."""
    report_path = os.environ.get("FINPLAT_AGENCY_ORIGIN_EVIDENCE", "agency-origin-evidence.json")
    observed = _observe_environment()
    try:
        if os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as stream:
                previous = json.load(stream)
            if not isinstance(previous, dict):
                raise ValueError("existing evidence must be an object")
        else:
            previous = {"scenarios": [], "cleanup": []}
        if "scenarios" not in previous or not isinstance(previous.get("scenarios"), list):
            previous["scenarios"] = []
        if "cleanup" not in previous or not isinstance(previous.get("cleanup"), list):
            previous["cleanup"] = []
        previous["environment"] = observed
        temporary = f"{report_path}.tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(previous, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, report_path)
    except (OSError, ValueError) as exc:
        raise AssertionError(f"could not persist environment evidence: {exc}") from exc
    return observed


@pytest.fixture(scope="module", autouse=True)
def _reset_origin_evidence():
    """Do not let a prior run contaminate this run's evidence."""
    report = os.environ.get("FINPLAT_AGENCY_ORIGIN_EVIDENCE", "agency-origin-evidence.json")
    try:
        if os.path.exists(report):
            os.remove(report)
    except OSError as exc:
        pytest.fail(f"could not reset Agency origin evidence file {report}: {exc}")
    yield
    # The final cleanup outcome is evidence: every scenario's records must have been deleted by
    # the end of the module, and the gate re-reads this summary.
    if os.path.exists(report):
        try:
            with open(report, encoding="utf-8") as stream:
                evidence = json.load(stream)
            scenarios = [item.get("scenario") for item in evidence.get("scenarios", [])]
            cleanups = {item.get("scenario") for item in evidence.get("cleanup", [])}
            missing_cleanup = sorted(set(scenarios) - cleanups)
            if missing_cleanup:
                pytest.fail(
                    "these scenarios left no verified cleanup record: "
                    + ", ".join(str(name) for name in missing_cleanup)
                )
        except (OSError, ValueError) as exc:
            pytest.fail(f"the Agency origin evidence could not be re-read for cleanup: {exc}")


@pytest.fixture()
def bench():
    """A connected disposable Agency Site with the locked extension installed."""
    pytest.importorskip("frappe")
    _init()
    import frappe

    try:
        if APP not in frappe.get_installed_apps():
            pytest.skip(f"the {APP} app is not installed on this Site")
        if not frappe.get_meta("Customer").has_field("crm_deal"):
            pytest.skip("this Site's Customer has no crm_deal field; the claim cannot run")
        claim = frappe.get_attr(CLAIM_METHOD)
        if not callable(claim):
            pytest.skip(f"{CLAIM_METHOD} is not callable on this Site")
        frappe.set_user(INTEGRATION_USER)
        if not frappe.has_permission("Customer", "write"):
            pytest.skip(f"the configured integration user {INTEGRATION_USER} cannot write Customer")
        if not frappe.has_permission("CRM Deal", "read"):
            pytest.skip(
                f"the configured integration user {INTEGRATION_USER} cannot read CRM Deal, so "
                "the claim's Deal verification would refuse every origin"
            )
        allowlist = frappe.conf.get(INTEGRATION_ALLOWLIST_KEY) or []
        if INTEGRATION_USER not in list(allowlist):
            pytest.skip(
                f"the Site's site_config.json does not list {INTEGRATION_USER} in "
                f"{INTEGRATION_ALLOWLIST_KEY}; the 0.5.0 claim endpoint refuses callers outside "
                "the integration allowlist. Configure the allowlist per deploy/agency-site/README.md"
            )
        yield []
    finally:
        try:
            frappe.db.rollback()
        finally:
            _destroy()


def _record_evidence(scenario: str, workers: list[dict[str, Any]], extra: dict[str, Any]) -> None:
    """Persist one auditable outcome per scenario; the workflow gate re-reads this file."""
    report_path = os.environ.get("FINPLAT_AGENCY_ORIGIN_EVIDENCE", "agency-origin-evidence.json")
    record = {
        "scenario": scenario,
        "workflow_run_id": os.environ.get("GITHUB_RUN_ID", "local"),
        "commit_sha": os.environ.get("GITHUB_SHA", "local"),
        "workers": workers,
        **extra,
    }
    previous: dict[str, Any]
    try:
        if os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as stream:
                previous = json.load(stream)
            if not isinstance(previous, dict) or not isinstance(previous.get("scenarios"), list):
                raise ValueError("existing evidence must contain a scenarios list")
        else:
            previous = {"scenarios": [], "cleanup": []}
        if any(
            isinstance(item, dict) and item.get("scenario") == scenario
            for item in previous["scenarios"]
        ):
            raise ValueError(f"scenario {scenario!r} is already recorded")
        previous["scenarios"].append(record)
        temporary = f"{report_path}.tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(previous, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, report_path)
    except (OSError, ValueError) as exc:
        raise AssertionError(f"could not persist origin evidence to {report_path}: {exc}") from exc
    print(f"Agency origin evidence: {json.dumps(record, sort_keys=True)}")


def _record_cleanup(scenario: str, records: dict[str, Any], *, extra: dict[str, Any] | None = None) -> None:
    """Record that exactly the records this scenario created were deleted, after verifying it.

    The cleanup evidence names what was deleted and by which scenario, so the gate can check that
    a scenario only ever removed the records it created. Call this only after the deletion
    succeeded; a failed deletion raises and fails the test without a cleanup record.
    """
    report_path = os.environ.get("FINPLAT_AGENCY_ORIGIN_EVIDENCE", "agency-origin-evidence.json")
    entry = {
        "scenario": scenario,
        "created": {
            "customer": str(records.get("customer", "")),
            "deals": [str(deal) for deal in records.get("deals", [])],
            "organization": str(records.get("organization", "")),
        },
        "deleted": True,
    }
    if extra:
        entry.update(extra)
    try:
        if os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as stream:
                previous = json.load(stream)
            if not isinstance(previous, dict):
                raise ValueError("existing evidence must be an object")
        else:
            previous = {"scenarios": [], "cleanup": []}
        if "cleanup" not in previous or not isinstance(previous.get("cleanup"), list):
            previous["cleanup"] = []
        previous["cleanup"].append(entry)
        temporary = f"{report_path}.tmp"
        with open(temporary, "w", encoding="utf-8") as stream:
            json.dump(previous, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, report_path)
    except (OSError, ValueError) as exc:
        raise AssertionError(f"could not persist cleanup evidence to {report_path}: {exc}") from exc


def _record_environment_once() -> None:
    """The first connected scenario records the observed environment for this run."""
    report_path = os.environ.get("FINPLAT_AGENCY_ORIGIN_EVIDENCE", "agency-origin-evidence.json")
    try:
        if os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as stream:
                previous = json.load(stream)
            if isinstance(previous, dict) and "environment" in previous:
                return
    except (OSError, ValueError):
        pass
    _record_environment()


# -- unique test records and their cleanup -----------------------------
def _suffix() -> str:
    return uuid.uuid4().hex[:12]


def _create_race_records() -> dict[str, str]:
    """One isolated test Customer with an empty origin, two same-identity CRM Deals."""
    _init()
    import frappe

    try:
        frappe.set_user("Administrator")
        suffix = _suffix()
        organization = frappe.get_doc(
            {"doctype": "CRM Organization", "organization_name": f"FP Origin Race Org {suffix}"}
        )
        organization.insert(ignore_permissions=True)
        deals = []
        for _ in range(2):
            deal = frappe.get_doc(
                {
                    "doctype": "CRM Deal",
                    "status": "New",
                    "organization": organization.name,
                }
            )
            deal.insert(ignore_permissions=True)
            deals.append(str(deal.name))
        customer_group = frappe.get_all("Customer Group", limit=1, pluck="name", order_by="name asc")
        territory = frappe.get_all("Territory", limit=1, pluck="name", order_by="name asc")
        if not customer_group or not territory:
            raise RuntimeError("the Site has no Customer Group or Territory to create a Customer in")
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_type": "Company",
                "customer_name": f"FP Origin Race Customer {suffix}",
                "customer_group": customer_group[0],
                "territory": territory[0],
                "company": COMPANY,
                "crm_deal": "",
            }
        )
        customer.insert(ignore_permissions=True)
        frappe.db.commit()
        return {"organization": str(organization.name), "customer": str(customer.name), "deals": deals}
    except Exception:
        frappe.db.rollback()
        raise
    finally:
        _destroy()


def _delete_race_records(records: dict[str, str]) -> None:
    """Delete only the records this test created, after independently verifying the state."""
    _init()
    import frappe

    try:
        frappe.set_user("Administrator")
        for deal in records.get("deals", []):
            if frappe.db.exists("CRM Deal", deal):
                frappe.delete_doc("CRM Deal", deal, force=True, ignore_permissions=True)
        customer = records.get("customer", "")
        if frappe.db.exists("Customer", customer):
            frappe.delete_doc("Customer", customer, force=True, ignore_permissions=True)
        organization = records.get("organization", "")
        if frappe.db.exists("CRM Organization", organization):
            frappe.delete_doc("CRM Organization", organization, force=True, ignore_permissions=True)
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        raise
    finally:
        _destroy()


def _persisted_origin(customer: str) -> str:
    """Read the Customer row from MariaDB through a fresh, independent connection."""
    _init()
    import frappe

    try:
        rows = frappe.db.sql(
            "select crm_deal from `tabCustomer` where name = %s", (customer,), as_dict=True
        )
        frappe.db.rollback()
        if not rows:
            raise AssertionError(f"Customer {customer} disappeared from MariaDB")
        return str((rows[0] or {}).get("crm_deal") or "")
    finally:
        _destroy()


def _customer_count_with_origin(origin: str) -> int:
    """How many Customers record this Deal as their origin: the race must leave exactly one."""
    _init()
    import frappe

    try:
        rows = frappe.db.sql(
            "select count(*) as n from `tabCustomer` where crm_deal = %s", (origin,), as_dict=True
        )
        frappe.db.rollback()
        return int((rows[0] or {}).get("n") or 0)
    finally:
        _destroy()


# -- the race ----------------------------------------------------------
def _claim_in_thread(
    customer: str,
    deal: str,
    results: list,
    evidence: list[dict[str, Any]],
    index: int,
    barrier: threading.Barrier,
    *,
    abort_after_claim: bool = False,
) -> None:
    """One origin claim in one genuinely independent Frappe transaction."""
    frappe = None
    connected = False
    state = evidence[index]
    try:
        _init()
        import frappe as frappe_module

        frappe = frappe_module
        connected = True
        frappe.set_user(INTEGRATION_USER)
        state.update(_database_evidence(frappe))
        state["user"] = INTEGRATION_USER
        # Bound the lock wait so a failed contention test cannot strand the worker.
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 35")
        from finance_platform_staging import customer_origin

        value = customer_origin.claim_origin(customer=customer, deal=deal)
        if abort_after_claim:
            # The request dies after the endpoint returned but before its transaction could
            # commit: Frappe rolls the request transaction back, the same way an unhandled
            # exception after the whitelisted method ends would.
            raise RuntimeError("simulated interruption before the request transaction committed")
        frappe.db.commit()
        state["committed"] = True
        results[index] = value
    except Exception as exc:  # noqa: BLE001 - expected loser/interrupted outcomes are asserted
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
                frappe.db.rollback()
                state["connection_rolled_back_before_destroy"] = True
            except Exception as rollback_error:  # noqa: BLE001
                state["final_rollback_error"] = f"{type(rollback_error).__name__}: {rollback_error}"
            try:
                _destroy()
                state["destroyed"] = True
            except Exception as destroy_error:  # noqa: BLE001
                state["destroy_error"] = f"{type(destroy_error).__name__}: {destroy_error}"


def _synchronize_claims_at_the_storage_check(barrier: threading.Barrier):
    """Hold both claims after the storage check, immediately before the locking read.

    The storage check is module-local to `finance_platform_staging.customer_origin` and runs once
    per claim, after the argument validation and before `frappe.get_doc(..., for_update=True)`.
    Both workers therefore reach the row lock at the same instant, and the barrier is the
    test-client synchronization the race needs.
    """
    from finance_platform_staging import customer_origin

    original = customer_origin._require_transactional_storage

    def synchronized(doctype):
        if doctype == "Customer":
            barrier.wait(timeout=30)
        return original(doctype)

    customer_origin._require_transactional_storage = synchronized

    def restore() -> None:
        customer_origin._require_transactional_storage = original

    return restore


@needs_agency_site
@needs_mutation_authorization
def test_two_independent_connections_race_to_claim_one_origin(bench):
    """Exactly one racing claim wins; the loser receives the persisted winner and nothing is lost."""
    _record_environment_once()
    records = _create_race_records()
    restore = None
    try:
        customer = records["customer"]
        first, second = records["deals"]
        results: list = [None, None]
        evidence: list[dict[str, Any]] = [{}, {}]
        barrier = threading.Barrier(2, timeout=30)
        restore = _synchronize_claims_at_the_storage_check(barrier)
        threads = [
            threading.Thread(
                target=_claim_in_thread,
                args=(customer, first, results, evidence, 0, barrier),
                name="origin-claim-0",
            ),
            threading.Thread(
                target=_claim_in_thread,
                args=(customer, second, results, evidence, 1, barrier),
                name="origin-claim-1",
            ),
        ]
        deadline = time.monotonic() + 70
        started: list[threading.Thread] = []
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
            for thread in started:
                if thread.is_alive():
                    thread.join()
            raise AssertionError(f"origin claim workers exceeded the deadline: {alive}")

        assert not barrier.broken, "the storage-check barrier broke or timed out"
        assert all(item.get("destroyed") for item in evidence), evidence
        # Two independent database connections, proven by MariaDB itself.
        connection_ids = [item.get("connection_id") for item in evidence]
        assert all(connection_ids), evidence
        assert len(set(connection_ids)) == 2, f"the claims did not use two distinct connections: {evidence}"
        for item in evidence:
            assert item.get("database_engine") == "mariadb", item
            assert item.get("committed") is True and "error" not in item, item
        # Exactly one request claimed the origin; the loser received the winner's Deal.
        answers = [result for result in results if isinstance(result, dict)]
        assert len(answers) == 2, results
        winners = [answer for answer in answers if answer.get("claimed") is True]
        losers = [answer for answer in answers if answer.get("claimed") is False]
        assert len(winners) == 1 and len(losers) == 1, answers
        assert winners[0]["crm_deal"] in {first, second}, answers
        assert losers[0]["crm_deal"] == winners[0]["crm_deal"], answers
        assert all(answer.get("customer") == customer for answer in answers), answers
        persisted = _persisted_origin(customer)
        assert persisted == winners[0]["crm_deal"], "the persisted origin is not the winner"
        # The origin was never overwritten and no second Customer appeared.
        assert _customer_count_with_origin(persisted) == 1
        _record_evidence(
            "two_concurrent_claims_one_winner",
            evidence,
            {
                "customer": customer,
                "winner_deal": persisted,
                "loser_deal": second if persisted == first else first,
                "persisted_origin": persisted,
                "customer_count_with_origin": 1,
                "answers": [
                    {key: answer[key] for key in ("claimed", "crm_deal", "customer")}
                    for answer in answers
                ],
                "losing_answer": {k: losers[0][k] for k in ("claimed", "crm_deal")},
            },
        )
    finally:
        if restore is not None:
            restore()
        _delete_race_records(records)
        _record_cleanup("two_concurrent_claims_one_winner", records)


@needs_agency_site
@needs_mutation_authorization
def test_repeat_claims_are_idempotent_and_never_overwrite(bench):
    """A second claim - same Deal or the other one - returns the existing origin unchanged."""
    _record_environment_once()
    records = _create_race_records()
    try:
        customer = records["customer"]
        first, second = records["deals"]
        _init()
        import frappe

        from finance_platform_staging import customer_origin

        try:
            frappe.set_user(INTEGRATION_USER)
            claimed = customer_origin.claim_origin(customer=customer, deal=first)
            assert claimed["claimed"] is True and claimed["crm_deal"] == first
            frappe.db.commit()
            # Repeating the same claim changes nothing.
            same = customer_origin.claim_origin(customer=customer, deal=first)
            assert same["claimed"] is False and same["crm_deal"] == first
            # Claiming through the other Deal does not move the origin either.
            other = customer_origin.claim_origin(customer=customer, deal=second)
            assert other["claimed"] is False and other["crm_deal"] == first
            frappe.db.commit()
        finally:
            frappe.db.rollback()
            _destroy()
        assert _persisted_origin(customer) == first
        _record_evidence(
            "repeat_claims_are_idempotent_and_never_overwrite",
            [],
            {"customer": customer, "persisted_origin": first, "attempts": [first, first, second]},
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("repeat_claims_are_idempotent_and_never_overwrite", records)


@needs_agency_site
@needs_mutation_authorization
def test_a_missing_customer_and_a_malformed_deal_are_refused(bench):
    """The endpoint refuses a Customer that does not exist and a missing Deal argument."""
    _record_environment_once()
    records = _create_race_records()
    try:
        _init()
        import frappe

        from finance_platform_staging import customer_origin

        try:
            frappe.set_user(INTEGRATION_USER)
            with pytest.raises(frappe.DoesNotExistError):
                customer_origin.claim_origin(customer=f"FP-RACE-404-{_suffix()}", deal=records["deals"][0])
            for malformed in ("", "   ", None):
                with pytest.raises(frappe.PermissionError):
                    customer_origin.claim_origin(customer=records["customer"], deal=malformed)
        finally:
            frappe.db.rollback()
            _destroy()
        # No refusal above wrote anything.
        assert _persisted_origin(records["customer"]) == ""
        _record_evidence(
            "missing_customer_refused",
            [],
            {"missing": f"FP-RACE-404-{_suffix()}"},
        )
        _record_evidence(
            "malformed_deal_refused",
            [],
            {"refused_values": ["", "   ", None], "persisted_origin": ""},
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("missing_customer_refused", records)
        _record_cleanup("malformed_deal_refused", records)


@needs_agency_site
@needs_mutation_authorization
def test_a_nonexistent_deal_is_refused_and_no_origin_is_written(bench):
    """A well-formed but nonexistent Deal name is refused: the origin never points at nothing.

    This is the malformed-Deal gap the endpoint's argument validation could not see: empty and
    null Deals were refused, but a non-empty identifier for a Deal that does not exist would have
    been written as the origin. The 0.5.0 endpoint verifies the Deal exists and that the caller
    may read it, so the refusal here is the documented fail-closed behavior.
    """
    _record_environment_once()
    records = _create_race_records()
    try:
        customer = records["customer"]
        nonexistent = f"CRM-DEAL-NOT-EXIST-{_suffix()}"
        _init()
        import frappe

        from finance_platform_staging import customer_origin

        try:
            frappe.set_user(INTEGRATION_USER)
            with pytest.raises(frappe.DoesNotExistError):
                customer_origin.claim_origin(customer=customer, deal=nonexistent)
        finally:
            frappe.db.rollback()
            _destroy()
        assert _persisted_origin(customer) == "", "a nonexistent Deal was persisted as an origin"
        _record_evidence(
            "nonexistent_deal_refused",
            [],
            {"refused_deal": nonexistent, "persisted_origin": ""},
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("nonexistent_deal_refused", records)


@needs_agency_site
@needs_mutation_authorization
def test_an_unauthorized_caller_cannot_change_the_customer(bench):
    """An authenticated account without Customer write permission is refused and changes nothing."""
    _record_environment_once()
    records = _create_race_records()
    readonly_user = None
    _init()
    import frappe

    try:
        frappe.set_user("Administrator")
        readonly_user = f"fp-origin-readonly-{_suffix()}@example.test"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": readonly_user,
                "first_name": "FP Origin Readonly",
                "enabled": 1,
                "user_type": "System User",
            }
        )
        user.insert(ignore_permissions=True)
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        raise
    finally:
        _destroy()

    try:
        _init()
        try:
            frappe.set_user(readonly_user)
            if frappe.has_permission("Customer", "write"):
                pytest.skip("the disposable Site grants every user Customer write; nothing to refuse")
            from finance_platform_staging import customer_origin

            with pytest.raises(frappe.PermissionError):
                customer_origin.claim_origin(customer=records["customer"], deal=records["deals"][0])
        finally:
            frappe.db.rollback()
            _destroy()
        assert _persisted_origin(records["customer"]) == ""
        _record_evidence("unauthorized_caller_refused", [], {"unauthorized_user": readonly_user})
    finally:
        _delete_race_records(records)
        _record_cleanup("unauthorized_caller_refused", records)
        if readonly_user:
            _init()
            try:
                import frappe as frappe_module

                frappe_module.set_user("Administrator")
                if frappe_module.db.exists("User", readonly_user):
                    frappe_module.delete_doc("User", readonly_user, force=True, ignore_permissions=True)
                frappe_module.db.commit()
            except Exception:
                frappe_module.db.rollback()
                raise
            finally:
                _destroy()


@needs_agency_site
@needs_mutation_authorization
def test_an_interrupted_request_leaves_no_persisted_claim(bench):
    """A request whose transaction never commits persists nothing, and a clean retry claims once."""
    _record_environment_once()
    records = _create_race_records()
    try:
        customer = records["customer"]
        first = records["deals"][0]
        results: list = [None]
        evidence: list[dict[str, Any]] = [{}]
        _claim_in_thread(
            customer,
            first,
            results,
            evidence,
            0,
            threading.Barrier(1, timeout=30),
            abort_after_claim=True,
        )
        assert isinstance(results[0], RuntimeError), results[0]
        assert evidence[0].get("rolled_back") is True, evidence
        # MariaDB did not persist the interrupted claim.
        assert _persisted_origin(customer) == "", "the interrupted request left a persisted claim"
        # A clean retry claims exactly once.
        _init()
        import frappe

        from finance_platform_staging import customer_origin

        try:
            frappe.set_user(INTEGRATION_USER)
            retried = customer_origin.claim_origin(customer=customer, deal=first)
            assert retried["claimed"] is True and retried["crm_deal"] == first
            frappe.db.commit()
        finally:
            frappe.db.rollback()
            _destroy()
        assert _persisted_origin(customer) == first
        _record_evidence(
            "interrupted_request_rolls_back_no_persisted_claim",
            evidence,
            {"customer": customer, "persisted_origin_after_interruption": "", "retry_origin": first},
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("interrupted_request_rolls_back_no_persisted_claim", records)


@needs_agency_site
@needs_mutation_authorization
def test_unverifiable_transactional_storage_is_refused(bench):
    """The endpoint's own storage check fails closed when it cannot prove the table is InnoDB.

    A DocType whose table does not exist answers the engine question with no row, which the
    endpoint reads as an unverifiable storage engine and refuses - the same fail-closed branch a
    non-InnoDB table takes. The claim's own `tabCustomer` engine is verified positively here too.
    Turning the live `tabCustomer` into MyISAM to force the other branch is deliberately not done:
    it would break the disposable Site's own operation mid-test, and the refusal branch is one
    `if` shared by both cases.
    """
    _record_environment_once()
    records = _create_race_records()
    try:
        _init()
        import frappe

        from finance_platform_staging import company_update

        try:
            frappe.set_user(INTEGRATION_USER)
            with pytest.raises(frappe.ValidationError):
                company_update._require_transactional_storage("FP Origin Race Missing Doctype")
            engine_rows = frappe.db.sql(
                "select engine from information_schema.tables "
                "where table_schema = database() and table_name = 'tabCustomer'",
                as_dict=True,
            )
            engine = str((engine_rows[0] or {}).get("engine") or "") if engine_rows else ""
            assert engine.lower() == "innodb", f"tabCustomer is {engine or 'missing'!r}"
            frappe.db.rollback()
        finally:
            _destroy()
        _record_evidence(
            "non_transactional_storage_refused",
            [],
            {"tabcustomer_engine": "innodb", "missing_doctype": "FP Origin Race Missing Doctype"},
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("non_transactional_storage_refused", records)


# -- the HTTP endpoint -------------------------------------------------
def _http_request(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    token: str | None = None,
    timeout: float = 35.0,
) -> tuple[int, dict[str, Any] | None]:
    """One real request through Frappe's HTTP dispatcher, with the Site's own Host header.

    `token=None` sends no Authorization header at all, which is how an unauthenticated caller
    reaches the endpoint; `token=_TOKEN` is the integration account's real credential, which is
    sent to the Site and never printed.
    """
    url = f"{BASE_URL}{path}"
    headers = {"Host": SITE, "Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"token {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        status = int(exc.code)
    else:
        status = int(response.status)
    parsed: dict[str, Any] | None = None
    if body:
        try:
            parsed = json.loads(body.decode("utf-8"))
        except ValueError:
            parsed = None
    return status, parsed


def _claim_over_http(customer: str, deal: str, *, token: str | None = None) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
    status, body = _http_request(
        "POST", CLAIM_PATH, payload={"customer": customer, "deal": deal}, token=token
    )
    message = body.get("message") if isinstance(body, dict) else None
    return status, message, body


def _require_http_configuration() -> None:
    """Fail closed when an authorized mutating run lacks its HTTP layer configuration.

    A skip here would let an authorized mutating acceptance pass quietly without its HTTP layer,
    which is exactly the silent-partial-pass this suite exists to prevent.
    """
    if not (BASE_URL and INTEGRATION_TOKEN):
        pytest.fail(
            "the mutating Agency origin acceptance is authorized, but its HTTP layer is not "
            "configured: FINPLAT_AGENCY_BASE_URL and FINPLAT_AGENCY_INTEGRATION_TOKEN are "
            "required, because Layer B exercises the real endpoint through Frappe's request "
            "dispatcher. An authorized mutating run without its complete configuration is a "
            "misconfiguration, not a lesser acceptance."
        )


@needs_agency_site
@needs_mutation_authorization
def test_the_http_endpoint_claims_repeats_and_never_overwrites(bench):
    """Layer B: the real endpoint through Frappe's request dispatcher and authentication.

    A valid first claim wins; repeating the same claim and attempting a different Deal both
    return the established origin without overwriting it; a missing Customer, a malformed
    argument, a nonexistent Deal and an unauthenticated caller are refused; a GET is refused
    because the method is POST-only; and the response carries exactly the three documented
    fields - never a database internal or a credential.
    """
    _require_http_configuration()
    _record_environment_once()
    records = _create_race_records()
    try:
        customer = records["customer"]
        first, second = records["deals"]

        status, message, _body = _claim_over_http(customer, first)
        assert status == 200, f"the first HTTP claim was not accepted: {status}"
        assert isinstance(message, dict), "the accepted claim carries no result object"
        assert message.get("claimed") is True and message.get("crm_deal") == first, message
        assert set(message) == {"claimed", "crm_deal", "customer"}, message

        persisted = _persisted_origin(customer)
        assert persisted == first, "the HTTP claim did not persist the origin"

        # A repeated claim through the same HTTP path is idempotent.
        status, message, _body = _claim_over_http(customer, first)
        assert status == 200 and message.get("claimed") is False and message.get("crm_deal") == first

        # A different Deal through HTTP does not move the origin.
        status, message, _body = _claim_over_http(customer, second)
        assert status == 200 and message.get("claimed") is False and message.get("crm_deal") == first

        # A missing Customer is a missing record.
        status, _message, body = _claim_over_http(f"FP-RACE-404-{_suffix()}", first)
        assert status == 404, f"a missing Customer was not refused: {status}"
        assert isinstance(body, dict) and body.get("exc_type") == "DoesNotExistError", body

        # A malformed argument is refused.
        status, _message, body = _claim_over_http(customer, "")
        assert status in (403, 417), f"a malformed Deal was not refused: {status}"
        status, _message, body = _claim_over_http(customer, "   ")
        assert status in (403, 417), f"a blank Deal was not refused: {status}"

        # A well-formed but nonexistent Deal is refused, not written.
        nonexistent = f"CRM-DEAL-NOT-EXIST-{_suffix()}"
        status, _message, body = _claim_over_http(customer, nonexistent)
        assert status == 404, f"a nonexistent Deal was not refused over HTTP: {status}"
        assert isinstance(body, dict) and body.get("exc_type") == "DoesNotExistError", body

        # An unauthenticated caller is refused and changes nothing.
        status, _message, body = _claim_over_http(customer, second, token=None)
        assert status == 403, f"an unauthenticated claim was not refused: {status}"

        # The method is POST-only: the dispatcher refuses a GET.
        status, _body = _http_request("GET", CLAIM_PATH, payload=None, token=INTEGRATION_TOKEN)
        assert status == 403, f"a GET against the POST-only endpoint was not refused: {status}"

        # Nothing but the first claim was ever written.
        assert _persisted_origin(customer) == first
        assert _customer_count_with_origin(first) == 1
        _record_evidence(
            "http_endpoint_claims_repeats_and_no_overwrite",
            [],
            {
                "customer": customer,
                "first_claim": first,
                "persisted_origin": first,
                "attempts": [first, first, second],
                "http_status_first_claim": 200,
                "http_status_unauthenticated": 403,
                "http_status_get": 403,
                "http_status_nonexistent_deal": 404,
            },
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("http_endpoint_claims_repeats_and_no_overwrite", records)


@needs_agency_site
@needs_mutation_authorization
def test_two_concurrent_http_claims_prove_one_winner(bench):
    """Layer B race: two HTTP claims fired together, decided by the row lock alone.

    No request-level instrumentation is used and none is needed: the row lock is the control the
    endpoint exists for, so both requests are simply sent as close together as a barrier allows,
    and the persisted outcome - exactly one winner, one immutable origin, no second Customer - is
    read back independently afterwards.
    """
    _require_http_configuration()
    _record_environment_once()
    records = _create_race_records()
    try:
        customer = records["customer"]
        first, second = records["deals"]
        outcomes: list[tuple[int, dict[str, Any] | None] | None] = [None, None]
        barrier = threading.Barrier(2, timeout=30)

        def claim_over_http(index: int, deal: str) -> None:
            try:
                barrier.wait(timeout=30)
                outcomes[index] = _claim_over_http(customer, deal)[:2]
            except Exception as exc:  # noqa: BLE001 - asserted below as a failed claim
                outcomes[index] = exc

        threads = [
            threading.Thread(target=claim_over_http, args=(0, first), name="http-origin-claim-0"),
            threading.Thread(target=claim_over_http, args=(1, second), name="http-origin-claim-1"),
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 70
        for thread in threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        alive = [thread.name for thread in threads if thread.is_alive()]
        assert not alive, f"the HTTP claim workers exceeded the deadline: {alive}"
        assert not barrier.broken, "the HTTP claim barrier broke or timed out"

        answers = [outcome for outcome in outcomes if isinstance(outcome, tuple)]
        assert len(answers) == 2, outcomes
        assert all(status == 200 for status, _message in answers), answers
        messages = [message for _status, message in answers]
        assert all(isinstance(message, dict) for message in messages), answers
        winners = [message for message in messages if message.get("claimed") is True]
        losers = [message for message in messages if message.get("claimed") is False]
        assert len(winners) == 1 and len(losers) == 1, answers
        assert losers[0].get("crm_deal") == winners[0].get("crm_deal"), answers

        persisted = _persisted_origin(customer)
        assert persisted == winners[0].get("crm_deal"), "the persisted HTTP origin is not the winner"
        assert persisted in {first, second}
        assert _customer_count_with_origin(persisted) == 1
        _record_evidence(
            "http_two_concurrent_claims_one_winner",
            [],
            {
                "customer": customer,
                "winner_deal": persisted,
                "loser_deal": second if persisted == first else first,
                "persisted_origin": persisted,
                "customer_count_with_origin": 1,
                "responses": [
                    {key: message[key] for key in ("claimed", "crm_deal", "customer")}
                    for message in messages
                ],
            },
        )
    finally:
        _delete_race_records(records)
        _record_cleanup("http_two_concurrent_claims_one_winner", records)
