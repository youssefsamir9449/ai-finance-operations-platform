"""Live contract tests against an installed Frappe 15 Site.

These tests do not use FakeSite or an injected HTTP transport. A skip means the corresponding
live contract was not exercised and is not evidence that a staging gate can close.

Required base environment:
    FINPLAT_FRAPPE_SITE_URL
    FINPLAT_FRAPPE_API_KEY
    FINPLAT_FRAPPE_API_SECRET

Additional configuration:
    FINPLAT_FRAPPE_COMPANY
    FINPLAT_FRAPPE_CURRENCY
    FINPLAT_FRAPPE_VOUCHER_TYPE
    FINPLAT_FRAPPE_VOUCHER
    FINPLAT_STAGING_USERS='[{"user":"...","roles":[...],"companies":[...]}]'

Optional negative authorization probes:
    FINPLAT_FRAPPE_UNAUTHORIZED_API_KEY / FINPLAT_FRAPPE_UNAUTHORIZED_API_SECRET
    FINPLAT_FRAPPE_UNREGISTERED_USER
"""

from __future__ import annotations

import json
import os

import pytest

from finance_platform.domain.precision import (
    PRECISION_METHOD,
    PrecisionConfiguration,
    resolve_gl_entry_precision,
)
from finance_platform.domain.gl import GL_ENTRY_FIELDS
from finance_platform.staging.config import extension_api_method
from finance_platform.staging.site import HttpSiteOperator, SiteFacts, SiteUnavailable, parse_versions

pytestmark = pytest.mark.live

SITE_URL = os.environ.get("FINPLAT_FRAPPE_SITE_URL", "")
API_KEY = os.environ.get("FINPLAT_FRAPPE_API_KEY", "")
API_SECRET = os.environ.get("FINPLAT_FRAPPE_API_SECRET", "")
COMPANY = os.environ.get("FINPLAT_FRAPPE_COMPANY", "")
CURRENCY = os.environ.get("FINPLAT_FRAPPE_CURRENCY", "")
VOUCHER_TYPE = os.environ.get("FINPLAT_FRAPPE_VOUCHER_TYPE", "Sales Invoice")
VOUCHER = os.environ.get("FINPLAT_FRAPPE_VOUCHER", "")
EXTENSION = "finance_platform_staging"
EXTENSION_VERSION = os.environ.get("FINPLAT_STAGING_EXTENSION_VERSION", "0.2.0")
try:
    INTEGRATION_USERS = json.loads(os.environ.get("FINPLAT_STAGING_USERS", "[]"))
except ValueError:
    INTEGRATION_USERS = []
UNREGISTERED_USER = os.environ.get("FINPLAT_FRAPPE_UNREGISTERED_USER", "")
UNAUTHORIZED_KEY = os.environ.get("FINPLAT_FRAPPE_UNAUTHORIZED_API_KEY", "")
UNAUTHORIZED_SECRET = os.environ.get("FINPLAT_FRAPPE_UNAUTHORIZED_API_SECRET", "")
ALLOW_MUTATING_LIVE_TESTS = os.environ.get("FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS") == "1"

needs_site = pytest.mark.skipif(
    not (SITE_URL and API_KEY and API_SECRET),
    reason="live Frappe test skipped: FINPLAT_FRAPPE_SITE_URL/API_KEY/API_SECRET are not all configured",
)
needs_company = pytest.mark.skipif(
    not COMPANY,
    reason="live Company test skipped: FINPLAT_FRAPPE_COMPANY is not configured",
)
needs_precision = pytest.mark.skipif(
    not (COMPANY and CURRENCY),
    reason="live precision test skipped: FINPLAT_FRAPPE_COMPANY/CURRENCY are required",
)
needs_voucher = pytest.mark.skipif(
    not (COMPANY and VOUCHER and VOUCHER_TYPE),
    reason="live voucher/GL test skipped: Company, voucher type and voucher are required",
)
needs_integration_users = pytest.mark.skipif(
    not (
        isinstance(INTEGRATION_USERS, list)
        and INTEGRATION_USERS
        and all(
            isinstance(user, dict)
            and isinstance(user.get("user"), str)
            and isinstance(user.get("roles"), list)
            and isinstance(user.get("companies"), list)
            for user in INTEGRATION_USERS
        )
    ),
    reason="live extension tests skipped: FINPLAT_STAGING_USERS must contain the exact configured integration users",
)
needs_live_mutation = pytest.mark.skipif(
    not ALLOW_MUTATING_LIVE_TESTS,
    reason=(
        "mutating Frappe integration test skipped: set FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1 "
        "only on a disposable staging Site with dedicated integration accounts"
    ),
)
needs_unregistered = pytest.mark.skipif(
    not UNREGISTERED_USER,
    reason="negative target authorization test skipped: FINPLAT_FRAPPE_UNREGISTERED_USER is not configured",
)
needs_unauthorized_principal = pytest.mark.skipif(
    not (UNAUTHORIZED_KEY and UNAUTHORIZED_SECRET),
    reason=(
        "negative deployment-principal test skipped: FINPLAT_FRAPPE_UNAUTHORIZED_API_KEY/"
        "FINPLAT_FRAPPE_UNAUTHORIZED_API_SECRET are not configured"
    ),
)


