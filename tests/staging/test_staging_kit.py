"""The staging kit against the contract it can actually keep.

The previous version of this file drove a FakeSite that answered "installed" and "isolated" to a
deployment that installed nothing and checked nothing. These tests hold the kit to what a Frappe 15
Site can really do: the app is provisioned by an operator, the kit verifies it, the permission
convergence is read back before it is called confirmed, and a rollback restores a captured snapshot.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Mapping

import pytest

from pydantic import SecretStr

from finance_platform.integrations.openbao.client import SecretRecord
from finance_platform.staging import config as config_module
from finance_platform.staging import deploy as deploy_module
from finance_platform.staging import evidence as evidence_module
from finance_platform.staging import preflight as preflight_module
from finance_platform.staging import verify as verify_module
from finance_platform.staging.config import StagingConfig
from finance_platform.staging.site import (
    SecretUnavailable,
    SiteFacts,
    SiteUnavailable,
    credential_for,
    parse_versions,
)

REPO = Path(__file__).resolve().parents[2]
EXTENSION = REPO / "deploy" / "site-extension" / "finance_platform_staging"
TEMPLATE = REPO / "deploy" / "staging" / "staging.example.json"


def raw_config() -> dict[str, Any]:
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def config() -> StagingConfig:
    return config_module.from_mapping(raw_config())


class FakeSite:
    """A test double for state convergence and hostile/malformed Site responses, never live evidence."""

    def __init__(
        self,
        *,
        installed: str | None = "0.6.0",
        frappe_version: str = "15.30.0",
        state: Mapping[str, Any] | None = None,
        fail_on: str | None = None,
        verify_mismatch: bool = False,
        gl_rows: list[dict] | None = None,
        docstatus: int = 1,
        count_offset: int = 0,
        precision_answer=None,
        voucher_type: str = "Purchase Invoice",
        voucher_name: str = "PI-0001",
        voucher_company: str = "Acme Trading LLC",
        voucher_exists: bool = True,
        count_values: list[int] | None = None,
        gl_read_limit: int | None = None,
        ignore_role_update: bool = False,
        extra_role_remains: bool = False,
        missing_role_remains: bool = False,
        ignore_company_update: bool = False,
        partial_user_update: bool = False,
        readback_fails: bool = False,
        malformed_apply_response: bool = False,
        malformed_restore_response: bool = False,
    ) -> None:
        self.installed = installed
        self.frappe_version = frappe_version
        self.state = {user: dict(value) for user, value in (state or {}).items()}
        self.fail_on = fail_on
        self.verify_mismatch = verify_mismatch
        self.gl_rows = list(gl_rows or [])
        self.docstatus = docstatus
        self.count_offset = count_offset
        self.precision_answer = precision_answer
        self.voucher_type = voucher_type
        self.voucher_name = voucher_name
        self.voucher_company = voucher_company
        self.voucher_exists = voucher_exists
        self.count_values = list(count_values or [])
        self.gl_read_limit = gl_read_limit
        self.ignore_role_update = ignore_role_update
        self.extra_role_remains = extra_role_remains
        self.missing_role_remains = missing_role_remains
        self.ignore_company_update = ignore_company_update
        self.partial_user_update = partial_user_update
        self.readback_fails = readback_fails
        self.malformed_apply_response = malformed_apply_response
        self.malformed_restore_response = malformed_restore_response
        self.apply_called = False
        self.restore_calls = 0
        self.restore_mutations: list[tuple[str, str]] = []
        self.count_calls = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def probe(self) -> SiteFacts:
        apps = {"frappe": self.frappe_version}
        if self.installed:
            apps["finance_platform_staging"] = self.installed
        return SiteFacts(
            site="https://staging.erp.example.test", frappe_version=self.frappe_version, app_versions=apps
        )

    def _user(self, name: str) -> dict[str, Any]:
        return self.state.setdefault(name, {"roles": [], "companies": []})

    def _permission_rows(self, name: str) -> list[dict[str, Any]]:
        state = self._user(name)
        if "company_permissions" in state:
            return sorted(
                (dict(row) for row in state["company_permissions"]),
                key=lambda row: str(row.get("name") or ""),
            )
        return [
            {
                "name": f"UP-{name}-{index}",
                "user": name,
                "allow": "Company",
                "for_value": company,
                "apply_to_all_doctypes": 1,
                "applicable_for": None,
                "is_default": 0,
                "hide_descendants": 1,
            }
            for index, company in enumerate(sorted(state.get("companies") or []))
        ]

    def _user_state(self, name: str) -> dict[str, Any]:
        state = self._user(name)
        return {
            "roles": sorted(state.get("roles") or []),
            "company_permissions": self._permission_rows(name),
        }

    def read(
        self,
        doctype: str,
        *,
        filters: list[list[Any]],
        fields: list[str],
        limit: int = 100,
        limit_start: int = 0,
        order_by: str | None = None,
    ) -> list[dict]:
        if doctype == "Company":
            return [{"name": "Acme Trading LLC"}, {"name": "Beta Logistics LLC"}]
        if doctype == "User":
            name = filters[0][2]
            return [{"name": name, "enabled": 1}]
        if doctype == self.voucher_type:
            requested = next(
                (item[2] for item in filters if item[0] == "name" and item[1] == "="),
                self.voucher_name,
            )
            if self.voucher_exists and requested == self.voucher_name:
                return [{
                    "name": self.voucher_name,
                    "company": self.voucher_company,
                    "docstatus": self.docstatus,
                }]
            return []
        if doctype == "GL Entry":
            selected = self.gl_rows[limit_start : limit_start + limit]
            if self.gl_read_limit is not None:
                selected = selected[: self.gl_read_limit]
            return [
                {
                    **dict(row),
                    "name": str(row.get("name") or f"GLE-TEST-{limit_start + index + 1:04d}"),
                    "voucher_type": row.get("voucher_type", self.voucher_type),
                    "voucher_no": row.get("voucher_no", self.voucher_name),
                    "company": row.get("company", self.voucher_company),
                    "is_cancelled": row.get("is_cancelled", 0),
                }
                for index, row in enumerate(selected)
            ]
        return []

    def count(self, doctype: str, *, filters: list[list[Any]]) -> int:
        if doctype != "GL Entry":
            return 0
        self.count_calls += 1
        if self.count_values:
            return self.count_values.pop(0)
        return len(self.gl_rows) + self.count_offset

    def call(self, method: str, *, params: Mapping[str, Any] | None = None) -> Any:
        if self.fail_on and method.endswith(self.fail_on):
            raise SiteUnavailable(f"{method} answered 500")
        self.calls.append((method, dict(params or {})))
        name = method.rsplit(".", 1)[-1]
        params = dict(params or {})
        if self.readback_fails and self.apply_called and name == "user_state":
            raise SiteUnavailable("read-back transport failed after mutation")
        if method == "finance_platform.api.get_company_gl_precision":
            if self.precision_answer is not None:
                return self.precision_answer(params)
            from tests.fakes import precision_message

            return precision_message(
                str(params.get("company")), str(params.get("currency")), str(params.get("field"))
            )
        if name == "version":
            return {"app": "finance_platform_staging", "version": self.installed or ""}
        if name == "user_roles":
            return list(self._user(str(params.get("user"))).get("roles") or [])
        if name == "company_permissions":
            users = json.loads(params.get("users") or "[]")
            return {entry["user"]: self._permission_rows(entry["user"]) for entry in users}
        if name == "non_company_permissions":
            users = json.loads(params.get("users") or "[]")
            return {entry["user"]: [] for entry in users}
        if name == "mariadb_runtime":
            return {
                "db_type": "mariadb",
                "server_version": "10.11.8-MariaDB",
                "transaction_isolation": "REPEATABLE-READ",
                "table_engines": {
                    "tabUser": "INNODB",
                    "tabHas Role": "INNODB",
                    "tabUser Permission": "INNODB",
                },
                "user_permission_index": {
                    "index_name": "user",
                    "index_type": "BTREE",
                    "columns": ["user"],
                },
            }
        if name == "user_state":
            users = json.loads(params.get("users") or "[]")
            return {entry["user"]: self._user_state(entry["user"]) for entry in users}
        if name == "isolation":
            users = json.loads(params.get("users") or "[]")
            per_user = {}
            for entry in users:
                user = entry["user"]
                actual = self._permission_rows(user)
                if self.verify_mismatch and actual:
                    actual = actual[:-1]
                expected = [
                    {
                        "user": user,
                        "allow": "Company",
                        "for_value": company,
                        "apply_to_all_doctypes": 1,
                        "applicable_for": None,
                        "is_default": 0,
                        "hide_descendants": 1,
                    }
                    for company in sorted(entry["companies"])
                ]
                expected_values = {row["for_value"] for row in expected}
                actual_values = [str(row.get("for_value") or "") for row in actual]
                missing = sorted(expected_values - set(actual_values))
                unexpected = sorted(set(actual_values) - expected_values)
                duplicates = sorted(value for value in set(actual_values) if actual_values.count(value) > 1)
                invalid = []
                for row in actual:
                    if (
                        row.get("apply_to_all_doctypes") not in (1, True)
                        or row.get("applicable_for") not in (None, "")
                        or row.get("is_default") not in (0, False)
                        or row.get("hide_descendants") not in (1, True)
                    ):
                        invalid.append(str(row.get("for_value")))
                ok = not (missing or unexpected or duplicates or invalid) and len(actual) == len(expected)
                per_user[user] = {
                    "ok": ok,
                    "expected": expected,
                    "actual": actual,
                    "missing": missing,
                    "unexpected": unexpected,
                    "duplicates": duplicates,
                    "invalid": invalid,
                }
            return {
                "isolated": bool(per_user) and all(row["ok"] for row in per_user.values()),
                "per_user": per_user,
            }
        if name == "apply_permissions":
            entries = json.loads(params.get("users") or "[]")
            for index, entry in enumerate(entries):
                if self.partial_user_update and index == len(entries) - 1:
                    continue
                current = self._user(entry["user"])
                roles = sorted(current.get("roles") or []) if self.ignore_role_update else sorted(entry["roles"])
                if self.extra_role_remains:
                    roles = sorted(set(roles) | {"Stock User"})
                if self.missing_role_remains and roles:
                    roles = roles[:-1]
                previous_rows = self._permission_rows(entry["user"])
                if self.ignore_company_update:
                    permission_rows = previous_rows
                else:
                    by_company = {}
                    for row in previous_rows:
                        by_company.setdefault(str(row.get("for_value") or ""), []).append(dict(row))
                    permission_rows = []
                    for index, company in enumerate(sorted(entry["companies"])):
                        existing = by_company.get(company, [])
                        if existing:
                            row = existing.pop(0)
                            row.update({
                                "user": entry["user"],
                                "allow": "Company",
                                "for_value": company,
                                "apply_to_all_doctypes": 1,
                                "applicable_for": None,
                                "is_default": 0,
                                "hide_descendants": 1,
                            })
                        else:
                            row = {
                                "name": f"UP-{entry['user']}-{index}",
                                "user": entry["user"],
                                "allow": "Company",
                                "for_value": company,
                                "apply_to_all_doctypes": 1,
                                "applicable_for": None,
                                "is_default": 0,
                                "hide_descendants": 1,
                            }
                        permission_rows.append(row)
                self.state[entry["user"]] = {
                    "roles": roles,
                    "company_permissions": permission_rows,
                    "companies": sorted(row["for_value"] for row in permission_rows),
                }
            self.apply_called = True
            response = {
                "applied": [entry["user"] for entry in entries],
                "state": {entry["user"]: self._user_state(entry["user"]) for entry in entries},
            }
            return {"applied": response["applied"]} if self.malformed_apply_response else response
        if name == "restore_state":
            self.restore_calls += 1
            desired = json.loads(params.get("state") or "{}")
            expected_current = json.loads(params.get("expected_current") or "{}")
            if not expected_current or set(expected_current) != set(desired):
                raise SiteUnavailable("restore_state answered 409: rollback conflict; expected_current is incomplete")
            actual = {
                user: self._user_state(user)
                for user in expected_current
            }
            if actual != expected_current:
                raise SiteUnavailable(
                    "restore_state answered 409: rollback conflict; current roles or Company permission rows drifted"
                )
            for user, snapshot in desired.items():
                old_state = self._user_state(user)
                permissions = [dict(row) for row in snapshot.get("company_permissions") or []]
                wanted = {
                    "roles": sorted(snapshot.get("roles") or []),
                    "company_permissions": sorted(permissions, key=lambda row: row["name"]),
                }
                if old_state["roles"] != wanted["roles"]:
                    self.restore_mutations.append((user, "roles"))
                if old_state["company_permissions"] != wanted["company_permissions"]:
                    self.restore_mutations.append((user, "company_permissions"))
                if old_state != wanted:
                    self.state[user] = {
                        **wanted,
                        "companies": sorted({row["for_value"] for row in permissions}),
                    }
            restored = {
                user: self._user_state(user)
                for user in desired
            }
            return (
                {"restored": list(restored)}
                if self.malformed_restore_response
                else {"restored": restored}
            )
        return {"ok": True}


def converged_state() -> dict[str, Any]:
    return {
        "finplat-agency@staging.example.test": {
            "roles": ["Accounts User", "Sales User"],
            "companies": ["Acme Trading LLC", "Beta Logistics LLC"],
        },
        "finplat-customer@staging.example.test": {
            "roles": ["Accounts User"],
            "companies": ["Acme Trading LLC", "Beta Logistics LLC"],
        },
    }


ENVIRON = {"FINPLAT_STAGING_AGENCY_SECRET": "x"}


class FakeSecretReader:
    """An OpenBao reader with one record, shaped like the platform client's `read_kv`."""

    def __init__(self, **values):
        self._values = values
        self.paths = []

    def read_kv(self, path):
        self.paths.append(path)
        return SecretRecord(
            path=path, version=1, values={k: SecretStr(v) for k, v in self._values.items()}
        )


