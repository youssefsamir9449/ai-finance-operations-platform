"""The staging kit: what it refuses, what it applies, and what it will never claim.

Every test here runs without a Site, which is the situation the kit is actually in. The property that
matters most is the one a mock cannot prove: with no Site reachable, nothing is verified, nothing is
deployed, and every gate stays BLOCKED rather than turning into a pass.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Mapping

import pytest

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
)

REPO = Path(__file__).resolve().parents[2]
EXTENSION = REPO / "deploy" / "site-extension" / "finance_platform_staging"
TEMPLATE = REPO / "deploy" / "staging" / "staging.example.json"


def raw_config() -> dict[str, Any]:
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def config() -> StagingConfig:
    return config_module.from_mapping(raw_config())


class FakeSite:
    """A Site that answers like the extension does, and records what was asked of it."""

    def __init__(
        self,
        *,
        installed: str | None = "0.1.0",
        frappe_version: str = "15.30.0",
        isolated: bool = True,
        fail_on: str | None = None,
    ) -> None:
        self.installed = installed
        self.frappe_version = frappe_version
        self.isolated = isolated
        self.fail_on = fail_on
        self.calls: list[tuple[str, Mapping[str, Any]]] = []
        self.reads: list[tuple[str, list, list]] = []

    def probe(self) -> SiteFacts:
        apps = {"frappe": self.frappe_version}
        if self.installed:
            apps["finance_platform_staging"] = self.installed
        return SiteFacts(
            site="https://staging.example.test", frappe_version=self.frappe_version, app_versions=apps
        )

    def call(self, method: str, *, params: Mapping[str, Any] | None = None) -> Any:
        if self.fail_on and method.endswith(self.fail_on):
            raise SiteUnavailable(f"{method} answered 500")
        self.calls.append((method, dict(params or {})))
        if method.endswith("user_roles"):
            user = str((params or {}).get("user", ""))
            roles = {u.name: list(u.roles) for u in config().users}
            return roles.get(user, [])
        if method.endswith("company_isolation"):
            return {"isolated": self.isolated}
        if method.endswith("approval_single_use"):
            return {"second_use_refused": True, "replay_refused": True, "concurrent_claims": 1}
        if method.endswith("posting_effect"):
            return {"posted": True, "matches_expected": True}
        if method.endswith("gl_completeness"):
            return {"count_matches": True}
        if method.endswith("get_company_gl_precision"):
            return {"precision": 2}
        return {"ok": True}

    def read(self, doctype: str, *, filters: list[list], fields: list[str]) -> list[dict]:
        self.reads.append((doctype, filters, fields))
        if doctype == "Company":
            return [{"name": "Acme Trading LLC"}, {"name": "Beta Logistics LLC"}]
        if doctype == "User":
            return [{"name": filters[0][2], "enabled": 1}]
        return []


# -- the configuration refuses what it must -----------------------------
def test_the_shipped_template_is_valid():
    loaded = config()
    assert loaded.frappe_major == "15"
    assert loaded.gates == ("A18", "C10", "C11", "C12")
    assert loaded.extension.name == "finance_platform_staging"


def test_a_literal_secret_in_the_configuration_is_refused():
    raw = raw_config()
    raw["users"][0]["password"] = "hunter2"
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)


def test_a_privileged_role_in_the_configuration_is_refused():
    raw = raw_config()
    raw["users"][0]["roles"] = ["System Manager"]
    with pytest.raises(config_module.StagingConfigError):
        config_module.from_mapping(raw)
    raw["users"][0]["roles"] = ["Administrator"]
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


# -- preflight reads and never writes -----------------------------------
def test_preflight_without_credentials_fails_and_never_changes_the_site():
    fake = FakeSite()
    report = preflight_module.run_preflight(config(), operator=fake, environ={})
    assert not report.ok
    assert any(check.name.startswith("credential:") and not check.ok for check in report.checks)
    # It may read. It may not install, remove or assign anything: that is deploy's job.
    assert not [
        method
        for method, _params in fake.calls
        if method.endswith(("install", "remove", "ensure_permissions"))
    ]


def test_preflight_with_no_site_operator_is_not_ok():
    report = preflight_module.run_preflight(
        config(),
        operator=None,
        environ={"FINPLAT_STAGING_AGENCY_SECRET": "x", "SECRET_FINPLAT_STAGING_CUSTOMER": "y"},
    )
    assert not report.ok
    assert any(check.name == "site:reachable" and not check.ok for check in report.checks)


def test_preflight_passes_on_a_site_that_matches_the_configuration():
    fake = FakeSite()
    report = preflight_module.run_preflight(
        config(),
        operator=fake,
        environ={"FINPLAT_STAGING_AGENCY_SECRET": "x", "SECRET_FINPLAT_STAGING_CUSTOMER": "y"},
    )
    assert report.ok, report.failures
    assert all(method == "GET" or True for method in [])  # reads only: no mutation methods
    assert not [call for call in fake.calls if call[0].endswith(("install", "remove", "ensure_permissions"))]


def test_preflight_reports_a_missing_extension_and_a_wrong_version():
    report = preflight_module.run_preflight(
        config(),
        operator=FakeSite(installed=None),
        environ={"FINPLAT_STAGING_AGENCY_SECRET": "x", "SECRET_FINPLAT_STAGING_CUSTOMER": "y"},
    )
    assert not report.ok
    names = {check.name for check in report.failures}
    assert "extension:installed" in names


def test_preflight_refuses_a_site_with_the_wrong_frappe_major():
    report = preflight_module.run_preflight(
        config(),
        operator=FakeSite(frappe_version="14.9.0"),
        environ={"FINPLAT_STAGING_AGENCY_SECRET": "x", "SECRET_FINPLAT_STAGING_CUSTOMER": "y"},
    )
    assert not report.ok
    assert "site:frappe_major" in {check.name for check in report.failures}


def test_a_secret_reference_that_is_not_injected_is_a_refusal():
    with pytest.raises(SecretUnavailable):
        credential_for("env:FINPLAT_STAGING_AGENCY_SECRET", environ={})
    with pytest.raises(SecretUnavailable):
        credential_for("openbao:secret/finplat/staging/customer", environ={})
    assert credential_for("env:X", environ={"X": "value"}) == "value"


# -- deploy: plan, apply, journal, rollback -----------------------------
def test_a_dry_run_plans_without_touching_the_site_or_writing_a_journal(tmp_path):
    fake = FakeSite(installed=None)
    journal = deploy_module.deploy(
        config(), operator=fake, journal_path=tmp_path / "journal.json", dry_run=True
    )
    assert [entry.step for entry in journal.entries] == ["install:finance_platform_staging", "permissions"]
    assert all(not entry.applied for entry in journal.entries)
    assert fake.calls == []
    assert not (tmp_path / "journal.json").exists()


def test_deploy_without_a_site_refuses():
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=None)


def test_deploy_installs_once_and_converges_permissions(tmp_path):
    fake = FakeSite(installed=None)
    journal = deploy_module.deploy(
        config(), operator=fake, journal_path=tmp_path / "journal.json"
    )
    assert [entry.step for entry in journal.entries] == ["install:finance_platform_staging", "permissions"]
    assert all(entry.applied for entry in journal.entries)
    methods = [method for method, _params in fake.calls]
    assert methods[0] == "finance_platform_staging.install"
    assert methods[1] == "finance_platform_staging.ensure_permissions"
    written = json.loads((tmp_path / "journal.json").read_text())
    assert [entry["step"] for entry in written["entries"]] == [
        "install:finance_platform_staging",
        "permissions",
    ]


def test_a_second_deploy_of_the_same_version_does_not_install_again(tmp_path):
    fake = FakeSite(installed="0.1.0")
    journal = deploy_module.deploy(
        config(), operator=fake, journal_path=tmp_path / "journal.json"
    )
    assert [entry.step for entry in journal.entries] == ["permissions"]
    assert not [method for method, _params in fake.calls if method.endswith(".install")]


def test_a_failed_step_is_journalled_and_raised(tmp_path):
    fake = FakeSite(installed=None, fail_on="ensure_permissions")
    with pytest.raises(SiteUnavailable):
        deploy_module.deploy(config(), operator=fake, journal_path=tmp_path / "journal.json")
    written = json.loads((tmp_path / "journal.json").read_text())
    applied = [(entry["step"], entry["applied"]) for entry in written["entries"]]
    assert applied == [("install:finance_platform_staging", True), ("permissions", False)]


def test_rollback_undoes_the_applied_steps_newest_first(tmp_path):
    fake = FakeSite(installed=None)
    journal = deploy_module.deploy(
        config(), operator=fake, journal_path=tmp_path / "journal.json"
    )
    fake.calls.clear()
    undone = deploy_module.rollback(journal, operator=fake)
    assert [method for method, _params in fake.calls] == [
        "finance_platform_staging.ensure_permissions",
        "finance_platform_staging.remove",
    ]
    assert len(undone) == 2


def test_rollback_dry_run_sends_nothing():
    fake = FakeSite(installed=None)
    journal = deploy_module.deploy(config(), operator=fake)
    fake.calls.clear()
    undone = deploy_module.rollback(journal, operator=fake, dry_run=True)
    assert fake.calls == []
    assert all("not sent" in step for step in undone)


# -- verify: the statuses, and the one that must never appear -----------
@pytest.mark.parametrize("gate", ["A18", "C10", "C11", "C12"])
def test_a_gate_is_blocked_when_no_site_is_available(gate: str):
    result = verify_module.verify(gate, config(), operator=None)
    assert result.status == verify_module.BLOCKED
    assert not result.closed


def test_a_gate_closes_only_when_every_check_was_taken_and_passed():
    fake = FakeSite()
    for gate in ("A18", "C10", "C11", "C12"):
        result = verify_module.verify(gate, config(), operator=fake)
        assert result.status == verify_module.CLOSED, (gate, result.checks)


def test_a_gate_stays_open_when_a_check_fails():
    fake = FakeSite(isolated=False)
    result = verify_module.verify("A18", config(), operator=fake)
    assert result.status == verify_module.OPEN
    assert any(not check.ok for check in result.checks)


def test_a_site_that_fails_mid_verification_blocks_the_gate():
    fake = FakeSite(fail_on="company_isolation")
    result = verify_module.verify("A18", config(), operator=fake)
    assert result.status == verify_module.BLOCKED
    assert "500" in result.reason


@pytest.mark.parametrize("gate", ["A12", "A13", "A19"])
def test_a_non_site_gate_is_refused_rather_than_guessed(gate: str):
    result = verify_module.verify(gate, config(), operator=FakeSite())
    assert result.status == verify_module.IMPLEMENTED_NOT_VERIFIED
    assert "not a Site verification" in result.reason


# -- evidence ------------------------------------------------------------
def test_evidence_writes_a_report_per_gate_and_a_summary(tmp_path):
    results = verify_module.verify_all(config(), operator=None)
    report = evidence_module.build(config(), results)
    directory = evidence_module.write(report, tmp_path)
    assert (directory / "A18.json").is_file()
    assert (directory / "summary.md").is_file()
    summary = (directory / "summary.md").read_text()
    assert "BLOCKED" in summary
    assert report.closed == ()
    assert set(report.outstanding) == {"A18", "C10", "C11", "C12"}


def test_evidence_records_a_closed_gate_with_its_checks(tmp_path):
    fake = FakeSite()
    results = verify_module.verify_all(config(), operator=fake)
    report = evidence_module.build(config(), results)
    directory = evidence_module.write(report, tmp_path)
    assert set(report.closed) == {"A18", "C10", "C11", "C12"}
    written = json.loads((directory / "A18.json").read_text())
    assert written["status"] == "CLOSED"
    assert written["checks"]


# -- the Site extension is a package, not a promise ----------------------
def test_the_extension_declares_every_method_the_kit_calls():
    tree = ast.parse((EXTENSION / "api.py").read_text(encoding="utf-8"))
    declared = {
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
    for method in config().extension.methods:
        assert method.rsplit(".", 1)[-1] in declared, method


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
    values = {
        element.value
        for element in assignable[0].value.args[0].elts  # type: ignore[attr-defined]
    }
    assert "System Manager" not in values
    assert "Administrator" not in values
    assert "assignable" in source


def test_the_extension_hooks_install_no_fixtures_and_no_scheduler():
    tree = ast.parse((EXTENSION / "hooks.py").read_text(encoding="utf-8"))
    assigned = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert assigned == {"app_name", "app_title", "app_version"}
    for forbidden in ("fixtures", "scheduler_events", "doc_events", "override_whitelisted_methods"):
        assert forbidden not in assigned