@pytest.fixture(scope="module")
def site() -> HttpSiteOperator:
    # The default transport is intentional. Injected httpx clients are test transports and cannot
    # establish a production Site attestation.
    return HttpSiteOperator(SITE_URL, api_key=API_KEY, api_secret=API_SECRET)


@needs_site
def test_the_site_is_frappe_15_and_reports_the_installed_extension(site: HttpSiteOperator) -> None:
    facts = site.probe()
    assert isinstance(facts, SiteFacts)
    assert facts.frappe_version.split(".")[0] == "15", facts.frappe_version
    assert facts.version_of(EXTENSION) == EXTENSION_VERSION, facts.app_versions
    answer = site.call(extension_api_method(EXTENSION, "version"), params={})
    assert answer == {"app": EXTENSION, "version": EXTENSION_VERSION}


@needs_site
@needs_company
def test_company_uses_the_typed_count_and_read_contract(site: HttpSiteOperator) -> None:
    filters = [["name", "=", COMPANY]]
    total = site.count("Company", filters=filters)
    assert total == 1, total
    rows = site.read(
        "Company",
        filters=filters,
        fields=["name"],
        limit=1,
        limit_start=0,
        order_by="name asc",
    )
    assert rows == [{"name": COMPANY}]


@needs_site
@needs_precision
def test_both_gl_amount_fields_match_the_documented_precision_contract(site: HttpSiteOperator) -> None:
    answers = {}
    for field_name in ("debit", "credit"):
        answers[field_name] = site.call(
            PRECISION_METHOD,
            params={"company": COMPANY, "currency": CURRENCY, "field": field_name},
        )
        assert isinstance(answers[field_name], dict)
        assert answers[field_name].get("field", {}).get("fieldname") == field_name
    debit = PrecisionConfiguration.from_site_response(
        answers["debit"], company=COMPANY, currency=CURRENCY, field_name="debit"
    )
    credit = PrecisionConfiguration.from_site_response(
        answers["credit"], company=COMPANY, currency=CURRENCY, field_name="credit"
    )
    resolved = resolve_gl_entry_precision(debit, credit)
    assert answers["debit"]["effective_precision"] == resolved.decimals
    assert answers["credit"]["effective_precision"] == resolved.decimals


@needs_site
@needs_voucher
def test_submitted_voucher_and_nonempty_gl_set_are_complete_and_company_attributed(
    site: HttpSiteOperator,
) -> None:
    voucher = site.read(
        VOUCHER_TYPE,
        filters=[["name", "=", VOUCHER]],
        fields=["name", "company", "docstatus"],
        limit=2,
    )
    assert len(voucher) == 1, voucher
    assert voucher[0]["name"] == VOUCHER
    assert voucher[0]["company"] == COMPANY
    assert voucher[0]["docstatus"] == 1

    filters = [
        ["voucher_type", "=", VOUCHER_TYPE],
        ["voucher_no", "=", VOUCHER],
        ["company", "=", COMPANY],
    ]
    initial = site.count("GL Entry", filters=filters)
    assert initial > 0, "a required submitted voucher cannot be verified from an empty GL set"
    assert initial <= 500, "the live contract refuses GL sets larger than the configured 500-row bound"

    rows = []
    offset = 0
    while offset < initial:
        limit = min(100, initial - offset)
        page = site.read(
            "GL Entry",
            filters=filters,
            fields=list(GL_ENTRY_FIELDS),
            limit=limit,
            limit_start=offset,
            order_by="name asc",
        )
        assert page, f"GL pagination stopped at {offset} of {initial}"
        assert len(page) <= limit
        rows.extend(page)
        offset += len(page)

    extra = site.read(
        "GL Entry",
        filters=filters,
        fields=["name"],
        limit=1,
        limit_start=initial,
        order_by="name asc",
    )
    final = site.count("GL Entry", filters=filters)
    assert not extra, extra
    assert initial == final == len(rows)
    assert len({row["name"] for row in rows}) == len(rows)
    assert all(
        row["company"] == COMPANY
        and row["voucher_type"] == VOUCHER_TYPE
        and row["voucher_no"] == VOUCHER
        for row in rows
    )