def secrets(**values):
    return FakeSecretReader(**values)


# -- the configuration refuses what it must -----------------------------
def test_the_shipped_template_is_valid():
    loaded = config()
    assert loaded.extension.name == "finance_platform_staging"
    assert loaded.extension.version == "0.6.0"
    assert loaded.deployment_authority.secret_ref.startswith("openbao:")


def test_the_extension_configuration_requires_the_exact_api_contract():
    raw = raw_config()
    raw["extension"]["methods"] = [
        method for method in raw["extension"]["methods"]
        if not method.endswith(".isolation")
    ]
    with pytest.raises(config_module.StagingConfigError, match="method contract is incompatible"):
        config_module.from_mapping(raw)

    raw = raw_config()
    raw["extension"]["methods"] = [
        method.replace(".company_permissions", ".company_isolation")
        for method in raw["extension"]["methods"]
    ]
    with pytest.raises(config_module.StagingConfigError, match="method contract is incompatible"):
        config_module.from_mapping(raw)


def test_a_literal_secret_in_the_configuration_is_refused():
    raw = raw_config()
    raw["users"][0]["password"] = "hunter2"
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)


def test_a_privileged_role_in_the_configuration_is_refused():
    for role in ("System Manager", "Administrator"):
        raw = raw_config()
        raw["users"][0]["roles"] = [role]
        with pytest.raises(config_module.StagingConfigError):
            config_module.from_mapping(raw)


def test_a_plain_http_site_is_refused_unless_it_is_loopback():
    raw = raw_config()
    raw["site_url"] = "http://staging.example.test"
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)
    raw["site_url"] = "http://localhost:8000"
    assert config_module.from_mapping(raw).site_url == "http://localhost:8000"


def test_a_gate_this_kit_cannot_verify_is_refused_in_the_configuration():
    raw = raw_config()
    raw["gates"] = ["A18", "A12"]
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)


def test_a_secret_reference_must_be_a_reference():
    raw = raw_config()
    raw["users"][0]["secret_ref"] = "hunter2"
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)


def test_the_deployment_authority_is_required_and_must_be_a_reference():
    raw = raw_config()
    del raw["deployment_authority"]
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)
    raw = raw_config()
    raw["deployment_authority"] = {"secret_ref": "hunter2", "api_secret_ref": "env:X"}
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)


def test_a_secret_reference_that_is_not_injected_is_a_refusal():
    with pytest.raises(SecretUnavailable):
        credential_for("env:FINPLAT_STAGING_AGENCY_SECRET", environ={})
    assert credential_for("env:X", environ={"X": "value"}) == "value"
    # A path-derived variable is not a secret path: it is a name nothing declared, so it is never read.
    with pytest.raises(SecretUnavailable):
        credential_for(
            "openbao:secret/finplat/staging/customer",
            environ={"SECRET_FINPLAT_STAGING_CUSTOMER": "y"},
        )


def test_an_openbao_reference_is_read_through_the_platform_client():
    reader = secrets(password="s3cret")
    assert (
        credential_for(
            "openbao:secret/finplat/staging/customer#password", environ={}, openbao=reader
        )
        == "s3cret"
    )
    assert reader.paths == ["secret/finplat/staging/customer"]


def test_an_openbao_reference_without_a_field_or_a_record_is_a_refusal():
    reader = secrets(password="s3cret")
    with pytest.raises(SecretUnavailable):
        credential_for("openbao:secret/finplat/staging/customer", environ={}, openbao=reader)
    with pytest.raises(SecretUnavailable):
        credential_for(
            "openbao:secret/finplat/staging/customer#api_secret", environ={}, openbao=reader
        )


def test_an_openbao_read_failure_is_a_refusal_and_not_a_value():
    class Broken:
        def read_kv(self, path):
            raise RuntimeError("connection refused")

    with pytest.raises(SecretUnavailable):
        credential_for("openbao:secret/x#password", environ={}, openbao=Broken())


# -- Frappe 15 version discovery ---------------------------------------
def test_versions_are_read_from_the_shapes_frappe_sends():
    legacy = parse_versions({"frappe": "15.30.0", "erpnext": "15.29.1"}, site="s")
    assert legacy.frappe_version == "15.30.0"
    assert legacy.version_of("erpnext") == "15.29.1"

    metadata = parse_versions(
        {"frappe": {"title": "Frappe", "version": "15.30.0"},
         "erpnext": {"title": "ERPNext", "version": "15.29.1"}},
        site="s",
    )
    assert metadata.frappe_version == "15.30.0"

    objects = parse_versions(
        [
            {"name": "frappe", "title": "Frappe", "version": "15.30.0"},
            {"app": "erpnext", "title": "ERPNext", "version": "15.29.1"},
            {"app_name": "finance_platform_staging", "version": "0.3.0"},
        ],
        site="s",
    )
    assert objects.frappe_version == "15.30.0"
    assert objects.version_of("finance_platform_staging") == "0.3.0"


@pytest.mark.parametrize(
    "payload",
    [
        "15.30.0",
        None,
        42,
        {"frappe": {"title": "Frappe"}},
        {"frappe": 15},
        [{"version": "1.0.0"}],
        [{"name": "frappe"}],
        ["frappe"],
        {"erpnext": "15.29.1"},
    ],
)
def test_a_version_report_this_kit_cannot_read_is_refused(payload):
    with pytest.raises(SiteUnavailable):
        parse_versions(payload, site="s")


# -- preflight reads, with arguments the methods take ------------------
def test_preflight_without_credentials_fails_and_never_changes_the_site():
    fake = FakeSite(state=converged_state())
    report = preflight_module.run_preflight(config(), operator=fake, environ={})
    assert not report.ok
    assert any(check.name.startswith("credential:") and not check.ok for check in report.checks)
    assert not [call for call in fake.calls if call[0].endswith(("apply_permissions", "restore_state"))]


def test_preflight_with_no_site_operator_is_not_ok():
    report = preflight_module.run_preflight(
        config(), operator=None, environ=ENVIRON, openbao=secrets(password="y")
    )
    assert not report.ok
    assert any(check.name == "site:reachable" and not check.ok for check in report.checks)


def test_preflight_sends_only_arguments_the_methods_take():
    fake = FakeSite(state=converged_state())
    report = preflight_module.run_preflight(
        config(), operator=fake, environ=ENVIRON, openbao=secrets(password="y")
    )
    assert report.ok, report.failures
    sent = {method.rsplit(".", 1)[-1]: params for method, params in fake.calls}
    assert sent["version"] == {}
    assert all(method.startswith("finance_platform_staging.api.") for method, _ in fake.calls)
    assert set(sent["user_roles"]) == {"user"}
    assert set(sent["company_permissions"]) == {"users"}
    assert set(sent["isolation"]) == {"users"}
    assert set(sent["user_state"]) == {"users"}
    assert set(sent["non_company_permissions"]) == {"users"}
    assert sent["mariadb_runtime"] == {}
    supplied = json.loads(sent["isolation"]["users"])
    assert supplied == deploy_module.users_argument(config())
    assert all(isinstance(user, dict) and {"user", "roles", "companies"} <= set(user) for user in supplied)
    assert "probe" not in json.dumps(fake.calls)


def test_a18_uses_only_the_fully_qualified_extension_contract():
    fake = FakeSite(state=converged_state())
    result = verify_module.verify("A18", config(), operator=fake)
    assert result.status == verify_module.BLOCKED
    assert result.origin == "test-double"
    assert all(check.ok for check in result.checks)
    methods = [method for method, _ in fake.calls]
    assert methods.count("finance_platform_staging.api.user_roles") == len(config().users)
    assert "finance_platform_staging.api.company_permissions" in methods
    assert "finance_platform_staging.api.isolation" in methods
    assert "finance_platform_staging.api.user_state" in methods
    assert not any("company_isolation" in method for method in methods)
    users_payload = next(params["users"] for method, params in fake.calls if method.endswith(".api.isolation"))
    assert json.loads(users_payload) == deploy_module.users_argument(config())


def test_a18_rejects_unexpected_privileged_roles():
    state = converged_state()
    user = next(iter(state))
    state[user]["roles"] = [*state[user]["roles"], "System Manager"]
    fake = FakeSite(state=state)
    result = verify_module.verify("A18", config(), operator=fake)
    role_check = next(check for check in result.checks if check.name == f"roles:{user}")
    assert not role_check.ok
    assert result.status == verify_module.BLOCKED


def test_a18_rejects_inconsistent_isolation_and_company_permission_endpoints():
    class ContradictoryIsolation(FakeSite):
        def call(self, method, *, params=None):
            if method.endswith(".api.isolation"):
                users = json.loads((params or {})["users"])
                per_user = {}
                for entry in users:
                    per_user[entry["user"]] = {
                        "ok": True,
                        "expected": [],
                        "actual": [],
                        "missing": [],
                        "unexpected": [],
                        "duplicates": [],
                        "invalid": [],
                    }
                self.calls.append((method, dict(params or {})))
                return {"isolated": True, "per_user": per_user}
            return super().call(method, params=params)

    result = verify_module.verify(
        "A18", config(), operator=ContradictoryIsolation(state=converged_state())
    )
    assert result.status == verify_module.BLOCKED
    assert "unexpected expected Company set" in result.reason


def test_preflight_reports_a_method_that_answers_with_the_wrong_shape():
    class WrongShape(FakeSite):
        def call(self, method, *, params=None):  # type: ignore[no-untyped-def]
            if method.endswith("isolation"):
                self.calls.append((method, dict(params or {})))
                return {"ok": True}
            return super().call(method, params=params)

    report = preflight_module.run_preflight(
        config(), operator=WrongShape(state=converged_state()), environ=ENVIRON,
        openbao=secrets(password="y"),
    )
    assert not report.ok
    assert any(check.name.endswith("isolation") and not check.ok for check in report.checks)


def test_preflight_reports_a_missing_extension():
    report = preflight_module.run_preflight(
        config(), operator=FakeSite(installed=None, state=converged_state()), environ=ENVIRON,
        openbao=secrets(password="y"),
    )
    assert not report.ok
    assert "extension:installed" in {check.name for check in report.failures}


def test_preflight_reports_a_wrong_frappe_major():
    report = preflight_module.run_preflight(
        config(), operator=FakeSite(frappe_version="14.9.0", state=converged_state()), environ=ENVIRON,
        openbao=secrets(password="y"),
    )
    assert not report.ok
    assert "site:frappe_major" in {check.name for check in report.failures}


# -- deploy: no installation, verified convergence ---------------------
def test_a_dry_run_plans_without_touching_the_site_or_writing_a_journal(tmp_path):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(
        config(), operator=fake, journal_path=tmp_path / "journal.json", dry_run=True
    )
    assert [entry.step for entry in journal.entries] == ["apply_permissions"]
    assert journal.entries[0].state == deploy_module.ATTEMPTED
    assert fake.calls == []
    assert not (tmp_path / "journal.json").exists()


def test_deploy_refuses_when_the_app_is_not_installed_and_names_the_operator_steps():
    with pytest.raises(deploy_module.ProvisioningRequired) as raised:
        deploy_module.deploy(config(), operator=FakeSite(installed=None, state={}))
    assert any("bench get-app" in command for command in raised.value.commands)
    assert any("install-app" in command for command in raised.value.commands)


def test_deploy_refuses_when_the_installed_version_is_not_the_pinned_one():
    with pytest.raises(deploy_module.ProvisioningRequired):
        deploy_module.deploy(config(), operator=FakeSite(installed="0.1.0", state={}))


def test_deploy_without_a_site_refuses():
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=None)


