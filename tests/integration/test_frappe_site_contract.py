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
    FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1 (explicit operator attestation)

Optional negative authorization probes:
    FINPLAT_FRAPPE_UNAUTHORIZED_API_KEY / FINPLAT_FRAPPE_UNAUTHORIZED_API_SECRET
    FINPLAT_FRAPPE_UNREGISTERED_USER
"""

from __future__ import annotations

import copy
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from finance_platform.domain.precision import (
    PRECISION_METHOD,
    PrecisionConfiguration,
    resolve_gl_entry_precision,
)
from finance_platform.domain.gl import GL_ENTRY_FIELDS
from finance_platform.staging import deploy as deploy_module
from finance_platform.staging.config import extension_api_method
from finance_platform.staging.acceptance import MUTATING_TESTS, build_mutating_user_targets
from finance_platform.staging.site import HttpSiteOperator, SiteFacts, SiteUnavailable, parse_versions

pytestmark = pytest.mark.live


def _record_live_acceptance_evidence(key: str, payload: dict, *, append: bool = False) -> None:
    """Persist only fixed, deliberately constructed, non-secret acceptance facts."""
    path = os.environ.get("FINPLAT_LIVE_ACCEPTANCE_EVIDENCE_PATH")
    if not path:
        return
    temporary_path = f"{path}.tmp"
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                evidence = json.load(handle)
        else:
            evidence = {}
        if not isinstance(evidence, dict):
            raise ValueError("evidence root is not an object")
        if append:
            entries = evidence.setdefault(key, [])
            if not isinstance(entries, list):
                raise ValueError("evidence history is malformed")
            entries.append(payload)
        else:
            evidence[key] = payload
        with open(temporary_path, "w", encoding="utf-8") as handle:
            json.dump(evidence, handle, sort_keys=True)
        os.replace(temporary_path, path)
    except Exception as exc:
        raise SiteUnavailable("safe live acceptance evidence could not be recorded") from exc


def _mutating_users_json() -> str:
    return json.dumps(build_mutating_user_targets(INTEGRATION_USERS), sort_keys=True)

SITE_URL = os.environ.get("FINPLAT_FRAPPE_SITE_URL", "")
API_KEY = os.environ.get("FINPLAT_FRAPPE_API_KEY", "")
API_SECRET = os.environ.get("FINPLAT_FRAPPE_API_SECRET", "")
COMPANY = os.environ.get("FINPLAT_FRAPPE_COMPANY", "")
CURRENCY = os.environ.get("FINPLAT_FRAPPE_CURRENCY", "")
VOUCHER_TYPE = os.environ.get("FINPLAT_FRAPPE_VOUCHER_TYPE", "Sales Invoice")
VOUCHER = os.environ.get("FINPLAT_FRAPPE_VOUCHER", "")
EXTENSION = "finance_platform_staging"
EXTENSION_VERSION = os.environ.get("FINPLAT_STAGING_EXTENSION_VERSION", "0.3.0")
try:
    INTEGRATION_USERS = json.loads(os.environ.get("FINPLAT_STAGING_USERS", "[]"))
except ValueError:
    INTEGRATION_USERS = []
UNREGISTERED_USER = os.environ.get("FINPLAT_FRAPPE_UNREGISTERED_USER", "")
UNAUTHORIZED_KEY = os.environ.get("FINPLAT_FRAPPE_UNAUTHORIZED_API_KEY", "")
UNAUTHORIZED_SECRET = os.environ.get("FINPLAT_FRAPPE_UNAUTHORIZED_API_SECRET", "")
ALLOW_MUTATING_LIVE_TESTS = (
    os.environ.get("FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS") == "1"
    and os.environ.get("FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED") == "1"
)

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
        "mutating Frappe integration test skipped: both FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1 "
        "and FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1 are required after explicit operator confirmation"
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


def _restore_original_from_known_test_states(
    site: HttpSiteOperator,
    users_json: str,
    original: dict,
    known_test_states: list[dict],
    non_company_original: dict,
    *,
    test_name: str | None = None,
) -> None:
    """Restore only when both live permission domains still match a recorded test outcome."""
    if test_name is not None and test_name not in MUTATING_TESTS:
        raise SiteUnavailable("cleanup refused: unknown mutating-test identity")
    expected_users = set(original)

    def validated_state(value: object, label: str) -> dict:
        try:
            return deploy_module._validate_user_state_map(
                value, expected_users, label=label
            )
        except (TypeError, ValueError) as exc:
            raise SiteUnavailable(
                f"cleanup refused: {label} is incomplete or malformed; "
                "manual reconciliation is required"
            ) from exc

    original_state = validated_state(original, "the captured original state")
    allowed_states = [original_state]
    for index, candidate in enumerate(known_test_states):
        allowed_states.append(
            validated_state(candidate, f"recorded test-produced state {index + 1}")
        )

    if not isinstance(non_company_original, dict) or set(non_company_original) != expected_users:
        raise SiteUnavailable(
            "cleanup refused: the captured non-Company permission baseline is incomplete; "
            "manual reconciliation is required"
        )

    user_state_method = extension_api_method(EXTENSION, "user_state")
    try:
        current = validated_state(
            site.call(user_state_method, params={"users": users_json}),
            "the current Site cleanup read-back",
        )
        non_company_current = _non_company_rows(
            site, users_json, expected_users
        )
    except SiteUnavailable as exc:
        raise SiteUnavailable(
            f"cleanup refused: current Site permissions could not be established; "
            f"manual reconciliation is required ({exc})"
        ) from exc

    if non_company_current != non_company_original:
        raise SiteUnavailable(
            "cleanup refused: non-Company User Permission records drifted from the captured "
            "baseline; no restore request was sent and manual reconciliation is required"
        )

    if current == original_state:
        if test_name is not None:
            _record_live_acceptance_evidence("cleanup", {"test": test_name, "outcome": "original-state-noop", "non_company_baseline_verified": True}, append=True)
        return

    if not any(current == allowed for allowed in allowed_states):
        raise SiteUnavailable(
            "cleanup refused: current roles or Company User Permission rows do not match any "
            "state explicitly recorded as produced by this test; no restore request was sent "
            "and manual reconciliation is required"
        )

    try:
        restore_answer = site.call(
            extension_api_method(EXTENSION, "restore_state"),
            params={
                "state": json.dumps(original_state, sort_keys=True),
                "expected_current": json.dumps(current, sort_keys=True),
            },
        )
    except SiteUnavailable as exc:
        raise SiteUnavailable(
            f"cleanup refused: compare-and-swap restoration conflicted or failed ({exc}); "
            "manual reconciliation is required"
        ) from exc

    if (
        not isinstance(restore_answer, dict)
        or set(restore_answer) != {"restored"}
    ):
        raise SiteUnavailable(
            "cleanup refused: restore_state returned an incomplete response; "
            "manual reconciliation is required"
        )
    endpoint_state = validated_state(
        restore_answer["restored"], "the cleanup restore response"
    )
    if endpoint_state != original_state:
        raise SiteUnavailable(
            "cleanup refused: restore_state did not return the captured original state; "
            "manual reconciliation is required"
        )

    try:
        final_state = validated_state(
            site.call(user_state_method, params={"users": users_json}),
            "the independent post-cleanup Site read-back",
        )
        final_non_company = _non_company_rows(
            site, users_json, expected_users
        )
    except SiteUnavailable as exc:
        raise SiteUnavailable(
            f"cleanup could not independently verify the restored permission state "
            f"({exc}); manual reconciliation is required"
        ) from exc

    if final_state != original_state or final_non_company != non_company_original:
        raise SiteUnavailable(
            "cleanup could not confirm both the original Company state and original "
            "non-Company User Permission records; manual reconciliation is required"
        )
    if test_name is not None:
        _record_live_acceptance_evidence("cleanup", {"test": test_name, "outcome": "restored-and-independently-verified", "non_company_baseline_verified": True}, append=True)


def _validate_live_baseline(site: HttpSiteOperator, users_json: str) -> dict:
    """Capture a complete restorable state before the first mutating request."""
    facts = site.probe()
    assert facts.frappe_version.split(".")[0] == "15", facts.frappe_version
    assert facts.version_of(EXTENSION) == EXTENSION_VERSION, facts.app_versions
    original = site.call(
        extension_api_method(EXTENSION, "user_state"), params={"users": users_json}
    )
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    if not isinstance(original, dict) or set(original) != expected_names:
        pytest.skip("live mutation test skipped: user_state did not return the exact integration-user set")
    permission_fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    allowed_roles = {
        "Accounts User", "Accounts Manager", "Sales User",
        "Purchase User", "Stock User", "Report Manager",
    }
    permission_names = set()
    for user, state in original.items():
        if not isinstance(state, dict) or set(state) != {"roles", "company_permissions"}:
            pytest.skip(f"live mutation test skipped: {user} has incomplete baseline state")
        if (
            not isinstance(state["roles"], list)
            or len(state["roles"]) != len(set(state["roles"]))
            or state["roles"] != sorted(state["roles"])
            or set(state["roles"]) - allowed_roles
            or not isinstance(state["company_permissions"], list)
            or any(not isinstance(row, dict) or set(row) != permission_fields
                   for row in state["company_permissions"])
        ):
            pytest.skip(f"live mutation test skipped: {user} has non-restorable baseline permissions or roles")
        for row in state["company_permissions"]:
            if (
                row.get("user") != user
                or row.get("allow") != "Company"
                or not isinstance(row.get("name"), str)
                or not row["name"]
                or row["name"] in permission_names
                or not isinstance(row.get("for_value"), str)
                or not row["for_value"]
                or any(
                    not (isinstance(row.get(field), (int, bool))
                         and row[field] in (0, 1))
                    for field in ("apply_to_all_doctypes", "is_default", "hide_descendants")
                )
                or row.get("applicable_for") not in (None, "")
                   and not isinstance(row.get("applicable_for"), str)
            ):
                pytest.skip(f"live mutation test skipped: {user} has a malformed Company permission row")
            permission_names.add(row["name"])
            if not site.read(
                "Company",
                filters=[["name", "=", row["for_value"]]],
                fields=["name"],
                limit=1,
            ):
                pytest.skip(
                    f"live mutation test skipped: baseline Company {row['for_value']} does not exist"
                )
    return original


def _non_company_rows(site: HttpSiteOperator, users_json: str, expected_names: set[str]) -> dict:
    rows = site.call(
        extension_api_method(EXTENSION, "non_company_permissions"),
        params={"users": users_json},
    )
    fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    if not isinstance(rows, dict) or set(rows) != expected_names:
        raise SiteUnavailable(
            "non_company_permissions returned an incomplete integration-user map"
        )
    seen_names = set()
    normalized = {}
    for user, user_rows in rows.items():
        if not isinstance(user_rows, list):
            raise SiteUnavailable(f"non-Company User Permission rows for {user} are not a list")
        copied = []
        for row in user_rows:
            if (
                not isinstance(row, dict)
                or set(row) != fields
                or not isinstance(row.get("name"), str)
                or not row["name"]
                or row["name"] in seen_names
                or row.get("user") != user
                or not isinstance(row.get("allow"), str)
                or not row["allow"]
                or row["allow"] == "Company"
                or not isinstance(row.get("for_value"), str)
                or not isinstance(row.get("apply_to_all_doctypes"), (int, bool))
                or row["apply_to_all_doctypes"] not in (0, 1)
                or not isinstance(row.get("is_default"), (int, bool))
                or row["is_default"] not in (0, 1)
                or not isinstance(row.get("hide_descendants"), (int, bool))
                or row["hide_descendants"] not in (0, 1)
                or row.get("applicable_for") not in (None, "")
                   and not isinstance(row.get("applicable_for"), str)
            ):
                raise SiteUnavailable(
                    f"non-Company User Permission rows for {user} are incomplete or malformed"
                )
            seen_names.add(row["name"])
            copied.append(dict(row))
        if [row["name"] for row in copied] != sorted(row["name"] for row in copied):
            raise SiteUnavailable(
                f"non-Company User Permission rows for {user} are not canonically ordered"
            )
        normalized[user] = copied
    return normalized


def _record_confirmed_apply_state(
    site: HttpSiteOperator,
    users_json: str,
    applied: object,
    expected_users: set[str],
    non_company_original: dict,
    known_test_states: list[dict],
) -> dict:
    if (
        not isinstance(applied, dict)
        or set(applied) != {"applied", "state"}
        or applied.get("applied") != [entry["user"] for entry in INTEGRATION_USERS]
    ):
        raise SiteUnavailable("apply_permissions returned an incomplete response")
    try:
        applied_state = deploy_module._validate_user_state_map(
            applied["state"], expected_users, label="apply_permissions response state"
        )
        current = deploy_module._validate_user_state_map(
            site.call(
                extension_api_method(EXTENSION, "user_state"),
                params={"users": users_json},
            ),
            expected_users,
            label="independent post-apply user_state read-back",
        )
    except (TypeError, ValueError) as exc:
        raise SiteUnavailable(f"post-apply state could not be verified: {exc}") from exc
    if applied_state != current:
        raise SiteUnavailable("apply response and independent user_state read-back disagree")
    if _non_company_rows(site, users_json, expected_users) != non_company_original:
        raise SiteUnavailable(
            "non-Company User Permission records changed during apply; manual reconciliation is required"
        )
    known_test_states.extend([applied_state, current])
    return current


def _record_confirmed_restore_state(
    site: HttpSiteOperator,
    users_json: str,
    restore_answer: object,
    expected_target: dict,
    expected_users: set[str],
    non_company_original: dict,
    known_test_states: list[dict],
) -> dict:
    if not isinstance(restore_answer, dict) or set(restore_answer) != {"restored"}:
        raise SiteUnavailable("restore_state returned an incomplete response")
    try:
        endpoint_state = deploy_module._validate_user_state_map(
            restore_answer["restored"], expected_users, label="restore_state response"
        )
        independent_state = deploy_module._validate_user_state_map(
            site.call(
                extension_api_method(EXTENSION, "user_state"),
                params={"users": users_json},
            ),
            expected_users,
            label="independent post-restore user_state read-back",
        )
    except (TypeError, ValueError) as exc:
        raise SiteUnavailable(f"post-restore state could not be verified: {exc}") from exc
    if endpoint_state != expected_target or independent_state != expected_target:
        raise SiteUnavailable("restore response or independent read-back differs from its submitted target")
    if _non_company_rows(site, users_json, expected_users) != non_company_original:
        raise SiteUnavailable(
            "non-Company User Permission records changed during restore; manual reconciliation is required"
        )
    known_test_states.extend([endpoint_state, independent_state])
    return independent_state


@needs_site
@pytest.mark.live_readonly
def test_the_site_is_frappe_15_and_reports_the_installed_extension(site: HttpSiteOperator) -> None:
    facts = site.probe()
    assert isinstance(facts, SiteFacts)
    assert facts.frappe_version.split(".")[0] == "15", facts.frappe_version
    assert facts.version_of(EXTENSION) == EXTENSION_VERSION, facts.app_versions
    answer = site.call(extension_api_method(EXTENSION, "version"), params={})
    assert answer == {"app": EXTENSION, "version": EXTENSION_VERSION}
    _record_live_acceptance_evidence("site_identity", {"frappe_version": facts.frappe_version, "extension_version": facts.version_of(EXTENSION)})


@needs_site
@needs_company
@pytest.mark.live_readonly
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
    _record_live_acceptance_evidence("company_read", {"matching_records": total})


@needs_site
@needs_precision
@pytest.mark.live_readonly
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
    _record_live_acceptance_evidence("gl_precision", {"debit_precision": answers["debit"]["effective_precision"], "credit_precision": answers["credit"]["effective_precision"]})


@needs_site
@needs_voucher
@pytest.mark.live_readonly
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
    _record_live_acceptance_evidence("voucher_gl", {"submitted": True, "gl_entry_count": len(rows), "count_stable": initial == final, "company_attributed": True})


@needs_site
@needs_integration_users
@pytest.mark.live_readonly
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
    _record_live_acceptance_evidence("integration_user_state", {"integration_user_count": len(names), "role_count": sum(len(state[user]["roles"]) for user in names), "company_permission_count": sum(len(permissions[user]) for user in names)})


@needs_site
@needs_integration_users
@needs_live_mutation
@pytest.mark.live_mutating
def test_real_apply_and_restore_round_trip_complete_frappe_permission_state(
    site: HttpSiteOperator,
) -> None:
    """Opt-in CAS test: successful restore and drift refusal on the allowlisted disposable Site."""
    original_users_json = json.dumps(INTEGRATION_USERS)
    original = _validate_live_baseline(site, original_users_json)
    users_json = _mutating_users_json()
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    non_company_original = _non_company_rows(site, original_users_json, expected_names)
    known_test_states = [copy.deepcopy(original)]

    mutation_started = False
    try:
        mutation_started = True
        applied = site.call(
            extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": users_json},
        )
        expected_current = _record_confirmed_apply_state(
            site, users_json, applied, expected_names,
            non_company_original, known_test_states,
        )
        assert expected_current != original, "temporary role target must create a real Site state transition"

        isolation = site.call(
            extension_api_method(EXTENSION, "isolation"),
            params={"users": users_json},
        )
        assert isolation["isolated"] is True
        assert set(isolation["per_user"]) == expected_names
        assert all(item["ok"] is True for item in isolation["per_user"].values())

        # A stale but structurally valid expected state must conflict without partial mutation.
        stale_expected = copy.deepcopy(expected_current)
        first_user = INTEGRATION_USERS[0]["user"]
        stale_expected[first_user]["roles"] = []
        with pytest.raises(SiteUnavailable, match=r"answered 409.*rollback conflict"):
            site.call(
                extension_api_method(EXTENSION, "restore_state"),
                params={
                    "state": json.dumps(original, sort_keys=True),
                    "expected_current": json.dumps(stale_expected, sort_keys=True),
                },
            )
        after_conflict = deploy_module._validate_user_state_map(
            site.call(
                extension_api_method(EXTENSION, "user_state"),
                params={"users": users_json},
            ),
            expected_names,
            label="independent post-conflict read-back",
        )
        assert after_conflict == expected_current
        assert _non_company_rows(site, users_json, expected_names) == non_company_original
        _record_live_acceptance_evidence("apply_restore", {"state_transition": expected_current != original, "stale_cas_conflict_http_status": 409})
    finally:
        if mutation_started:
            _restore_original_from_known_test_states(
                site, original_users_json, original, known_test_states, non_company_original,
                test_name="test_real_apply_and_restore_round_trip_complete_frappe_permission_state",
            )

@needs_site
@pytest.mark.live_readonly
def test_live_mariadb_runtime_reports_the_facts_used_by_restore_state(
    site: HttpSiteOperator,
) -> None:
    facts = site.probe()
    assert facts.frappe_version.split(".")[0] == "15", facts.frappe_version
    assert facts.version_of(EXTENSION) == EXTENSION_VERSION, facts.app_versions
    runtime = site.call(extension_api_method(EXTENSION, "mariadb_runtime"), params={})
    assert isinstance(runtime, dict)
    assert runtime.get("db_type") == "mariadb"
    assert isinstance(runtime.get("server_version"), str) and runtime["server_version"].strip()
    assert str(runtime.get("transaction_isolation", "")).upper().replace("_", "-") == "REPEATABLE-READ"
    assert runtime.get("table_engines") == {
        "tabUser": "INNODB",
        "tabHas Role": "INNODB",
        "tabUser Permission": "INNODB",
    }
    index = runtime.get("user_permission_index")
    assert isinstance(index, dict)
    assert isinstance(index.get("index_name"), str) and index["index_name"]
    assert index.get("index_type") == "BTREE"
    assert isinstance(index.get("columns"), list) and index["columns"]
    assert index["columns"][0] == "user"
    assert all(isinstance(column, str) and column for column in index["columns"])
    _record_live_acceptance_evidence("mariadb_runtime", {"server_version": runtime["server_version"], "transaction_isolation": runtime["transaction_isolation"], "table_engines": runtime["table_engines"], "user_permission_index": {"index_name": index["index_name"], "index_type": index["index_type"], "columns": index["columns"]}})


@needs_site
@needs_integration_users
@pytest.mark.live_readonly
def test_live_non_company_user_permissions_are_readable_for_the_exact_allowlist(
    site: HttpSiteOperator,
) -> None:
    facts = site.probe()
    assert facts.frappe_version.split(".")[0] == "15", facts.frappe_version
    assert facts.version_of(EXTENSION) == EXTENSION_VERSION, facts.app_versions
    users_json = json.dumps(INTEGRATION_USERS)
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    before = _non_company_rows(site, users_json, expected_names)
    assert isinstance(before, dict) and set(before) == expected_names
    # This is read-only evidence. An empty set is not preservation evidence.
    total_rows = sum(len(rows) for rows in before.values())
    if total_rows == 0:
        pytest.skip(
            "non-Company permission read test skipped: no non-Company User Permission rows "
            "exist for the configured integration accounts"
        )
    assert total_rows > 0
    _record_live_acceptance_evidence("non_company_permissions", {"row_count": total_rows})


@needs_site
@needs_integration_users
@needs_live_mutation
@pytest.mark.live_mutating
def test_live_apply_and_restore_preserves_non_company_user_permissions(
    site: HttpSiteOperator,
) -> None:
    original_users_json = json.dumps(INTEGRATION_USERS)
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    original = _validate_live_baseline(site, original_users_json)
    users_json = _mutating_users_json()
    non_company_original = _non_company_rows(site, original_users_json, expected_names)
    total_rows = sum(len(rows) for rows in non_company_original.values())
    if total_rows == 0:
        pytest.skip(
            "non-Company preservation test skipped: the disposable Site has no non-Company "
            "User Permission records for the configured integration accounts"
        )
    known_test_states = [copy.deepcopy(original)]

    mutation_started = False
    try:
        mutation_started = True
        applied = site.call(
            extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": users_json},
        )
        current = _record_confirmed_apply_state(
            site, users_json, applied, expected_names,
            non_company_original, known_test_states,
        )
        assert current != original, "apply_permissions must produce a real state transition before restoration"

        restore_answer = site.call(
            extension_api_method(EXTENSION, "restore_state"),
            params={
                "state": json.dumps(original, sort_keys=True),
                "expected_current": json.dumps(current, sort_keys=True),
            },
        )
        final = _record_confirmed_restore_state(
            site, users_json, restore_answer, original, expected_names,
            non_company_original, known_test_states,
        )
        assert final == original
        _record_live_acceptance_evidence("non_company_preservation", {"state_transition": current != original, "restoration_verified": final == original, "preserved": _non_company_rows(site, users_json, expected_names) == non_company_original})
    finally:
        if mutation_started:
            _restore_original_from_known_test_states(
                site, original_users_json, original, known_test_states, non_company_original,
                test_name="test_live_apply_and_restore_preserves_non_company_user_permissions",
            )

@needs_site
@needs_integration_users
@needs_live_mutation
@pytest.mark.live_mutating
def test_live_mariadb_concurrent_restore_requests_are_compare_and_swap_serialized(
    site: HttpSiteOperator,
) -> None:
    original_users_json = json.dumps(INTEGRATION_USERS)
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    original = _validate_live_baseline(site, original_users_json)
    users_json = _mutating_users_json()
    non_company_original = _non_company_rows(site, original_users_json, expected_names)
    if sum(len(rows) for rows in non_company_original.values()) == 0:
        pytest.skip(
            "concurrent CAS test skipped: at least one real non-Company User Permission row "
            "is required to verify that concurrent restores leave unrelated records untouched"
        )
    if len(INTEGRATION_USERS) < 2:
        pytest.skip(
            "concurrent CAS test skipped: at least two dedicated integration users are required "
            "to construct two distinct full target states without inventing role assignments"
        )
    known_test_states = [copy.deepcopy(original)]

    mutation_started = False
    try:
        mutation_started = True
        applied = site.call(
            extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": users_json},
        )
        expected_current = _record_confirmed_apply_state(
            site, users_json, applied, expected_names,
            non_company_original, known_test_states,
        )
        if expected_current == original:
            pytest.skip(
                "concurrent CAS test skipped: apply_permissions produced no state transition, "
                "so there is no changed state against which to race"
            )

        first_user = INTEGRATION_USERS[0]["user"]
        second_user = INTEGRATION_USERS[1]["user"]
        existing_roles = sorted({
            role
            for state in expected_current.values()
            for role in state["roles"]
        })
        first_alternative = next(
            (role for role in existing_roles if [role] != expected_current[first_user]["roles"]),
            None,
        )
        second_alternative = next(
            (role for role in existing_roles if [role] != expected_current[second_user]["roles"]),
            None,
        )
        if first_alternative is None or second_alternative is None:
            pytest.skip(
                "concurrent CAS test skipped: two distinct valid single-role targets cannot be "
                "constructed from roles already assigned to the dedicated integration users"
            )
        target_a = copy.deepcopy(expected_current)
        target_b = copy.deepcopy(expected_current)
        target_a[first_user]["roles"] = [first_alternative]
        target_b[second_user]["roles"] = [second_alternative]
        assert target_a != target_b
        assert target_a != expected_current and target_b != expected_current
        for candidate in (target_a, target_b):
            assert set(candidate) == expected_names
            for user, state in candidate.items():
                assert set(state) == {"roles", "company_permissions"}
                assert isinstance(state["roles"], list)
                assert set(state["roles"]).issubset({
                    "Accounts User", "Accounts Manager", "Sales User",
                    "Purchase User", "Stock User", "Report Manager",
                })
                assert state["company_permissions"] == expected_current[user]["company_permissions"]

        # Either submitted target is an explicitly permitted concurrent outcome for cleanup.
        known_test_states.extend([copy.deepcopy(target_a), copy.deepcopy(target_b)])
        barrier = Barrier(3)

        def restore_competing_target(target: dict) -> tuple[str, object]:
            independent_operator = HttpSiteOperator(
                SITE_URL, api_key=API_KEY, api_secret=API_SECRET
            )
            barrier.wait(timeout=20)
            try:
                answer = independent_operator.call(
                    extension_api_method(EXTENSION, "restore_state"),
                    params={
                        "state": json.dumps(target, sort_keys=True),
                        "expected_current": json.dumps(expected_current, sort_keys=True),
                    },
                )
                return ("success", answer)
            except SiteUnavailable as exc:
                return ("refused", str(exc))

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(restore_competing_target, candidate)
                for candidate in (target_a, target_b)
            ]
            barrier.wait(timeout=20)
            outcomes = [future.result(timeout=60) for future in futures]

        successes = [answer for status, answer in outcomes if status == "success"]
        refusals = [answer for status, answer in outcomes if status == "refused"]
        assert len(successes) == 1, outcomes
        assert len(refusals) == 1, outcomes
        assert "answered 409" in refusals[0] and "rollback conflict" in refusals[0]
        winning_targets = [
            target for target in (target_a, target_b)
            if successes[0] == {"restored": target}
        ]
        assert len(winning_targets) == 1

        final = _record_confirmed_restore_state(
            site, users_json, successes[0], winning_targets[0], expected_names,
            non_company_original, known_test_states,
        )
        assert final == winning_targets[0]
        winner_index = next(index for index, (status, _) in enumerate(outcomes) if status == "success")
        loser_index = next(index for index, (status, _) in enumerate(outcomes) if status == "refused")
        labels = ("target_a", "target_b")
        _record_live_acceptance_evidence("concurrent_restore", {"winner": labels[winner_index], "loser": labels[loser_index], "loser_http_status": 409, "winner_readback_verified": final == winning_targets[0]})
    finally:
        if mutation_started:
            _restore_original_from_known_test_states(
                site, original_users_json, original, known_test_states, non_company_original,
                test_name="test_live_mariadb_concurrent_restore_requests_are_compare_and_swap_serialized",
            )

@needs_site
@needs_integration_users
@needs_live_mutation
@pytest.mark.live_mutating
def test_live_client_rollback_uses_confirmed_journal_state_and_reads_back_site(
    site: HttpSiteOperator, tmp_path,
) -> None:
    original_users_json = json.dumps(INTEGRATION_USERS)
    expected_names = {entry["user"] for entry in INTEGRATION_USERS}
    original = _validate_live_baseline(site, original_users_json)
    users_json = _mutating_users_json()
    non_company_original = _non_company_rows(site, original_users_json, expected_names)
    known_test_states = [copy.deepcopy(original)]
    mutation_started = False
    journal_path = tmp_path / "confirmed-deployment-journal.json"
    try:
        mutation_started = True
        applied = site.call(
            extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": users_json},
        )
        post_apply = _record_confirmed_apply_state(
            site, users_json, applied, expected_names,
            non_company_original, known_test_states,
        )
        if post_apply == original:
            pytest.skip(
                "client rollback test skipped: apply_permissions produced no state transition, "
                "so a confirmed rollback precondition cannot be distinguished from the snapshot"
            )

        confirmed_entry = deploy_module.JournalEntry(
            step=deploy_module.APPLY_PERMISSIONS,
            method=extension_api_method(EXTENSION, "apply_permissions"),
            params={"users": users_json},
            state=deploy_module.CONFIRMED,
            detail="live apply independently confirmed",
            verified_by="separate authenticated user_state read-back",
            readback=copy.deepcopy(post_apply),
        )
        journal = deploy_module.Journal(
            site=SITE_URL.rstrip("/"),
            extension=EXTENSION,
            extension_version=EXTENSION_VERSION,
            entries=(confirmed_entry,),
            snapshot=copy.deepcopy(original),
            snapshot_version=2,
        )
        journal_path.write_text(json.dumps(journal.to_json(), sort_keys=True), encoding="utf-8")
        persisted_journal = deploy_module.load_journal(journal_path)
        assert persisted_journal.to_json() == journal.to_json()

        stale_readback = copy.deepcopy(post_apply)
        stale_readback[INTEGRATION_USERS[0]["user"]]["roles"] = []
        stale_journal = deploy_module.Journal(
            site=journal.site,
            extension=journal.extension,
            extension_version=journal.extension_version,
            entries=(deploy_module.JournalEntry(
                step=deploy_module.APPLY_PERMISSIONS,
                method=confirmed_entry.method,
                params=confirmed_entry.params,
                state=deploy_module.CONFIRMED,
                verified_by=confirmed_entry.verified_by,
                readback=stale_readback,
            ),),
            snapshot=journal.snapshot,
            snapshot_version=journal.snapshot_version,
        )
        journal_bytes = journal_path.read_bytes()
        with pytest.raises(SiteUnavailable, match=r"answered 409.*rollback conflict"):
            deploy_module.rollback(stale_journal, operator=site)
        after_stale = deploy_module._validate_user_state_map(
            site.call(
                extension_api_method(EXTENSION, "user_state"),
                params={"users": users_json},
            ),
            expected_names,
            label="independent read-back after stale journal refusal",
        )
        assert after_stale == post_apply
        assert _non_company_rows(site, users_json, expected_names) == non_company_original
        assert journal_path.read_bytes() == journal_bytes

        for unconfirmed_state in (
            deploy_module.ATTEMPTED,
            deploy_module.FAILED,
            deploy_module.UNCERTAIN,
        ):
            unconfirmed_journal = deploy_module.Journal(
                site=journal.site,
                extension=journal.extension,
                extension_version=journal.extension_version,
                entries=(deploy_module.JournalEntry(
                    step=deploy_module.APPLY_PERMISSIONS,
                    method=confirmed_entry.method,
                    params=confirmed_entry.params,
                    state=unconfirmed_state,
                ),),
                snapshot=journal.snapshot,
                snapshot_version=journal.snapshot_version,
            )
            with pytest.raises(SiteUnavailable, match="no confirmed post-deployment read-back"):
                deploy_module.rollback(unconfirmed_journal, operator=site)
            after_unconfirmed = deploy_module._validate_user_state_map(
                site.call(
                    extension_api_method(EXTENSION, "user_state"),
                    params={"users": users_json},
                ),
                expected_names,
                label=f"independent read-back after {unconfirmed_state} journal refusal",
            )
            assert after_unconfirmed == post_apply
            assert _non_company_rows(site, users_json, expected_names) == non_company_original

        result = deploy_module.rollback(persisted_journal, operator=site)
        assert result == [
            f"{deploy_module.APPLY_PERMISSIONS} -> {deploy_module.RESTORE_STATE}: "
            f"restored {len(original)} user(s)"
        ]
        after_client_rollback = deploy_module._validate_user_state_map(
            site.call(
                extension_api_method(EXTENSION, "user_state"),
                params={"users": users_json},
            ),
            expected_names,
            label="independent post-client-rollback read-back",
        )
        assert after_client_rollback == original
        assert _non_company_rows(site, users_json, expected_names) == non_company_original
        _record_live_acceptance_evidence("client_rollback", {"confirmed_journal_restored": after_client_rollback == original, "stale_journal_refused": after_stale == post_apply, "unconfirmed_journals_refused": True, "independent_readback_verified": after_client_rollback == original})
        assert journal_path.is_file()
        assert deploy_module.load_journal(journal_path).to_json() == journal.to_json()

        # An unconfirmed journal is a no-op only after the original Site state is independently present.
        no_op = deploy_module.rollback(
            deploy_module.Journal(
                site=journal.site,
                extension=journal.extension,
                extension_version=journal.extension_version,
                entries=(deploy_module.JournalEntry(
                    step=deploy_module.APPLY_PERMISSIONS,
                    method=confirmed_entry.method,
                    params=confirmed_entry.params,
                    state=deploy_module.ATTEMPTED,
                ),),
                snapshot=journal.snapshot,
                snapshot_version=journal.snapshot_version,
            ),
            operator=site,
        )
        assert len(no_op) == 1 and "original state is already present" in no_op[0]
        assert _non_company_rows(site, users_json, expected_names) == non_company_original
    finally:
        if mutation_started:
            _restore_original_from_known_test_states(
                site, original_users_json, original, known_test_states, non_company_original,
                test_name="test_live_client_rollback_uses_confirmed_journal_state_and_reads_back_site",
            )

@needs_site
@needs_integration_users
@needs_unregistered
@pytest.mark.live_authorization_probe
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
    for method in (
        "company_permissions", "isolation", "user_state",
        "non_company_permissions", "apply_permissions",
    ):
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
@pytest.mark.live_authorization_probe
def test_an_ordinary_authenticated_user_cannot_call_deployment_readbacks() -> None:
    unauthorized = HttpSiteOperator(
        SITE_URL,
        api_key=UNAUTHORIZED_KEY,
        api_secret=UNAUTHORIZED_SECRET,
    )
    for method in (
        "user_roles", "company_permissions", "isolation", "user_state",
        "non_company_permissions",
    ):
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
        unauthorized.call(extension_api_method(EXTENSION, "mariadb_runtime"), params={})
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