@needs_site
@needs_integration_users
def test_installed_extension_exposes_exact_authorized_user_state(site: HttpSiteOperator) -> None:
    names = {entry["user"] for entry in INTEGRATION_USERS}
    assert len(names) == len(INTEGRATION_USERS)
    users_arg = json.dumps(INTEGRATION_USERS)

    for entry in INTEGRATION_USERS:
        roles = site.call(
            extension_api_method(EXTENSION, "user_roles"),
            params={"user": entry["user"]},
        )
        assert isinstance(roles, list) and set(roles) == set(entry["roles"])

    permissions = site.call(
        extension_api_method(EXTENSION, "company_permissions"),
        params={"users": users_arg},
    )
    isolation = site.call(
        extension_api_method(EXTENSION, "isolation"),
        params={"users": users_arg},
    )
    state = site.call(
        extension_api_method(EXTENSION, "user_state"),
        params={"users": users_arg},
    )

    assert isinstance(permissions, dict) and set(permissions) == names
    assert isinstance(isolation, dict) and isolation.get("isolated") is True
    assert isinstance(isolation.get("per_user"), dict)
    assert set(isolation["per_user"]) == names
    assert isinstance(state, dict) and set(state) == names
    for entry in INTEGRATION_USERS:
        user = entry["user"]
        rows = permissions[user]
        assert isinstance(rows, list)
        assert all(
            row.get("name")
            and row.get("user") == user
            and row.get("allow") == "Company"
            and row.get("apply_to_all_doctypes") == 1
            and row.get("applicable_for") in (None, "")
            and row.get("is_default") == 0
            and row.get("hide_descendants") == 1
            for row in rows
        )
        expected_companies = set(entry["companies"])
        actual_companies = {row["for_value"] for row in rows}
        assert actual_companies == expected_companies
        assert len(rows) == len(expected_companies)
        assert len({row["name"] for row in rows}) == len(rows)
        isolation_row = isolation["per_user"][user]
        assert isolation_row["ok"] is True
        assert isolation_row["missing"] == []
        assert isolation_row["unexpected"] == []
        assert isolation_row["duplicates"] == []
        assert isolation_row["invalid"] == []
        assert {row["for_value"] for row in isolation_row["expected"]} == expected_companies
        assert isolation_row["actual"] == rows
        assert state[user]["roles"] == sorted(entry["roles"])
        assert state[user]["company_permissions"] == rows