def test_deploy_captures_the_previous_state_before_it_changes_anything(tmp_path):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake, journal_path=tmp_path / "journal.json")
    assert set(journal.snapshot) == set(converged_state())
    assert journal.snapshot["finplat-agency@staging.example.test"] == {
        "roles": [], "company_permissions": []
    }
    assert journal.snapshot_version == 2
    written = json.loads((tmp_path / "journal.json").read_text())
    assert written["snapshot"] == journal.snapshot
    assert written["snapshot_version"] == 2
    assert written["extension_version"] == "0.6.0"


def test_a_step_is_journalled_before_it_is_sent_and_confirmed_after(tmp_path):
    fake = FakeSite(state={})
    journal_path = tmp_path / "journal.json"
    journal = deploy_module.deploy(config(), operator=fake, journal_path=journal_path)
    entry = journal.entries[0]
    assert entry.state == deploy_module.CONFIRMED
    assert entry.verified_by == "user_state + isolation read-back"
    assert fake.state["finplat-agency@staging.example.test"]["companies"] == [
        "Acme Trading LLC",
        "Beta Logistics LLC",
    ]
    user = "finplat-agency@staging.example.test"
    assert set(entry.readback) == set(journal.snapshot)
    assert entry.changes[user]["roles"]["added"] == ["Accounts User", "Sales User"]
    assert len(entry.changes[user]["company_permissions"]["created"]) == 2
    written = json.loads(journal_path.read_text(encoding="utf-8"))
    assert written["entries"][0]["readback"] == entry.readback
    assert written["entries"][0]["changes"] == entry.changes
    loaded = deploy_module.load_journal(journal_path)
    assert loaded.entries[0].readback == entry.readback
    assert loaded.entries[0].changes == entry.changes


@pytest.mark.parametrize(
    "mismatch",
    [
        {"ignore_role_update": True},
        {"extra_role_remains": True},
        {"missing_role_remains": True},
        {"ignore_company_update": True},
        {"partial_user_update": True},
        {"malformed_apply_response": True},
    ],
)
def test_deploy_never_confirms_silent_or_partial_permission_convergence(tmp_path, mismatch):
    fake = FakeSite(state={}, **mismatch)
    journal_path = tmp_path / "journal.json"
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=fake, journal_path=journal_path)
    written = json.loads(journal_path.read_text())
    assert written["entries"][0]["state"] == deploy_module.FAILED


def test_deploy_refuses_an_unrestorable_baseline_role_before_mutation(tmp_path):
    user = "finplat-agency@staging.example.test"
    fake = FakeSite(
        state={user: {"roles": ["System Manager"], "companies": []}}
    )
    journal_path = tmp_path / "journal.json"
    with pytest.raises(SiteUnavailable, match="outside the restorable extension allowlist"):
        deploy_module.deploy(config(), operator=fake, journal_path=journal_path)
    assert not fake.apply_called
    assert not journal_path.exists()


def test_deploy_keeps_contradictory_isolation_readback_uncertain(tmp_path):
    fake = FakeSite(state={}, verify_mismatch=True)
    journal_path = tmp_path / "journal.json"
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=fake, journal_path=journal_path)
    written = json.loads(journal_path.read_text())
    assert written["entries"][0]["state"] == deploy_module.UNCERTAIN


def test_deploy_keeps_readback_failure_uncertain_after_remote_mutation(tmp_path):
    fake = FakeSite(state={}, readback_fails=True)
    journal_path = tmp_path / "journal.json"
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=fake, journal_path=journal_path)
    written = json.loads(journal_path.read_text())
    assert written["entries"][0]["state"] == deploy_module.UNCERTAIN


def test_an_ambiguous_failure_is_recorded_as_uncertain(tmp_path):
    fake = FakeSite(state={}, fail_on="apply_permissions")
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=fake, journal_path=tmp_path / "journal.json")
    written = json.loads((tmp_path / "journal.json").read_text())
    assert written["entries"][0]["state"] == deploy_module.UNCERTAIN


# -- rollback restores the snapshot, and refuses what it cannot --------
def test_rollback_restores_the_captured_state_with_the_confirmed_post_state(tmp_path):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake, journal_path=tmp_path / "journal.json")
    confirmed_readback = journal.entries[-1].readback

    undone = deploy_module.rollback(journal, operator=fake)

    assert undone
    restore_call = next(
        params for method, params in fake.calls if method.endswith(".api.restore_state")
    )
    assert json.loads(restore_call["expected_current"]) == confirmed_readback
    assert json.loads(restore_call["state"]) == journal.snapshot
    for user, original in journal.snapshot.items():
        assert fake._user_state(user) == original
    assert fake.restore_mutations



@pytest.mark.parametrize(
    "drift",
    ["role", "permission_attribute", "permission_added", "permission_removed", "permission_identity"],
)
def test_rollback_refuses_site_drift_before_mutating_any_target(tmp_path, drift):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    user = "finplat-agency@staging.example.test"
    rows = fake.state[user]["company_permissions"]

    if drift == "role":
        fake.state[user]["roles"].append("Accounts Manager")
    elif drift == "permission_attribute":
        rows[0]["hide_descendants"] = 0
    elif drift == "permission_added":
        rows.append({**rows[0], "name": "UP-NEW-UNEXPECTED", "for_value": "Another Company"})
    elif drift == "permission_removed":
        rows.pop()
    elif drift == "permission_identity":
        rows[0]["name"] = "UP-RENAMED-AFTER-DEPLOYMENT"

    before = {name: fake._user_state(name) for name in journal.snapshot}
    with pytest.raises(SiteUnavailable, match="rollback conflict"):
        deploy_module.rollback(journal, operator=fake)

    assert fake.restore_calls == 1
    assert fake.restore_mutations == []
    assert {name: fake._user_state(name) for name in journal.snapshot} == before


def test_drift_in_one_user_prevents_rollback_mutations_for_every_user(tmp_path):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    second_user = "finplat-customer@staging.example.test"
    fake.state[second_user]["roles"].append("Accounts Manager")
    before = {name: fake._user_state(name) for name in journal.snapshot}

    with pytest.raises(SiteUnavailable, match="rollback conflict"):
        deploy_module.rollback(journal, operator=fake)

    assert fake.restore_mutations == []
    assert {name: fake._user_state(name) for name in journal.snapshot} == before


def test_rollback_rejects_malformed_confirmed_expected_current_before_site_call(tmp_path):
    from dataclasses import replace

    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    bad_readback = {
        user: dict(state)
        for user, state in journal.entries[-1].readback.items()
    }
    bad_readback["finplat-agency@staging.example.test"] = {"roles": ["Accounts User"]}
    bad_entry = replace(journal.entries[-1], readback=bad_readback)
    bad_journal = replace(journal, entries=(bad_entry,))

    with pytest.raises(ValueError, match="missing roles or Company permission rows"):
        deploy_module.rollback(bad_journal, operator=fake)

    assert fake.restore_calls == 0
    assert fake.restore_mutations == []


def test_rollback_rejects_malformed_original_snapshot_before_site_call(tmp_path):
    from dataclasses import replace

    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    bad_snapshot = {
        user: dict(state)
        for user, state in journal.snapshot.items()
    }
    bad_snapshot["finplat-agency@staging.example.test"] = {
        "roles": [],
        "company_permissions": [{"name": "missing-fields"}],
    }
    bad_journal = replace(journal, snapshot=bad_snapshot)

    with pytest.raises(ValueError, match="incomplete permission record"):
        deploy_module.rollback(bad_journal, operator=fake)

    assert fake.restore_calls == 0
    assert fake.restore_mutations == []


def test_uncertain_journal_accepts_original_state_without_destructive_restore(tmp_path):
    from dataclasses import replace

    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    for user, snapshot in journal.snapshot.items():
        permissions = [dict(row) for row in snapshot["company_permissions"]]
        fake.state[user] = {
            "roles": list(snapshot["roles"]),
            "company_permissions": permissions,
            "companies": sorted({row["for_value"] for row in permissions}),
        }
    entry = replace(journal.entries[-1], state=deploy_module.UNCERTAIN, readback={})
    uncertain = replace(journal, entries=(entry,))
    before = {user: fake._user_state(user) for user in journal.snapshot}

    result = deploy_module.rollback(uncertain, operator=fake)

    assert any("original state is already present" in item for item in result)
    assert fake.restore_calls == 0
    assert fake.restore_mutations == []
    assert {user: fake._user_state(user) for user in journal.snapshot} == before


@pytest.mark.parametrize("state", [deploy_module.ATTEMPTED, deploy_module.UNCERTAIN, deploy_module.FAILED])
def test_unconfirmed_journal_never_blindly_restores_a_changed_site(tmp_path, state):
    from dataclasses import replace

    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    entry = replace(journal.entries[-1], state=state, readback={})
    unconfirmed = replace(journal, entries=(entry,))
    before = {user: fake._user_state(user) for user in journal.snapshot}

    with pytest.raises(SiteUnavailable, match="no confirmed post-deployment read-back"):
        deploy_module.rollback(unconfirmed, operator=fake)

    assert fake.restore_calls == 0
    assert fake.restore_mutations == []
    assert {user: fake._user_state(user) for user in journal.snapshot} == before


def test_site_compare_and_swap_conflict_is_returned_as_rollback_failure(tmp_path):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    user = "finplat-agency@staging.example.test"
    fake.state[user]["roles"].append("Accounts Manager")

    with pytest.raises(SiteUnavailable, match="restore_state answered 409.*rollback conflict"):
        deploy_module.rollback(journal, operator=fake)

    assert fake.restore_mutations == []
    assert "Accounts Manager" in fake._user_state(user)["roles"]


def test_rollback_rejects_a_malformed_restore_envelope(tmp_path):
    fake = FakeSite(state={}, malformed_restore_response=True)
    journal = deploy_module.deploy(config(), operator=fake)
    with pytest.raises(SiteUnavailable, match="malformed rollback response"):
        deploy_module.rollback(journal, operator=fake)


def test_rollback_round_trips_every_company_permission_attribute(tmp_path):
    user = "finplat-agency@staging.example.test"
    permission = {
        "name": "UP-legacy-identity",
        "user": user,
        "allow": "Company",
        "for_value": "Acme Trading LLC",
        "apply_to_all_doctypes": 0,
        "applicable_for": "Sales Invoice",
        "is_default": 1,
        "hide_descendants": 0,
    }
    fake = FakeSite(
        state={
            user: {"roles": ["Accounts User"], "company_permissions": [permission]},
            "finplat-customer@staging.example.test": {"roles": [], "companies": []},
        }
    )
    journal = deploy_module.deploy(config(), operator=fake)
    captured = journal.snapshot[user]["company_permissions"]
    assert captured == [permission]
    changes = journal.entries[0].changes[user]["company_permissions"]
    assert changes["changed"] == [{
        "before": permission,
        "after": {
            **permission,
            "apply_to_all_doctypes": 1,
            "applicable_for": None,
            "is_default": 0,
            "hide_descendants": 1,
        },
    }]
    assert len(changes["created"]) == 1
    assert changes["created"][0]["for_value"] == "Beta Logistics LLC"
    assert changes["removed"] == []
    deploy_module.rollback(journal, operator=fake)
    assert fake._user_state(user) == {
        "roles": ["Accounts User"],
        "company_permissions": [permission],
    }




def test_rollback_dry_run_sends_nothing():
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    fake.calls.clear()
    undone = deploy_module.rollback(journal, operator=fake, dry_run=True)
    assert fake.calls == []
    assert all("not sent" in step for step in undone)


def test_rollback_without_a_site_refuses():
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    with pytest.raises(SiteUnavailable):
        deploy_module.rollback(journal, operator=None)


def test_rollback_refuses_a_journal_from_another_site():
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake)
    other = deploy_module.Journal(
        site="https://another.example.test",
        extension=journal.extension,
        extension_version=journal.extension_version,
        entries=journal.entries,
        snapshot=journal.snapshot,
    )
    with pytest.raises(SiteUnavailable):
        deploy_module.rollback(other, operator=fake)


def test_rollback_refuses_a_journal_with_no_snapshot():
    with pytest.raises(ValueError):
        deploy_module.rollback(
            deploy_module.Journal(
                site="https://staging.erp.example.test",
                extension="finance_platform_staging",
                extension_version="0.3.0",
                entries=(),
                snapshot={},
            ),
            operator=FakeSite(state={}),
        )


def test_a_journal_naming_a_step_this_kit_cannot_undo_is_refused():
    with pytest.raises(ValueError):
        deploy_module.rollback(
            deploy_module.Journal(
                site="https://staging.erp.example.test",
                extension="finance_platform_staging",
                extension_version="0.3.0",
                entries=(
                    deploy_module.JournalEntry(
                        step="install", method="x.install", params={}, state="confirmed"
                    ),
                ),
                snapshot={"u": {"roles": [], "companies": []}},
            ),
            operator=FakeSite(state={}),
        )


def test_a_malformed_journal_file_is_refused(tmp_path):
    path = tmp_path / "journal.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        deploy_module.load_journal(path)
    path.write_text(json.dumps({"site": "", "entries": []}), encoding="utf-8")
    with pytest.raises(ValueError):
        deploy_module.load_journal(path)


