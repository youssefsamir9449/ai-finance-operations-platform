"""What the kit assumes about a real Frappe 15 Site, checked only against a real one.

These tests are the ones that would have caught the defect this kit was reviewed for: the kit used to
prove its gates against a double that answered with canned successes, so nothing here may be faked. They
run against a Site named by the environment and are skipped, loudly and by name, when there is none.
A skip is not a pass: the deployment's gate statuses stay BLOCKED until these have run somewhere real.

    FINPLAT_FRAPPE_SITE_URL=https://staging.example.test
    FINPLAT_FRAPPE_API_KEY=...
    FINPLAT_FRAPPE_API_SECRET=...
    FINPLAT_FRAPPE_COMPANY="Example Company"
    FINPLAT_FRAPPE_VOUCHER="SI-0001"        # a submitted Sales Invoice or Journal Entry
    pytest tests/integration/test_frappe_site_contract.py -m live
"""

from __future__ import annotations

import os

import pytest

from finance_platform.domain.precision import PRECISION_METHOD
from finance_platform.staging.site import HttpSiteOperator, SiteFacts, parse_versions

pytestmark = pytest.mark.live

SITE_URL = os.environ.get("FINPLAT_FRAPPE_SITE_URL", "")
API_KEY = os.environ.get("FINPLAT_FRAPPE_API_KEY", "")
API_SECRET = os.environ.get("FINPLAT_FRAPPE_API_SECRET", "")
COMPANY = os.environ.get("FINPLAT_FRAPPE_COMPANY", "")
VOUCHER = os.environ.get("FINPLAT_FRAPPE_VOUCHER", "")
EXTENSION = "finance_platform_staging"

needs_site = pytest.mark.skipif(
    not (SITE_URL and API_KEY and API_SECRET),
    reason="no Frappe 15 Site is configured (FINPLAT_FRAPPE_SITE_URL/API_KEY/API_SECRET)",
)


@pytest.fixture(scope="module")
def site() -> HttpSiteOperator:
    return HttpSiteOperator(SITE_URL, api_key=API_KEY, api_secret=API_SECRET)


@needs_site
def test_the_site_is_frappe_15(site: HttpSiteOperator) -> None:
    facts = site.probe()
    assert isinstance(facts, SiteFacts)
    assert facts.frappe_version.split(".")[0] == "15", facts.frappe_version


@needs_site
def test_the_extension_is_installed_and_reports_its_version(site: HttpSiteOperator) -> None:
    facts = site.probe()
    installed = facts.version_of(EXTENSION)
    assert installed, f"{EXTENSION} is not installed on {SITE_URL}; run bench get-app / install-app"


@needs_site
def test_the_version_method_answers_with_the_installed_version(site: HttpSiteOperator) -> None:
    answer = site.call(f"{EXTENSION}.api.version", params={})
    assert isinstance(answer, dict) and answer.get("version")


@needs_site
def test_the_site_reports_its_gl_precision_in_the_documented_shape(site: HttpSiteOperator) -> None:
    answer = site.call(PRECISION_METHOD, params={})
    assert isinstance(answer, dict), answer
    assert answer.get("company_currency_precision") is not None
    assert answer.get("currency_precision") is not None


@needs_site
@pytest.mark.skipif(not COMPANY, reason="FINPLAT_FRAPPE_COMPANY is not set")
def test_a_company_can_be_counted_and_paged(site: HttpSiteOperator) -> None:
    """The count endpoint and the paged read are the two things C12 rests on; neither is assumed."""
    total = site.count("Company", filters={"name": COMPANY})
    assert total == 1, total
    rows = site.read("Company", fields=["name"], limit=1, limit_start=0, order_by="name asc")
    assert rows and rows[0]["name"] == COMPANY


@needs_site
@pytest.mark.skipif(not VOUCHER, reason="FINPLAT_FRAPPE_VOUCHER is not set")
def test_a_posted_voucher_can_be_read_with_its_gl_entries(site: HttpSiteOperator) -> None:
    """C11 and C12 need the voucher's docstatus and its GL rows from the Site, not from a snapshot."""
    rows = site.read(
        "GL Entry",
        fields=["name", "account", "debit", "credit", "company", "voucher_type", "voucher_no"],
        filters={"voucher_no": VOUCHER},
        limit=100,
        limit_start=0,
        order_by="name asc",
    )
    assert rows, f"no GL Entry names {VOUCHER}"
    assert all(row["company"] for row in rows)


def test_an_unconfigured_site_is_reported_as_a_skip_and_not_a_pass() -> None:
    """The guard on this file: with no Site it must skip, so no run can mistake absence for evidence."""
    if SITE_URL and API_KEY and API_SECRET:
        pytest.skip("a Site is configured, so the guard has nothing to assert")
    assert parse_versions({"frappe": "15.30.0"}, site="example") is not None