@needs_site
@needs_integration_users
@needs_live_mutation
def test_real_apply_and_restore_round_trip_complete_frappe_permission_state(
    site: HttpSiteOperator,
) -> None:
    """Opt-in CAS test: successful restore and drift refusal on the allowlisted disposable Site."""
    users_json = json.dumps(INTEGRATION_USERS)
    original = site.call(extension_api_method(EXTENSION, "user_state"), params={"users": users_json})
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    assert isinstance(original, dict) and set(original) == expected_names

    allowed_roles = {
        "Accounts User",
        "Accounts Manager",
        "Sales User",
        "Purchase User",
        "Stock User",
        "Report Manager",
    }
    permission_fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    for user, state in original.items():
        assert isinstance(state, dict) and set(state) == {"roles", "company_permissions"}
        if set(state["roles"]) - allowed_roles:
            pytest.skip(
                f"live mutation test skipped: {user} has baseline roles outside the extension allowlist"
            )
        assert isinstance(state["company_permissions"], list)
        if any(
            not isinstance(row, dict) or set(row) != permission_fields
            for row in state["company_permissions"]
        ):
            pytest.skip(f"live mutation test skipped: {user} has an incomplete Company permission row")
        for row in state["company_permissions"]:
            assert site.read(
                "Company",
                filters=[["name", "=", row["for_value"]]],
                fields=["name"],
                limit=1,
            ), f"baseline Company {row['for_value']} no longer exists"

    expected_current = None
    try:
        applied = site.call(
            extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": users_json},
        )
        assert isinstance(applied, dict) and set(applied) == {"applied", "state"}
        assert applied["applied"] == [entry["user"] for entry in INTEGRATION_USERS]

        # Use an independent Site read-back as the compare-and-swap precondition.
        expected_current = site.call(
            extension_api_method(EXTENSION, "user_state"),
            params={"users": users_json},
        )
        assert isinstance(expected_current, dict) and set(expected_current) == expected_names
        assert applied["state"] == expected_current

        isolation = site.call(
            extension_api_method(EXTENSION, "isolation"),
            params={"users": users_json},
        )
        assert isolation["isolated"] is True
        assert set(isolation["per_user"]) == expected_names
        assert all(item["ok"] is True for item in isolation["per_user"].values())

        # A stale but structurally valid expected state must conflict, and must not change the Site.
        stale_expected = json.loads(json.dumps(expected_current))
        first_user = INTEGRATION_USERS[0]["user"]
        first_row = stale_expected[first_user]["company_permissions"][0]
        first_row["hide_descendants"] = 0 if first_row["hide_descendants"] == 1 else 1
        with pytest.raises(SiteUnavailable, match=r"answered 409.*rollback conflict"):
            site.call(
                extension_api_method(EXTENSION, "restore_state"),
                params={
                    "state": json.dumps(original),
                    "expected_current": json.dumps(stale_expected),
                },
            )
        after_conflict = site.call(
            extension_api_method(EXTENSION, "user_state"),
            params={"users": users_json},
        )
        assert after_conflict == expected_current
    finally:
        # Never guess a post-deployment state if the independent read-back was not obtained.
        # In that case the disposable Site requires operator reconciliation.
        if expected_current is not None:
            restored = site.call(
                extension_api_method(EXTENSION, "restore_state"),
                params={
                    "state": json.dumps(original),
                    "expected_current": json.dumps(expected_current),
                },
            )
            after_restore = site.call(
                extension_api_method(EXTENSION, "user_state"),
                params={"users": users_json},
            )
            assert restored == {"restored": after_restore}
            assert after_restore == original


@needs_site
@needs_integration_users
@needs_unregistered
def test_authorized_deployment_principal_cannot_target_an_unregistered_user(
    site: HttpSiteOperator,
) -> None:
    expanded = [
        *INTEGRATION_USERS,
        {
            "user": UNREGISTERED_USER,
            "roles": ["Accounts User"],
            "companies": list(INTEGRATION_USERS[0]["companies"]),
        },
    ]
    with pytest.raises(SiteUnavailable):
        site.call(
            extension_api_method(EXTENSION, "user_roles"),
            params={"user": UNREGISTERED_USER},
        )
    for method in ("company_permissions", "isolation", "user_state", "apply_permissions"):
        with pytest.raises(SiteUnavailable):
            site.call(
                extension_api_method(EXTENSION, method),
                params={"users": json.dumps(expanded)},
            )
    with pytest.raises(SiteUnavailable):
        site.call(
            extension_api_method(EXTENSION, "restore_state"),
            params={
                "state": json.dumps({UNREGISTERED_USER: {"roles": [], "company_permissions": []}}),
                "expected_current": json.dumps({UNREGISTERED_USER: {"roles": [], "company_permissions": []}}),
            },
        )


@needs_site
@needs_integration_users
@needs_unauthorized_principal
def test_an_ordinary_authenticated_user_cannot_call_deployment_readbacks() -> None:
    unauthorized = HttpSiteOperator(
        SITE_URL,
        api_key=UNAUTHORIZED_KEY,
        api_secret=UNAUTHORIZED_SECRET,
    )
    for method in ("user_roles", "company_permissions", "isolation", "user_state"):
        with pytest.raises(SiteUnavailable, match=r"answered (401|403)"):
            unauthorized.call(
                extension_api_method(EXTENSION, method),
                params=(
                    {"user": INTEGRATION_USERS[0]["user"]}
                    if method == "user_roles"
                    else {"users": json.dumps(INTEGRATION_USERS)}
                ),
            )
    with pytest.raises(SiteUnavailable, match=r"answered (401|403)"):
        unauthorized.call(
            extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": json.dumps(INTEGRATION_USERS)},
        )
    with pytest.raises(SiteUnavailable, match=r"answered (401|403)"):
        unauthorized.call(
            extension_api_method(EXTENSION, "restore_state"),
            params={
                "state": json.dumps({
                    entry["user"]: {"roles": [], "company_permissions": []}
                    for entry in INTEGRATION_USERS
                }),
                "expected_current": json.dumps({
                    entry["user"]: {"roles": [], "company_permissions": []}
                    for entry in INTEGRATION_USERS
                }),
            },
        )