def test_a_journal_round_trips_through_a_file(tmp_path):
    fake = FakeSite(state={})
    journal = deploy_module.deploy(config(), operator=fake, journal_path=tmp_path / "journal.json")
    restored = deploy_module.load_journal(tmp_path / "journal.json")
    assert restored.site == journal.site
    assert restored.snapshot == journal.snapshot
    assert restored.entries[0].state == deploy_module.CONFIRMED


# -- verify and evidence: no Site, no pass -----------------------------
@pytest.mark.parametrize("gate", ["A18", "C10", "C11", "C12"])
def test_a_gate_is_blocked_when_no_site_is_available(gate: str):
    result = verify_module.verify(gate, config(), operator=None)
    assert result.status == verify_module.BLOCKED
    assert not result.closed


@pytest.mark.parametrize("gate", ["A12", "A13", "A19"])
def test_a_non_site_gate_is_refused_rather_than_guessed(gate: str):
    result = verify_module.verify(gate, config(), operator=FakeSite(state={}))
    assert result.status == verify_module.IMPLEMENTED_NOT_VERIFIED
    assert "not a Site verification" in result.reason


def test_evidence_writes_a_report_per_gate_and_a_summary(tmp_path):
    results = verify_module.verify_all(config(), operator=None)
    report = evidence_module.build(config(), results)
    directory = evidence_module.write(report, tmp_path)
    assert (directory / "A18.json").is_file()
    summary = (directory / "summary.md").read_text()
    assert "BLOCKED" in summary
    assert report.closed == ()
    assert set(report.outstanding) == {"A18", "C10", "C11", "C12"}


# -- the extension is a package, not a promise -------------------------
def _declared_methods() -> set[str]:
    tree = ast.parse((EXTENSION / "api.py").read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "whitelist"
            for decorator in node.decorator_list
        )
    }


def test_the_extension_api_parameters_match_the_declared_contract():
    from finance_platform.staging.config import EXTENSION_API_CONTRACT, extension_api_method

    tree = ast.parse((EXTENSION / "api.py").read_text(encoding="utf-8"))
    signatures = {
        node.name: [argument.arg for argument in node.args.args]
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }
    for method_name, contract in EXTENSION_API_CONTRACT.items():
        assert signatures[method_name] == list(contract.arguments)
        assert extension_api_method("finance_platform_staging", method_name) == (
            f"finance_platform_staging.api.{method_name}"
        )
    assert {
        name for name, contract in EXTENSION_API_CONTRACT.items() if contract.mutating
    } == {"apply_permissions", "restore_state"}
    assert EXTENSION_API_CONTRACT["version"].authorization == "authenticated non-Guest user"
    assert all(
        contract.response and contract.authorization
        for contract in EXTENSION_API_CONTRACT.values()
    )

    from finance_platform.staging.config import ASSIGNABLE_ROLES

    api_tree = ast.parse((EXTENSION / "api.py").read_text(encoding="utf-8"))
    api_roles_node = next(
        node.value for node in api_tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "ASSIGNABLE_ROLES" for target in node.targets)
    )
    assert isinstance(api_roles_node, ast.Call)
    assert frozenset(ast.literal_eval(api_roles_node.args[0])) == ASSIGNABLE_ROLES


def test_configuration_rejects_duplicate_roles():
    raw = raw_config()
    raw["users"][0]["roles"] = ["Accounts User", "Accounts User"]
    with pytest.raises(config_module.StagingConfigError, match="duplicate roles"):
        config_module.from_mapping(raw)


def test_configuration_rejects_roles_the_site_extension_cannot_assign():
    raw = raw_config()
    raw["users"][0]["roles"] = ["Stock Manager"]
    with pytest.raises(config_module.StagingConfigError, match="outside the extension allowlist"):
        config_module.from_mapping(raw)

 

def test_posting_configuration_must_match_a_configured_company_and_currency():
    raw = raw_config()
    raw["posting"] = {
        "company": "Unconfigured Company",
        "currency": "USD",
        "voucher_type": "Purchase Invoice",
        "voucher_no": "PI-0001",
    }
    with pytest.raises(config_module.StagingConfigError, match="not in the configured Company set"):
        config_module.from_mapping(raw)

    raw["posting"]["company"] = "Acme Trading LLC"
    raw["posting"]["currency"] = "EUR"
    with pytest.raises(config_module.StagingConfigError, match="does not match"):
        config_module.from_mapping(raw)


def test_the_extension_name_is_not_configurable_to_an_arbitrary_app():
    raw = raw_config()
    raw["extension"]["name"] = "another_app"
    raw["extension"]["methods"] = [
        method.replace("finance_platform_staging", "another_app")
        for method in raw["extension"]["methods"]
    ]
    with pytest.raises(config_module.StagingConfigError, match="must be finance_platform_staging"):
        config_module.from_mapping(raw)


def test_frappe15_restore_preserves_original_user_permission_names_behaviorally(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    assert result == {"restored": original}
    assert state == original
    user = "finplat-agency@staging.example.test"
    assert [row["name"] for row in state[user]["company_permissions"]] == [
        row["name"] for row in original[user]["company_permissions"]
    ]
    assert any(event[0] == "permission.delete" for event in events)
    assert any(event[0] == "permission.insert" for event in events)


def test_site_operator_preserves_structured_frappe_409_conflict_details():
    import httpx
    from finance_platform.staging.site import HttpSiteOperator

    class ConflictClient:
        def request(self, method, url, **kwargs):
            return httpx.Response(
                409,
                json={
                    "exc_type": "RollbackConflictError",
                    "_server_messages": json.dumps([
                        json.dumps({
                            "message": (
                                "rollback conflict; no Site state was modified: "
                                "finplat-agency@staging.example.test: roles changed"
                            )
                        })
                    ]),
                },
            )

    operator = HttpSiteOperator(
        "https://staging.erp.example.test",
        api_key="test-key",
        api_secret="test-secret",
        client=ConflictClient(),
    )
    with pytest.raises(SiteUnavailable) as raised:
        operator.call(
            "finance_platform_staging.api.restore_state",
            params={"state": "{}", "expected_current": "{}"},
        )
    assert "answered 409" in str(raised.value)
    assert "RollbackConflictError" in str(raised.value)
    assert "roles changed" in str(raised.value)
    assert "no Site state was modified" in str(raised.value)


def test_mutating_extension_endpoints_are_post_only():
    source = (EXTENSION / "api.py").read_text(encoding="utf-8")
    apply_prefix = source.split("def apply_permissions(users=None):", 1)[0]
    restore_prefix = source.split("def restore_state(state=None, expected_current=None):", 1)[0]
    assert apply_prefix.splitlines()[-1] == '@frappe.whitelist(methods=["POST"])'
    assert restore_prefix.splitlines()[-1] == '@frappe.whitelist(methods=["POST"])'


def test_the_deployment_authority_requires_a_frappe_desk_user():
    source = (EXTENSION / "api.py").read_text(encoding="utf-8")
    authority = source.split("def _require_authority():", 1)[1].split("\ndef ", 1)[0]
    assert "from frappe.permissions import is_system_user" in authority
    assert authority.index("is_system_user()") < authority.index("_session_user()")
    # The old validate_desk_user import does not exist in either pinned Frappe source and must
    # not come back: it would ImportError at call time on a real Site. (Its docstring mention,
    # explaining exactly that, is not a use.)
    assert "from frappe.permissions import validate_desk_user" not in (EXTENSION / "api.py").read_text(encoding="utf-8")


def test_the_extension_separates_deployment_principals_from_target_accounts(monkeypatch):
    source = (EXTENSION / "api.py").read_text(encoding="utf-8")
    assert 'AUTHORITY_KEY = "finance_platform_staging_deployment_users"' in source
    assert 'INTEGRATION_USERS_KEY = "finance_platform_staging_integration_users"' in source
    assert "set(supplied) != allowlist" in source
    assert "def _require_integration_target(user):" in source
    assert "def restore_state(state=None, expected_current=None):" in source

    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)
    unregistered = "ordinary-user@example.test"
    invalid_state = {unregistered: {"roles": ["Accounts User"], "company_permissions": []}}
    with pytest.raises(api.frappe.ValidationError, match="exactly the Site-side integration-account allowlist"):
        api.restore_state(
            state=json.dumps(invalid_state),
            expected_current=json.dumps(invalid_state),
        )
    assert state == expected_current
    assert not [
        event for event in events
        if event[0] in {"user.set", "user.save", "permission.delete", "permission.insert"}
    ]


def test_the_extension_declares_every_method_the_kit_calls():
    declared = _declared_methods()
    for method in config().extension.methods:
        assert method.rsplit(".", 1)[-1] in declared, method


def test_the_extension_does_not_claim_to_install_itself():
    """A Site API call cannot put Python on a Bench, so there is no install or remove method."""
    declared = _declared_methods()
    assert "install" not in declared
    assert "remove" not in declared


def test_every_mutating_extension_method_requires_the_deployment_authority():
    source = (EXTENSION / "api.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    whitelisted = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "whitelist"
            for decorator in node.decorator_list
        )
    ]
    assert whitelisted, "the extension declares no whitelisted methods"
    for node in whitelisted:
        if node.name == "version":
            # `version` is readable by any authenticated non-Guest caller, which is what lets a
            # preflight establish that the app is there before any authority is used.
            continue
        calls = {
            child.func.id
            for child in ast.walk(node)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        assert "_require_authority" in calls, f"{node.name} does not require the deployment authority"


def test_the_extension_refuses_to_assign_a_privileged_role():
    source = (EXTENSION / "api.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assignable = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(target, "id", "") == "ASSIGNABLE_ROLES" for target in node.targets)
    ]
    assert assignable, "the extension must declare which roles it may assign"
    values = {element.value for element in assignable[0].value.args[0].elts}  # type: ignore[attr-defined]
    assert "System Manager" not in values
    assert "Administrator" not in values


def test_the_extension_protects_administrative_accounts():
    source = (EXTENSION / "api.py").read_text(encoding="utf-8")
    assert 'PROTECTED_USERS = frozenset({"Administrator", "Guest", "frappe"})' in source


def test_the_extension_is_a_complete_app_package():
    root = EXTENSION.parent
    assert (root / "pyproject.toml").is_file()
    assert (EXTENSION / "hooks.py").is_file()
    assert (EXTENSION / "modules.txt").is_file()
    assert (EXTENSION / "patches.txt").is_file()
    hooks = (EXTENSION / "hooks.py").read_text(encoding="utf-8")
    assert "app_version" in hooks
    assert "app_description" in hooks
    assert "app_title" in hooks
    init = (EXTENSION / "__init__.py").read_text(encoding="utf-8")
    assert '__version__ = "0.6.0"' in init
    package = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'dynamic = ["version", "dependencies"]' in package
    assert 'version = {attr = "finance_platform_staging.__version__"}' in package
    # The declared Frappe range is the packaging contract both supported deployments install from,
    # and bench validates it against the installed Frappe at get-app time.
    assert 'frappe = ">=15.0.0,<17.0.0"' in package


def test_frappe_15_get_versions_metadata_and_single_version_source(monkeypatch):
    import importlib
    import sys

    monkeypatch.syspath_prepend(str(EXTENSION.parent))
    sys.modules.pop("finance_platform_staging", None)
    sys.modules.pop("finance_platform_staging.hooks", None)
    try:
        package = importlib.import_module("finance_platform_staging")
        hooks = importlib.import_module("finance_platform_staging.hooks")
        assert hooks.app_name == "finance_platform_staging"
        assert hooks.app_title.strip()
        assert hooks.app_description.strip()
        assert hooks.app_version == package.__version__ == "0.6.0"

        # Frappe 15 get_versions() returns this exact mapping shape per installed app:
        # title, description, branch and package __version__.
        facts = parse_versions(
            {
                "frappe": {
                    "title": "Frappe Framework",
                    "description": "Frappe Framework",
                    "branch": "version-15",
                    "version": "15.30.0",
                },
                hooks.app_name: {
                    "title": hooks.app_title,
                    "description": hooks.app_description,
                    "branch": "main",
                    "version": hooks.app_version,
                },
            },
            site="https://staging.erp.example.test",
        )
        assert facts.version_of(hooks.app_name) == package.__version__
    finally:
        sys.modules.pop("finance_platform_staging.hooks", None)
        sys.modules.pop("finance_platform_staging", None)


def _load_site_extension_api(
    monkeypatch, initial_state, *, db_type="mariadb", isolation="REPEATABLE-READ",
    isolation_vars=None, isolation_results=None, isolation_query_errors=None,
    index_rows=None, engine_rows=None,
):
    import importlib
    import sys
    import types
    from types import SimpleNamespace

    state = json.loads(json.dumps(initial_state))
    events = []
    target_users = sorted(state)

    class FakeValidationError(Exception):
        pass

    class FakePermissionError(FakeValidationError):
        pass

    class FakeDB:
        def __init__(self):
            self.db_type = db_type
            self.index_rows = index_rows if index_rows is not None else [
                {
                    "current_schema": "staging_test",
                    "table_schema": "staging_test",
                    "table_name": "tabUser Permission",
                    "index_name": "user",
                    "seq_in_index": 1,
                    "column_name": "user",
                    "index_type": "BTREE",
                }
            ]
            self.engine_rows = engine_rows if engine_rows is not None else [
                {"table_name": "tabUser", "engine": "InnoDB"},
                {"table_name": "tabHas Role", "engine": "InnoDB"},
                {"table_name": "tabUser Permission", "engine": "InnoDB"},
            ]
            self.isolation_variables = (
                {"transaction_isolation": isolation}
                if isolation_vars is None
                else dict(isolation_vars)
            )
            self.isolation_results = dict(isolation_results or {})
            self.isolation_query_errors = dict(isolation_query_errors or {})

        def exists(self, doctype, name):
            if doctype == "User":
                return name in state
            return True

        def sql(self, query, values=None, **kwargs):
            values = tuple(values or ())
            normalized = " ".join(query.split())
            events.append(("sql", normalized))
            if "SHOW SESSION VARIABLES LIKE" in normalized:
                variable = normalized.rsplit("'", 2)[1]
                if variable in self.isolation_query_errors:
                    raise self.isolation_query_errors[variable]
                if variable in self.isolation_results:
                    return self.isolation_results[variable]
                if variable in self.isolation_variables:
                    return [{
                        "Variable_name": variable,
                        "Value": self.isolation_variables[variable],
                    }]
                return []
            if "VERSION()" in normalized:
                return [{"server_version": "10.11.8-MariaDB"}]
            if "information_schema.STATISTICS" in normalized:
                return self.index_rows
            if "information_schema.TABLES" in normalized:
                return self.engine_rows
            if normalized.startswith("SHOW transaction_isolation"):
                return [{"transaction_isolation": isolation}]
            if normalized.startswith("LOCK TABLE"):
                return []
            if "FROM `tabUser`" in normalized or 'FROM "tabUser"' in normalized:
                return [{"name": user} for user in values if user in state]
            if "FROM `tabHas Role`" in normalized or 'FROM "tabHas Role"' in normalized:
                users = set(values)
                return [
                    {"parent": user, "role": role, "idx": index}
                    for user in users
                    for index, role in enumerate(state[user]["roles"], start=1)
                ]
            if "FROM `tabUser Permission`" in normalized or 'FROM "tabUser Permission"' in normalized:
                if "WHERE `name` IN" in normalized or 'WHERE "name" IN' in normalized:
                    names = set(values)
                    return [
                        {"name": row["name"], "user": user, "allow": row["allow"]}
                        for user, user_state in state.items()
                        for row in (
                            list(user_state["company_permissions"])
                            + list(user_state.get("other_permissions", []))
                        )
                        if row["name"] in names
                    ]
                users = set(values)
                return [
                    dict(row)
                    for user, user_state in state.items()
                    if user in users
                    for row in user_state["company_permissions"]
                ]
            raise AssertionError(f"unexpected SQL in extension test: {normalized}")

    class FakeUser:
        def __init__(self, user):
            self.user = user
            self.roles = [SimpleNamespace(role=role) for role in state[user]["roles"]]
            self.pending_roles = None

        def set(self, field, rows):
            assert field == "roles"
            events.append(("user.set", self.user))
            self.pending_roles = [row["role"] for row in rows]

        def save(self, **kwargs):
            events.append(("user.save", self.user))
            state[self.user]["roles"] = list(self.pending_roles or [])

    class FakePermission:
        def __init__(self, values):
            self.values = dict(values)

        def insert(self, **kwargs):
            name = kwargs.get("set_name")
            assert name
            row = {field: self.values[field] for field in (
                "name", "user", "allow", "for_value", "apply_to_all_doctypes",
                "applicable_for", "is_default", "hide_descendants",
            )}
            row["name"] = name
            state[row["user"]]["company_permissions"].append(row)
            state[row["user"]]["company_permissions"].sort(key=lambda item: item["name"])
            events.append(("permission.insert", row["user"], name))

    fake_db = FakeDB()
    fake_frappe = types.ModuleType("frappe")
    fake_frappe.__path__ = []
    fake_frappe.ValidationError = FakeValidationError
    fake_frappe.PermissionError = FakePermissionError
    fake_frappe.conf = SimpleNamespace(
        get=lambda key: {
            "finance_platform_staging_deployment_users": ["staging-deployer@example.test"],
            "finance_platform_staging_integration_users": target_users,
        }.get(key)
    )
    fake_frappe.session = SimpleNamespace(user="staging-deployer@example.test")
    fake_frappe.db = fake_db
    fake_frappe.message_log = []
    fake_frappe.parse_json = json.loads

    def fake_whitelist(*args, **kwargs):
        if args and callable(args[0]):
            return args[0]
        return lambda function: function

    def fake_throw(message, exc=None, **kwargs):
        fake_frappe.message_log.append({"message": str(message)})
        raise (exc or FakePermissionError)(message)

    def fake_get_doc(doctype_or_values, name=None):
        if isinstance(doctype_or_values, dict):
            return FakePermission(doctype_or_values)
        if doctype_or_values == "User" and name in state:
            return FakeUser(name)
        raise AssertionError(f"unexpected get_doc: {doctype_or_values}, {name}")

    def fake_delete_doc(doctype, name, **kwargs):
        assert doctype == "User Permission"
        for user, user_state in state.items():
            before = len(user_state["company_permissions"])
            user_state["company_permissions"] = [
                row for row in user_state["company_permissions"] if row["name"] != name
            ]
            if len(user_state["company_permissions"]) != before:
                events.append(("permission.delete", user, name))
                return
        raise AssertionError(f"permission {name} was not present for deletion")

    fake_frappe.whitelist = fake_whitelist
    fake_frappe.throw = fake_throw
    fake_frappe.get_doc = fake_get_doc
    fake_frappe.delete_doc = fake_delete_doc
    fake_permissions = types.ModuleType("frappe.permissions")
    fake_permissions.is_system_user = lambda user=None: True
    fake_frappe.permissions = fake_permissions
    monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
    monkeypatch.setitem(sys.modules, "frappe.permissions", fake_permissions)
    monkeypatch.syspath_prepend(str(EXTENSION.parent))
    sys.modules.pop("finance_platform_staging.api", None)
    sys.modules.pop("finance_platform_staging", None)
    api = importlib.import_module("finance_platform_staging.api")
    return api, state, events


def _cas_fixture_states():
    agency = "finplat-agency@staging.example.test"
    customer = "finplat-customer@staging.example.test"
    old_permission = {
        "name": "UP-ORIGINAL-AGENCY",
        "user": agency,
        "allow": "Company",
        "for_value": "Acme Trading LLC",
        "apply_to_all_doctypes": 1,
        "applicable_for": None,
        "is_default": 0,
        "hide_descendants": 1,
    }
    current_permission = {
        **old_permission,
        "name": "UP-DEPLOYED-AGENCY",
        "for_value": "Beta Logistics LLC",
    }
    original = {
        agency: {
            "roles": ["Accounts User"],
            "company_permissions": [old_permission],
        },
        customer: {
            "roles": ["Accounts User"],
            "company_permissions": [],
        },
    }
    expected_current = {
        agency: {
            "roles": ["Sales User"],
            "company_permissions": [current_permission],
        },
        customer: {
            "roles": ["Accounts User"],
            "company_permissions": [],
        },
    }
    return original, expected_current




def _user_permission_index_rows(indexes):
    return [
        {
            "current_schema": "staging_test",
            "table_schema": "staging_test",
            "table_name": "tabUser Permission",
            "index_name": index_name,
            "seq_in_index": sequence,
            "column_name": column_name,
            "index_type": "BTREE",
        }
        for index_name, columns in indexes
        for sequence, column_name in enumerate(columns, start=1)
    ]


@pytest.mark.parametrize("index_name", ["user", "user_index", "permission_user_owner"])
def test_site_restore_uses_the_discovered_leading_user_index(monkeypatch, index_name):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        index_rows=_user_permission_index_rows([(index_name, ["user", "allow"])]),
    )

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    assert result == {"restored": original}
    locking_reads = [
        event[1] for event in events
        if event[0] == "sql" and "FORCE INDEX" in event[1]
    ]
    expected_hint = "FORCE INDEX (" + chr(96) + index_name + chr(96) + ")"
    assert len(locking_reads) == 2
    assert all(expected_hint in query and "FOR UPDATE" in query for query in locking_reads)


def test_site_restore_chooses_a_leading_user_index_deterministically(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        index_rows=_user_permission_index_rows([
            ("z_user_lookup", ["user"]),
            ("a_user_lookup", ["user", "allow"]),
        ]),
    )

    api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    locking_reads = [
        event[1] for event in events
        if event[0] == "sql" and "FORCE INDEX" in event[1]
    ]
    expected_hint = "FORCE INDEX (" + chr(96) + "a_user_lookup" + chr(96) + ")"
    assert len(locking_reads) == 2
    assert all(expected_hint in query for query in locking_reads)


def test_site_restore_refuses_an_index_where_user_is_not_the_leading_column(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        index_rows=_user_permission_index_rows([
            ("company_then_user", ["company", "user"]),
        ]),
    )
    before = json.loads(json.dumps(state))

    with pytest.raises(api.frappe.ValidationError, match="leading column is user"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == before
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)
    assert not any(("FROM " + chr(96) + "tabUser" + chr(96)) in event[1]
                   for event in events if event[0] == "sql")
    assert not any("FORCE INDEX" in event[1] for event in events if event[0] == "sql")


def test_site_restore_refuses_when_no_leading_user_index_exists(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        index_rows=_user_permission_index_rows([("owner_lookup", ["owner"])]),
    )
    before = json.loads(json.dumps(state))

    with pytest.raises(api.frappe.ValidationError, match="leading column is user"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == before
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)
    assert not any(("FROM " + chr(96) + "tabUser" + chr(96)) in event[1]
                   for event in events if event[0] == "sql")


@pytest.mark.parametrize(
    "corruption",
    ["wrong_schema", "missing_column", "missing_index_type", "duplicate_sequence"],
)
def test_site_restore_refuses_malformed_or_ambiguous_index_metadata(monkeypatch, corruption):
    original, expected_current = _cas_fixture_states()
    rows = _user_permission_index_rows([("user_lookup", ["user", "allow"])])
    if corruption == "wrong_schema":
        rows[0]["table_schema"] = "another_site"
    elif corruption == "missing_column":
        del rows[0]["column_name"]
    elif corruption == "missing_index_type":
        del rows[0]["index_type"]
    else:
        rows.append(dict(rows[0]))
    api, state, events = _load_site_extension_api(
        monkeypatch, expected_current, index_rows=rows
    )
    before = json.loads(json.dumps(state))

    with pytest.raises(api.frappe.ValidationError, match="metadata"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == before
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)
    assert not any("FORCE INDEX" in event[1] for event in events if event[0] == "sql")


def test_site_restore_refuses_a_non_btree_leading_user_index(monkeypatch):
    original, expected_current = _cas_fixture_states()
    rows = _user_permission_index_rows([("user_hash_lookup", ["user"])])
    rows[0]["index_type"] = "HASH"
    api, state, events = _load_site_extension_api(
        monkeypatch, expected_current, index_rows=rows
    )

    with pytest.raises(api.frappe.ValidationError, match="leading column is user"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == expected_current
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)


def test_site_restore_never_interpolates_an_unsafe_index_identifier(monkeypatch):
    original, expected_current = _cas_fixture_states()
    unsafe_name = "user" + chr(96) + ") IGNORE INDEX (" + chr(96) + "PRIMARY"
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        index_rows=_user_permission_index_rows([(unsafe_name, ["user"])]),
    )
    before = json.loads(json.dumps(state))

    with pytest.raises(api.frappe.ValidationError, match="unsafe"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    queries = [event[1] for event in events if event[0] == "sql"]
    assert not any("FORCE INDEX" in query for query in queries)
    assert not any(unsafe_name in query for query in queries)
    assert state == before
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)


@pytest.mark.parametrize(
    "table_name",
    ["tabUser", "tabHas Role", "tabUser Permission"],
)
def test_site_restore_refuses_mariadb_non_innodb_tables_before_mutation(monkeypatch, table_name):
    original, expected_current = _cas_fixture_states()
    engines = [
        {"table_name": name, "engine": "MyISAM" if name == table_name else "InnoDB"}
        for name in ("tabUser", "tabHas Role", "tabUser Permission")
    ]
    api, state, events = _load_site_extension_api(
        monkeypatch, expected_current, engine_rows=engines
    )

    with pytest.raises(api.frappe.ValidationError, match="requires tabUser"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == expected_current
    assert not any("information_schema.STATISTICS" in event[1]
                   for event in events if event[0] == "sql")
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)


def test_site_restore_refuses_mariadb_isolation_other_than_repeatable_read(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch, expected_current, isolation="READ-COMMITTED"
    )

    with pytest.raises(api.frappe.ValidationError, match="unsupported isolation|requires MariaDB InnoDB REPEATABLE READ"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == expected_current
    assert not any("information_schema.TABLES" in event[1]
                   for event in events if event[0] == "sql")
    assert not any("information_schema.STATISTICS" in event[1]
                   for event in events if event[0] == "sql")
    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"}
                   for event in events)


def test_site_restore_compare_and_swap_restores_exact_snapshot_when_current_matches(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    assert result == {"restored": original}
    assert state == original
    first_mutation = min(
        index for index, event in enumerate(events)
        if event[0] in {"user.set", "user.save", "permission.delete", "permission.insert"}
    )
    assert all(event[0] == "sql" for event in events[:first_mutation])
    assert events[first_mutation][0] in {"user.set", "user.save", "permission.delete", "permission.insert"}


@pytest.mark.parametrize(
    "drift",
    ["role", "permission_attribute", "permission_added", "permission_removed", "permission_identity"],
)
def test_site_restore_compare_and_swap_refuses_drift_before_any_mutation(monkeypatch, drift):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)
    agency = "finplat-agency@staging.example.test"
    rows = state[agency]["company_permissions"]

    if drift == "role":
        state[agency]["roles"].append("Accounts Manager")
    elif drift == "permission_attribute":
        rows[0]["hide_descendants"] = 0
    elif drift == "permission_added":
        rows.append({
            **rows[0],
            "name": "UP-UNEXPECTED",
            "for_value": "Acme Trading LLC",
        })
        rows.sort(key=lambda row: row["name"])
    elif drift == "permission_removed":
        rows.pop()
    elif drift == "permission_identity":
        rows[0]["name"] = "UP-RENAMED"

    before = json.loads(json.dumps(state))
    with pytest.raises(api.RollbackConflictError, match="rollback conflict"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == before
    assert not [
        event for event in events
        if event[0] in {"user.save", "permission.delete", "permission.insert"}
    ]


def test_site_restore_conflict_for_one_user_prevents_all_target_mutations(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)
    customer = "finplat-customer@staging.example.test"
    state[customer]["roles"].append("Accounts Manager")
    before = json.loads(json.dumps(state))

    with pytest.raises(api.RollbackConflictError, match=customer):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert any(
        customer in message["message"] and "roles changed" in message["message"]
        for message in api.frappe.message_log
    )
    assert state == before
    assert not [
        event for event in events
        if event[0] in {"user.save", "permission.delete", "permission.insert"}
    ]


@pytest.mark.parametrize("bad_part", ["expected_current", "snapshot"])
def test_site_restore_rejects_malformed_state_before_locking_or_mutation(monkeypatch, bad_part):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)
    payload = json.loads(json.dumps(original if bad_part == "snapshot" else expected_current))
    user = "finplat-agency@staging.example.test"
    payload[user] = {"roles": ["Sales User"]}

    with pytest.raises(api.frappe.ValidationError):
        api.restore_state(
            state=json.dumps(payload if bad_part == "snapshot" else original),
            expected_current=json.dumps(payload if bad_part == "expected_current" else expected_current),
        )

    assert not [event for event in events if event[0] == "sql"]
    assert not [
        event for event in events
        if event[0] in {"user.save", "permission.delete", "permission.insert"}
    ]
    assert state == expected_current


def test_site_restore_leaves_non_company_user_permissions_untouched(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, expected_current)
    user = "finplat-agency@staging.example.test"
    unrelated = {
        "name": "UP-UNRELATED-TERRITORY",
        "user": user,
        "allow": "Territory",
        "for_value": "North",
        "apply_to_all_doctypes": 1,
        "applicable_for": None,
        "is_default": 0,
        "hide_descendants": 1,
    }
    state[user]["other_permissions"] = [dict(unrelated)]

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    assert result == {"restored": original}
    assert state[user]["other_permissions"] == [unrelated]
    assert not any(
        event[0] == "permission.delete" and event[2] == unrelated["name"]
        for event in events
    )


def test_site_restore_is_a_no_op_when_original_state_is_already_present(monkeypatch):
    original, _ = _cas_fixture_states()
    api, state, events = _load_site_extension_api(monkeypatch, original)

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(original),
    )

    assert result == {"restored": original}
    assert state == original
    assert not [
        event for event in events
        if event[0] in {"user.save", "permission.delete", "permission.insert"}
    ]


def test_site_restore_uses_postgres_table_locks_and_requires_read_committed(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch, expected_current, db_type="postgres", isolation="read committed"
    )

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    assert result == {"restored": original}
    lock_queries = [event[1] for event in events if event[0] == "sql" and event[1].startswith("LOCK TABLE")]
    assert lock_queries == [
        'LOCK TABLE "tabUser" IN SHARE ROW EXCLUSIVE MODE',
        'LOCK TABLE "tabHas Role" IN SHARE ROW EXCLUSIVE MODE',
        'LOCK TABLE "tabUser Permission" IN SHARE ROW EXCLUSIVE MODE',
    ]


def test_site_restore_refuses_postgres_repeatable_read_before_mutation(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch, expected_current, db_type="postgres", isolation="repeatable read"
    )

    with pytest.raises(api.frappe.ValidationError, match="requires PostgreSQL READ COMMITTED"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == expected_current
    assert not [
        event for event in events
        if event[0] in {"user.save", "permission.delete", "permission.insert"}
    ]


def test_extension_refuses_unrestorable_baseline_roles_before_any_mutation(monkeypatch):
    import importlib
    import sys
    import types
    from types import SimpleNamespace

    events = []
    integration_user = "finplat-agency@staging.example.test"
    company = "Acme Trading LLC"

    class Refused(Exception):
        pass

    class FakeUser:
        def __init__(self):
            self.roles = [SimpleNamespace(role="System Manager")]

        def set(self, field, rows):
            events.append(("user.set", field, rows))
            self.roles = [SimpleNamespace(role=row["role"]) for row in rows]

        def save(self, **kwargs):
            events.append(("user.save", kwargs))

    user_doc = FakeUser()

    class FakeDB:
        def exists(self, doctype, name):
            return True

    fake_frappe = types.ModuleType("frappe")
    fake_frappe.__path__ = []
    fake_frappe.PermissionError = Refused
    fake_frappe.ValidationError = Refused
    fake_frappe.conf = SimpleNamespace(
        get=lambda key: {
            "finance_platform_staging_deployment_users": ["staging-deployer@example.test"],
            "finance_platform_staging_integration_users": [integration_user],
        }.get(key)
    )
    fake_frappe.session = SimpleNamespace(user="staging-deployer@example.test")
    fake_frappe.db = FakeDB()
    fake_frappe.whitelist = lambda **kwargs: (lambda function: function)
    fake_frappe.parse_json = json.loads
    fake_frappe.throw = lambda message, exception=None: (_ for _ in ()).throw(
        (exception or Refused)(message)
    )
    fake_frappe.get_doc = lambda doctype, name=None: (
        user_doc if doctype == "User" and name == integration_user
        else (_ for _ in ()).throw(AssertionError(f"unexpected get_doc: {doctype}, {name}"))
    )
    fake_frappe.get_all = lambda *args, **kwargs: (
        events.append(("permission.read", args, kwargs)) or []
    )
    fake_frappe.delete_doc = lambda *args, **kwargs: events.append(("permission.delete", args, kwargs))

    permissions_module = types.ModuleType("frappe.permissions")
    permissions_module.is_system_user = lambda user=None: True
    fake_frappe.permissions = permissions_module
    monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
    monkeypatch.setitem(sys.modules, "frappe.permissions", permissions_module)
    monkeypatch.syspath_prepend(str(EXTENSION.parent))
    sys.modules.pop("finance_platform_staging.api", None)
    sys.modules.pop("finance_platform_staging", None)
    api = importlib.import_module("finance_platform_staging.api")

    request_users = [{
        "user": integration_user,
        "roles": ["Accounts User"],
        "companies": [company],
    }]
    with pytest.raises(Refused):
        api.apply_permissions(users=request_users)

    assert [row.role for row in user_doc.roles] == ["System Manager"]
    assert events == []



def test_the_extension_hooks_install_no_fixtures_and_no_scheduler():
    tree = ast.parse((EXTENSION / "hooks.py").read_text(encoding="utf-8"))
    assigned = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert assigned == {"app_name", "app_title", "app_description", "app_version"}


# -- C11 and C12 from real evidence ------------------------------------
def posting_config(tmp_path, **overrides):  # type: ignore[no-untyped-def]
    """A configured voucher only; a local JSON file is deliberately not approval evidence."""
    raw = raw_config()
    raw["posting"] = {
        "company": "Acme Trading LLC",
        "currency": "USD",
        "voucher_type": "Purchase Invoice",
        "voucher_no": "PI-0001",
    }
    raw.update(overrides)
    return config_module.from_mapping(raw)


def gl_site(**overrides) -> FakeSite:  # type: ignore[no-untyped-def]
    from tests.unit.test_gl import correct_entries

    values = dict(state=converged_state(), gl_rows=correct_entries())
    values.update(overrides)
    return FakeSite(**values)


def test_c11_stays_blocked_even_when_a_local_snapshot_looks_financially_valid(tmp_path):
    result = verify_module.verify("C11", posting_config(tmp_path), operator=gl_site())
    assert result.status == verify_module.BLOCKED
    assert "authoritative durable ApprovalStore" in result.reason
    assert not result.checks


def test_c11_does_not_compare_gl_to_untrusted_local_content(tmp_path):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries()
    rows[1]["debit"] = 99.00
    rows[1]["debit_in_account_currency"] = 99.00
    result = verify_module.verify("C11", posting_config(tmp_path), operator=gl_site(gl_rows=rows))
    assert result.status == verify_module.BLOCKED
    assert "authoritative durable ApprovalStore" in result.reason


def test_c11_is_blocked_before_reading_a_voucher_without_durable_approval(tmp_path):
    fake = gl_site(docstatus=0)
    result = verify_module.verify("C11", posting_config(tmp_path), operator=fake)
    assert result.status == verify_module.BLOCKED
    assert not fake.calls


def test_configuration_refuses_a_filesystem_snapshot_as_approval_evidence(tmp_path):
    raw = raw_config()
    raw["posting"] = {
        "company": "Acme Trading LLC",
        "currency": "USD",
        "voucher_type": "Purchase Invoice",
        "voucher_no": "PI-0001",
        "snapshot_path": str(tmp_path / "snapshot.json"),
    }
    with pytest.raises(config_module.StagingConfigError, match="not approval evidence"):
        config_module.from_mapping(raw)


def test_c11_is_blocked_when_no_posting_is_configured():
    result = verify_module.verify("C11", config(), operator=gl_site())
    assert result.status == verify_module.BLOCKED
    assert "no posting under test" in result.reason


def test_c11_remains_blocked_until_durable_approval_storage_exists(tmp_path):
    def contradictory(params):  # type: ignore[no-untyped-def]
        from tests.fakes import precision_message

        return precision_message(
            str(params.get("company")), str(params.get("currency")), str(params.get("field")),
            effective_precision=4,
        )

    result = verify_module.verify(
        "C11", posting_config(tmp_path), operator=gl_site(precision_answer=contradictory)
    )
    assert result.status == verify_module.BLOCKED
    assert "authoritative durable ApprovalStore" in result.reason


def test_c12_valid_fake_gl_is_not_live_site_evidence(tmp_path):
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site())
    assert result.status == verify_module.BLOCKED
    assert result.origin == "test-double"
    assert "test double" in result.reason
    assert {check.name for check in result.checks} >= {
        "precision:from_site",
        "precision:both_fields_agree",
        "precision:reported_matches",
        "voucher:identity_and_submitted",
        "company_and_voucher:every_row_attributed",
        "count:stable",
        "count:complete",
    }
    assert all(check.ok for check in result.checks)


def test_c12_is_open_when_a_row_belongs_to_another_company(tmp_path):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries()
    rows[0]["company"] = "Other Company LLC"
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site(gl_rows=rows))
    assert result.status == verify_module.BLOCKED
    attribution = next(check for check in result.checks if check.name == "company_and_voucher:every_row_attributed")
    assert not attribution.ok


def test_c12_is_open_when_a_row_exists_past_the_reported_count(tmp_path):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries() + [dict(correct_entries()[0], name="GL-EXTRA")]
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site(gl_rows=rows, count_offset=-1))
    assert result.status == verify_module.BLOCKED
    completeness = next(check for check in result.checks if check.name == "count:complete")
    assert not completeness.ok


def test_c12_is_blocked_when_no_posting_is_configured():
    result = verify_module.verify("C12", config(), operator=gl_site())
    assert result.status == verify_module.BLOCKED


def test_c12_rejects_an_empty_gl_entry_set(tmp_path):
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site(gl_rows=[]))
    assert result.status == verify_module.BLOCKED
    assert "zero GL Entry rows" in result.reason



@pytest.mark.parametrize(
    ("field", "value", "expected_reason"),
    [
        ("debit", "not-a-number", "malformed debit"),
        ("credit", float("inf"), "non-finite credit"),
        ("debit", float("nan"), "non-finite debit"),
    ],
)
def test_c12_rejects_malformed_or_non_finite_gl_amounts(tmp_path, field, value, expected_reason):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries()
    rows[0][field] = value
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site(gl_rows=rows))

    assert result.status == verify_module.BLOCKED
    assert expected_reason in result.reason
  

def test_c12_rejects_gl_rows_missing_required_accounting_fields(tmp_path):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries()
    del rows[0]["account"]
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site(gl_rows=rows))
    assert result.status == verify_module.BLOCKED
    assert "missing required accounting fields" in result.reason


def test_c12_rejects_cancelled_gl_rows_for_a_submitted_voucher(tmp_path):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries()
    rows[0]["is_cancelled"] = 1
    result = verify_module.verify("C12", posting_config(tmp_path), operator=gl_site(gl_rows=rows))
    assert result.status == verify_module.BLOCKED
    assert "cancelled" in result.reason


def test_c12_blocks_when_voucher_is_missing(tmp_path):
    result = verify_module.verify(
        "C12", posting_config(tmp_path), operator=gl_site(voucher_exists=False)
    )
    assert result.status == verify_module.BLOCKED
    assert "not available" in result.reason


@pytest.mark.parametrize("docstatus", [0, 2])
def test_c12_does_not_accept_draft_or_cancelled_vouchers(tmp_path, docstatus):
    result = verify_module.verify(
        "C12", posting_config(tmp_path), operator=gl_site(docstatus=docstatus)
    )
    assert result.status == verify_module.BLOCKED
    check = next(check for check in result.checks if check.name == "voucher:identity_and_submitted")
    assert not check.ok


def test_c12_rejects_a_voucher_attributed_to_another_company(tmp_path):
    result = verify_module.verify(
        "C12",
        posting_config(tmp_path),
        operator=gl_site(voucher_company="Other Company"),
    )
    assert result.status == verify_module.BLOCKED
    check = next(check for check in result.checks if check.name == "voucher:identity_and_submitted")
    assert not check.ok


def test_c12_rejects_the_wrong_voucher_type(tmp_path):
    raw = raw_config()
    raw["posting"] = {
        "company": "Acme Trading LLC",
        "currency": "USD",
        "voucher_type": "Sales Invoice",
        "voucher_no": "PI-0001",
    }
    result = verify_module.verify(
        "C12", config_module.from_mapping(raw), operator=gl_site()
    )
    assert result.status == verify_module.BLOCKED
    assert "not available" in result.reason


def test_c12_blocks_when_pagination_omits_reported_rows(tmp_path):
    result = verify_module.verify(
        "C12", posting_config(tmp_path), operator=gl_site(count_offset=1)
    )
    assert result.status == verify_module.BLOCKED

 

def test_c12_rejects_company_permissions_scoped_to_one_doctype():
    from finance_platform.staging.verify import _permission_contract

    user = "finplat-agency@staging.example.test"
    rows = [{
        "name": "UP-1",
        "user": user,
        "allow": "Company",
        "for_value": "Acme Trading LLC",
        "apply_to_all_doctypes": 0,
        "applicable_for": "Sales Invoice",
        "is_default": 0,
        "hide_descendants": 1,
    }]
    ok, detail = _permission_contract(user, {"Acme Trading LLC"}, rows)
    assert not ok
    assert "not global" in detail


@pytest.mark.parametrize(
    "changes",
    [
        {"is_default": 1},
        {"hide_descendants": 0},
        {"apply_to_all_doctypes": 0, "applicable_for": "Journal Entry"},
    ],
)
def test_c12_rejects_behaviorally_incorrect_company_permissions(changes):
    from finance_platform.staging.verify import _permission_contract

    user = "finplat-agency@staging.example.test"
    row = {
        "name": "UP-1",
        "user": user,
        "allow": "Company",
        "for_value": "Acme Trading LLC",
        "apply_to_all_doctypes": 1,
        "applicable_for": None,
        "is_default": 0,
        "hide_descendants": 1,
    }
    row.update(changes)
    ok, detail = _permission_contract(user, {"Acme Trading LLC"}, [row])
    assert not ok
    assert detail


def test_c12_rejects_duplicate_company_permission_rows():
    from finance_platform.staging.verify import _permission_contract

    user = "finplat-agency@staging.example.test"
    row = {
        "name": "UP-1",
        "user": user,
        "allow": "Company",
        "for_value": "Acme Trading LLC",
        "apply_to_all_doctypes": 1,
        "applicable_for": None,
        "is_default": 0,
        "hide_descendants": 1,
    }
    duplicate = dict(row, name="UP-2")
    ok, detail = _permission_contract(user, {"Acme Trading LLC"}, [row, duplicate])
    assert not ok
    assert "duplicates" in detail



def test_c12_rejects_an_extra_gl_row_beyond_the_reported_count(tmp_path):
    from tests.unit.test_gl import correct_entries

    rows = correct_entries()
    rows.append(dict(rows[0], name="GLE-EXTRA-ROW"))
    result = verify_module.verify(
        "C12",
        posting_config(tmp_path),
        operator=gl_site(gl_rows=rows, count_values=[len(rows) - 1]),
    )
    assert result.status == verify_module.BLOCKED
    completeness = next(check for check in result.checks if check.name == "count:complete")
    assert not completeness.ok


def test_c12_detects_a_count_change_during_pagination(tmp_path):
    from tests.unit.test_gl import correct_entries

    result = verify_module.verify(
        "C12",
        posting_config(tmp_path),
        operator=gl_site(gl_rows=correct_entries(), count_values=[2, 1]),
    )
    assert result.status == verify_module.BLOCKED
    stable = next(check for check in result.checks if check.name == "count:stable")
    assert not stable.ok


def test_c10_remains_blocked_without_durable_approval_and_atomic_claim_evidence():
    result = verify_module.verify("C10", config(), operator=gl_site())

    assert result.status == verify_module.BLOCKED
    assert result.status != verify_module.CLOSED
    assert result.origin == "test-double"
    assert "durable approval store" in result.reason.lower()
    assert "atomic posting-claim" in result.reason.lower()


def test_a_mutable_operator_field_cannot_forge_authenticated_probe_provenance():
    from finance_platform.staging.site import HttpSiteOperator, is_authenticated_live_site

    operator = HttpSiteOperator(
        "https://staging.erp.example.test",
        api_key="not-a-real-key",
        api_secret="not-a-real-secret",
    )
    operator._probed_facts = FakeSite().probe()
    assert not is_authenticated_live_site(
        operator,
        site_url="https://staging.erp.example.test",
        frappe_major="15",
        extension="finance_platform_staging",
        extension_version="0.3.0",
    )


def test_evidence_rejects_a_test_double_result_relabelled_as_offline():
    from finance_platform.staging import evidence as evidence_module

    result = verify_module.verify(
        "A18", config(), operator=FakeSite(state=converged_state())
    )
    assert result.status == verify_module.BLOCKED
    assert result.origin == "test-double"
    with pytest.raises(ValueError, match="contradicts evidence source"):
        evidence_module.build(config(), (result,), operator=None)


def test_evidence_rejects_an_offline_result_paired_with_a_test_double():
    from finance_platform.staging import evidence as evidence_module

    result = verify_module.verify("A18", config(), operator=None)
    assert result.status == verify_module.BLOCKED
    assert result.origin == "no-site"
    with pytest.raises(ValueError, match="contradicts evidence source"):
        evidence_module.build(
            config(), (result,), operator=FakeSite(state=converged_state())
        )



def test_site_extension_mariadb_diagnostic_reuses_the_validated_index_selection(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(monkeypatch, expected_current)
    answer = api.mariadb_runtime()

    assert answer == {
        "db_type": "mariadb",
        "server_version": "10.11.8-MariaDB",
        "transaction_isolation": "REPEATABLE-READ",
        "table_engines": {
            "tabUser": "INNODB",
            "tabHas Role": "INNODB",
            "tabUser Permission": "INNODB",
        },
        "user_permission_index": {
            "index_name": "user",
            "index_type": "BTREE",
            "columns": ["user"],
        },
    }
    metadata_reads = [
        event[1] for event in events
        if event[0] == "sql" and "information_schema.STATISTICS" in event[1]
    ]
    assert len(metadata_reads) == 1
    assert "TABLE_SCHEMA = DATABASE()" in metadata_reads[0]
    assert "TABLE_NAME = 'tabUser Permission'" in metadata_reads[0]


def test_site_extension_mariadb_diagnostic_refuses_other_database_engines(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(
        monkeypatch, expected_current, db_type="postgres", isolation="read committed"
    )

    with pytest.raises(api.frappe.ValidationError, match="unavailable on database engine postgres"):
        api.mariadb_runtime()

    assert not any(
        event[0] == "sql" and ("VERSION()" in event[1] or "information_schema.STATISTICS" in event[1])
        for event in events
    )


def test_site_extension_non_company_permission_read_is_allowlisted_and_complete(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, _ = _load_site_extension_api(monkeypatch, expected_current)
    agency = "finplat-agency@staging.example.test"
    customer = "finplat-customer@staging.example.test"
    users = [
        {"user": agency, "roles": ["Accounts User"], "companies": ["Acme Trading LLC"]},
        {"user": customer, "roles": ["Sales User"], "companies": ["Beta Logistics LLC"]},
    ]
    rows = {
        agency: [{
            "name": "UP-TERRITORY-AGENCY",
            "user": agency,
            "allow": "Territory",
            "for_value": "North",
            "apply_to_all_doctypes": 1,
            "applicable_for": None,
            "is_default": 0,
            "hide_descendants": 1,
        }],
        customer: [],
    }
    calls = []

    def fake_get_all(doctype, *, filters, fields, order_by):
        calls.append((doctype, filters, fields, order_by))
        return rows[filters["user"]]

    api.frappe.get_all = fake_get_all
    answer = api.non_company_permissions(users=json.dumps(users))

    assert answer == rows
    assert calls == [
        (
            "User Permission",
            {"user": user, "allow": ["!=", "Company"]},
            [
                "name", "user", "allow", "for_value", "apply_to_all_doctypes",
                "applicable_for", "is_default", "hide_descendants",
            ],
            "name asc",
        )
        for user in (agency, customer)
    ]


@pytest.mark.parametrize("endpoint", ["mariadb_runtime", "non_company_permissions"])
def test_new_live_read_endpoints_require_the_deployment_principal(monkeypatch, endpoint):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(monkeypatch, expected_current)
    api.frappe.session.user = "ordinary-user@example.test"

    with pytest.raises(api.frappe.PermissionError):
        if endpoint == "mariadb_runtime":
            api.mariadb_runtime()
        else:
            api.non_company_permissions(users=json.dumps([
                {
                    "user": "finplat-agency@staging.example.test",
                    "roles": ["Accounts User"],
                    "companies": ["Acme Trading LLC"],
                },
                {
                    "user": "finplat-customer@staging.example.test",
                    "roles": ["Sales User"],
                    "companies": ["Beta Logistics LLC"],
                },
            ]))

    assert not any(event[0] in {"user.save", "permission.delete", "permission.insert"} for event in events)

def test_site_extension_non_company_permission_read_refuses_users_outside_the_allowlist(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, _ = _load_site_extension_api(monkeypatch, expected_current)
    calls = []
    api.frappe.get_all = lambda *args, **kwargs: calls.append((args, kwargs))
    users = [
        {"user": "finplat-agency@staging.example.test", "roles": ["Accounts User"], "companies": ["Acme Trading LLC"]},
        {"user": "finplat-customer@staging.example.test", "roles": ["Sales User"], "companies": ["Beta Logistics LLC"]},
        {"user": "unregistered@example.test", "roles": ["Accounts User"], "companies": ["Acme Trading LLC"]},
    ]

    with pytest.raises(api.frappe.ValidationError, match="not a Site-authorized integration account"):
        api.non_company_permissions(users=json.dumps(users))

    assert calls == []

def test_preflight_validates_the_new_non_company_permission_and_mariadb_contracts():
    cfg = config()
    users = {user.name for user in cfg.users}
    non_company = {user: [] for user in users}

    usable, detail = preflight_module._answer_is_usable(
        "non_company_permissions", non_company, cfg
    )
    assert usable and "0 row(s)" in detail

    malformed_non_company = {
        user: [{
            "name": f"UP-{index}",
            "user": user,
            "allow": "Company",
            "for_value": "Acme Trading LLC",
            "apply_to_all_doctypes": 1,
            "applicable_for": None,
            "is_default": 0,
            "hide_descendants": 1,
        }]
        for index, user in enumerate(users)
    }
    usable, detail = preflight_module._answer_is_usable(
        "non_company_permissions", malformed_non_company, cfg
    )
    assert not usable and "malformed" in detail

    runtime = {
        "db_type": "mariadb",
        "server_version": "10.11.8-MariaDB",
        "transaction_isolation": "REPEATABLE-READ",
        "table_engines": {
            "tabUser": "INNODB",
            "tabHas Role": "INNODB",
            "tabUser Permission": "INNODB",
        },
        "user_permission_index": {
            "index_name": "user_permission_user_idx",
            "index_type": "BTREE",
            "columns": ["user", "allow", "for_value"],
        },
    }
    usable, detail = preflight_module._answer_is_usable("mariadb_runtime", runtime, cfg)
    assert usable and "user_permission_user_idx" in detail

    bad_runtime = {
        **runtime,
        "table_engines": {**runtime["table_engines"], "tabUser Permission": "MyISAM"},
    }
    usable, detail = preflight_module._answer_is_usable("mariadb_runtime", bad_runtime, cfg)
    assert not usable and "not all InnoDB" in detail

    unsafe_index = {
        **runtime,
        "user_permission_index": {
            "index_name": "user-permission-user-idx",
            "index_type": "BTREE",
            "columns": ["user"],
        },
    }
    usable, detail = preflight_module._answer_is_usable("mariadb_runtime", unsafe_index, cfg)
    assert not usable and "safe BTREE index" in detail

def test_mariadb_runtime_prefers_transaction_isolation_when_both_names_exist(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        isolation_vars={
            "transaction_isolation": "REPEATABLE-READ",
            "tx_isolation": "READ-COMMITTED",
        },
    )

    result = api.mariadb_runtime()

    assert result["transaction_isolation"] == "REPEATABLE-READ"
    probes = [
        event[1] for event in events
        if event[0] == "sql" and "SHOW SESSION VARIABLES LIKE" in event[1]
    ]
    assert probes == ["SHOW SESSION VARIABLES LIKE 'transaction_isolation'"]


def test_mariadb_runtime_falls_back_to_tx_isolation_when_current_name_is_absent(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        isolation_vars={"tx_isolation": "repeatable_read"},
    )

    result = api.mariadb_runtime()

    assert result["transaction_isolation"] == "REPEATABLE-READ"
    probes = [
        event[1] for event in events
        if event[0] == "sql" and "SHOW SESSION VARIABLES LIKE" in event[1]
    ]
    assert probes == [
        "SHOW SESSION VARIABLES LIKE 'transaction_isolation'",
        "SHOW SESSION VARIABLES LIKE 'tx_isolation'",
    ]


def test_mariadb_runtime_refuses_when_neither_isolation_variable_exists(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(monkeypatch, expected_current, isolation_vars={})

    with pytest.raises(api.frappe.ValidationError, match="exposes neither transaction_isolation nor tx_isolation"):
        api.mariadb_runtime()

    assert not any("VERSION()" in event[1] or "information_schema.STATISTICS" in event[1]
                   for event in events if event[0] == "sql")


@pytest.mark.parametrize(
    "result",
    [
        [{"Variable_name": "transaction_isolation", "Value": ""}],
        [{"Variable_name": "transaction_isolation"}],
        [{}, {}],
        "malformed",
    ],
)
def test_mariadb_runtime_refuses_empty_or_malformed_isolation_metadata(monkeypatch, result):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        isolation_results={"transaction_isolation": result},
        isolation_vars={"tx_isolation": "REPEATABLE-READ"},
    )

    with pytest.raises(api.frappe.ValidationError, match="malformed|ambiguous"):
        api.mariadb_runtime()

    probes = [
        event[1] for event in events
        if event[0] == "sql" and "SHOW SESSION VARIABLES LIKE" in event[1]
    ]
    assert probes == ["SHOW SESSION VARIABLES LIKE 'transaction_isolation'"]


def test_mariadb_runtime_does_not_fallback_after_a_variable_discovery_sql_error(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        isolation_vars={"tx_isolation": "REPEATABLE-READ"},
        isolation_query_errors={"transaction_isolation": RuntimeError("connection lost")},
    )

    with pytest.raises(api.frappe.ValidationError, match="discovery failed.*no compatibility fallback"):
        api.mariadb_runtime()

    probes = [
        event[1] for event in events
        if event[0] == "sql" and "SHOW SESSION VARIABLES LIKE" in event[1]
    ]
    assert probes == ["SHOW SESSION VARIABLES LIKE 'transaction_isolation'"]


def test_restore_locking_path_uses_the_same_legacy_isolation_discovery_helper(monkeypatch):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        isolation_vars={"tx_isolation": "REPEATABLE-READ"},
    )

    result = api.restore_state(
        state=json.dumps(original),
        expected_current=json.dumps(expected_current),
    )

    assert result == {"restored": original}
    probes = [
        event[1] for event in events
        if event[0] == "sql" and "SHOW SESSION VARIABLES LIKE" in event[1]
    ]
    assert probes == [
        "SHOW SESSION VARIABLES LIKE 'transaction_isolation'",
        "SHOW SESSION VARIABLES LIKE 'tx_isolation'",
    ]
    assert any(event[0] == "sql" and "FORCE INDEX" in event[1] and "FOR UPDATE" in event[1]
               for event in events)


@pytest.mark.parametrize("isolation", ["READ-COMMITTED", "SNAPSHOT"])
def test_restore_refuses_isolation_other_than_repeatable_read_before_any_mutation(monkeypatch, isolation):
    original, expected_current = _cas_fixture_states()
    api, state, events = _load_site_extension_api(
        monkeypatch,
        expected_current,
        isolation_vars={"transaction_isolation": isolation},
    )
    before = json.loads(json.dumps(state))

    with pytest.raises(api.frappe.ValidationError, match="unsupported isolation|requires MariaDB InnoDB REPEATABLE READ"):
        api.restore_state(
            state=json.dumps(original),
            expected_current=json.dumps(expected_current),
        )

    assert state == before
    assert not any(kind in {"user.save", "permission.delete", "permission.insert"}
                   for kind, *rest in events)
    assert not any("information_schema.TABLES" in event[1] or "FORCE INDEX" in event[1]
                   for event in events if event[0] == "sql")


def test_mariadb_isolation_helper_refuses_non_mariadb_database_types(monkeypatch):
    _, expected_current = _cas_fixture_states()
    api, _, events = _load_site_extension_api(monkeypatch, expected_current, db_type="postgres")

    with pytest.raises(api.frappe.ValidationError, match="unavailable on database engine postgres"):
        api._mariadb_session_isolation()

    assert not any(kind == "sql" for kind, *rest in events)

class _DriftCleanupSite:
    def __init__(self, current, non_company, *, fail_user_state=False,
                 malformed_user_state=False, fail_non_company=False,
                 malformed_non_company=False, restore_conflict=False):
        self.current = json.loads(json.dumps(current))
        self.non_company = json.loads(json.dumps(non_company))
        self.fail_user_state = fail_user_state
        self.malformed_user_state = malformed_user_state
        self.fail_non_company = fail_non_company
        self.malformed_non_company = malformed_non_company
        self.restore_conflict = restore_conflict
        self.calls = []
        self.restore_calls = 0

    def call(self, method, *, params=None):
        from finance_platform.staging.site import SiteUnavailable

        name = method.rsplit(".", 1)[-1]
        params = dict(params or {})
        self.calls.append((name, params))
        if name == "user_state":
            if self.fail_user_state:
                raise SiteUnavailable("user_state read failed")
            if self.malformed_user_state:
                return {"unexpected-user@example.test": {}}
            return json.loads(json.dumps(self.current))
        if name == "non_company_permissions":
            if self.fail_non_company:
                raise SiteUnavailable("non-Company read failed")
            if self.malformed_non_company:
                return {"unexpected-user@example.test": "malformed"}
            return json.loads(json.dumps(self.non_company))
        if name == "restore_state":
            self.restore_calls += 1
            if self.restore_conflict:
                raise SiteUnavailable("restore_state answered 409: rollback conflict")
            expected = json.loads(params["expected_current"])
            if self.current != expected:
                raise SiteUnavailable("restore_state answered 409: rollback conflict")
            self.current = json.loads(params["state"])
            return {"restored": json.loads(json.dumps(self.current))}
        raise AssertionError(f"unexpected cleanup endpoint: {name}")


def _drift_cleanup_fixture(**site_options):
    from tests.integration.test_frappe_site_contract import _restore_original_from_known_test_states

    original, applied_state = _cas_fixture_states()
    agency, customer = sorted(original)
    non_company = {
        agency: [{
            "name": "UP-REGION-AGENCY",
            "user": agency,
            "allow": "Territory",
            "for_value": "North",
            "apply_to_all_doctypes": 1,
            "applicable_for": None,
            "is_default": 0,
            "hide_descendants": 1,
        }],
        customer: [],
    }
    site = _DriftCleanupSite(applied_state, non_company, **site_options)
    return (
        _restore_original_from_known_test_states,
        site,
        original,
        [original, applied_state],
        non_company,
        json.dumps([agency, customer]),
    )


def test_live_cleanup_restores_only_an_exact_recorded_test_state():
    cleanup, site, original, known, non_company, users_json = _drift_cleanup_fixture()

    cleanup(site, users_json, original, known, non_company)

    assert site.current == original
    assert site.non_company == non_company
    assert site.restore_calls == 1
    assert [name for name, _ in site.calls].count("restore_state") == 1


def test_live_cleanup_treats_the_original_state_as_a_no_op():
    cleanup, site, original, known, non_company, users_json = _drift_cleanup_fixture()
    site.current = json.loads(json.dumps(original))

    cleanup(site, users_json, original, known, non_company)

    assert site.current == original
    assert site.restore_calls == 0
    assert "restore_state" not in [name for name, _ in site.calls]


@pytest.mark.parametrize("drift", ["role", "company_identity", "company_value"])
def test_live_cleanup_refuses_unknown_company_state_drift_without_restore(drift):
    from finance_platform.staging.site import SiteUnavailable

    cleanup, site, original, known, non_company, users_json = _drift_cleanup_fixture()
    agency = sorted(original)[0]
    if drift == "role":
        site.current[agency]["roles"] = ["Accounts User", "Stock User"]
    elif drift == "company_identity":
        site.current[agency]["company_permissions"][0]["name"] = "UP-UNKNOWN-IDENTITY"
    else:
        site.current[agency]["company_permissions"][0]["for_value"] = "Gamma Trading"

    with pytest.raises(SiteUnavailable, match="do not match any state explicitly recorded"):
        cleanup(site, users_json, original, known, non_company)

    assert site.restore_calls == 0
    assert "restore_state" not in [name for name, _ in site.calls]


def test_live_cleanup_refuses_non_company_permission_drift_without_restore():
    from finance_platform.staging.site import SiteUnavailable

    cleanup, site, original, known, non_company, users_json = _drift_cleanup_fixture()
    agency = sorted(original)[0]
    site.non_company[agency][0]["for_value"] = "South"

    with pytest.raises(SiteUnavailable, match="non-Company User Permission records drifted"):
        cleanup(site, users_json, original, known, non_company)

    assert site.restore_calls == 0
    assert "restore_state" not in [name for name, _ in site.calls]


@pytest.mark.parametrize(
    "site_options,reason",
    [
        ({"fail_user_state": True}, "current Site permissions could not be established"),
        ({"malformed_user_state": True}, "current Site permissions could not be established"),
        ({"fail_non_company": True}, "current Site permissions could not be established"),
        ({"malformed_non_company": True}, "current Site permissions could not be established"),
    ],
)
def test_live_cleanup_refuses_failed_or_malformed_reads_without_restore(site_options, reason):
    from finance_platform.staging.site import SiteUnavailable

    cleanup, site, original, known, non_company, users_json = _drift_cleanup_fixture(**site_options)

    with pytest.raises(SiteUnavailable, match=reason):
        cleanup(site, users_json, original, known, non_company)

    assert site.restore_calls == 0
    assert "restore_state" not in [name for name, _ in site.calls]


def test_live_cleanup_does_not_report_success_when_allowed_state_cas_conflicts():
    from finance_platform.staging.site import SiteUnavailable

    cleanup, site, original, known, non_company, users_json = _drift_cleanup_fixture(
        restore_conflict=True
    )

    with pytest.raises(SiteUnavailable, match="cleanup refused: compare-and-swap restoration conflicted"):
        cleanup(site, users_json, original, known, non_company)

    assert site.restore_calls == 1
    assert site.current != original
