"""The activation's console programs, executed against a scripted Frappe.

The deployment's own programs - the setup-wizard completion, the integration-account stage and
the credential stage - are extracted from `deploy/agency-site/provision.sh` and executed here
against a scripted `frappe` module that records every operation. The programs' safety is their
order of operations and their refusals, so the tests run the programs themselves instead of
asserting that strings appear in the script: what the wizard is asked to carry, that a partial
setup never receives a second Company, that adoption never removes a role, that credentials are
generated once and never rotated silently, and that no secret ever reaches stdout.

These are program-contract tests, not live Frappe acceptance: the scripted module stands in for
the framework. The wizard completion API, `generate_keys` and the permission model were traced
from the pinned Frappe/ERPNext sources; proving them against the real apps remains the live
Agency Site acceptance.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
AGENCY = REPO / "deploy" / "agency-site"
PROVISION = (AGENCY / "provision.sh").read_text(encoding="utf-8")

COMPANY = "Agency Studio LLC"
WIZARD_INPUTS = {
    "AGENCY_ERPNext_COMPANY": COMPANY,
    "AGENCY_COMPANY_ABBR": "ASL",
    "AGENCY_COMPANY_COUNTRY": "Egypt",
    "AGENCY_COMPANY_CURRENCY": "EGP",
    "AGENCY_CHART_OF_ACCOUNTS": "Standard",
    "AGENCY_FY_START_DATE": "2026-01-01",
    "AGENCY_FY_END_DATE": "2026-12-31",
    "AGENCY_TIMEZONE": "Africa/Cairo",
    "AGENCY_LANGUAGE": "English",
}
INTEGRATION_USER = "finplat-agency@agency.example.test"
FIRST_NAME = "Finance Platform"
ROLE = "Agency Platform Integration"

#: The exact DocType permissions the integration role is granted, in the program's order.
REQUIRED_PERMISSIONS = (
    ("Customer", "read"),
    ("Customer", "write"),
    ("CRM Deal", "read"),
    ("Company", "read"),
    ("ERPNext CRM Settings", "read"),
    ("CRM Settings", "read"),
)


def program_of(function_name: str) -> str:
    """One console program, extracted from its named bash function."""
    body = PROVISION.split(f"{function_name}() {{", 1)[1]
    match = re.search(r"console <<'PY'\n(?P<body>.*?)\nPY\n", body, re.DOTALL)
    assert match is not None, f"{function_name} must run one console program"
    return match.group("body")


WIZARD_PROGRAM = program_of("complete_agency_setup")
USER_PROGRAM = program_of("configure_integration_user")
CREDENTIALS_PROGRAM = program_of("configure_integration_credentials")


def run_program(program: str, fake_frappe: types.ModuleType, environ: dict[str, str]) -> tuple[str, BaseException | None]:
    """Execute one console program against a scripted frappe, capturing its stdout."""
    backup = dict(os.environ)
    os.environ.update(environ)
    output = io.StringIO()
    previous_frappe = sys.modules.get("frappe")
    previous_permissions = sys.modules.get("frappe.permissions")
    sys.modules["frappe"] = fake_frappe
    permissions = getattr(fake_frappe, "permissions", None)
    fake_frappe.__path__ = []
    if permissions is not None:
        permissions.__path__ = []
        sys.modules["frappe.permissions"] = permissions
    try:
        with redirect_stdout(output):
            exec(compile(program, "<activation program>", "exec"), {"__name__": "activation"})
    except BaseException as exc:  # noqa: BLE001 - the test reports the refusal it produced
        return output.getvalue(), exc
    finally:
        if previous_frappe is None:
            sys.modules.pop("frappe", None)
        else:
            sys.modules["frappe"] = previous_frappe
        if previous_permissions is None:
            sys.modules.pop("frappe.permissions", None)
        else:
            sys.modules["frappe.permissions"] = previous_permissions
        os.environ.clear()
        os.environ.update(backup)
    return output.getvalue(), None


# -- the scripted Frappe for the wizard program -------------------------------------


class FakeWizardFrappe:
    def __init__(
        self,
        *,
        setup_complete: bool,
        companies: dict[str, dict[str, str]],
        fiscal_years: list[dict[str, str]],
    ) -> None:
        self.setup_complete = setup_complete
        self.companies = companies
        self.fiscal_years = fiscal_years
        self.ops: list[tuple[object, ...]] = []
        self.wizard_args: dict[str, object] | None = None

    def module(self) -> types.ModuleType:
        site = self

        def is_setup_complete():
            site.ops.append(("is_setup_complete",))
            return site.setup_complete

        def get_all(doctype, fields=None, filters=None, limit=None, **kw):
            site.ops.append(("get_all", doctype))
            if doctype == "Company":
                return [{"name": name} for name in site.companies]
            if doctype == "Fiscal Year":
                return [{"name": "FY"}] if site.fiscal_years else []
            raise AssertionError(f"unexpected get_all: {doctype}")

        def get_value(doctype, name, field, as_dict=False):
            site.ops.append(("get_value", doctype, name))
            if doctype == "Company":
                if name not in site.companies:
                    return None
                if as_dict:
                    return dict(site.companies[name])
                return None
            raise AssertionError(f"unexpected get_value: {doctype}, {name}")

        def get_attr(path):
            site.ops.append(("get_attr", path))
            if path == "frappe.desk.page.setup_wizard.setup_wizard.setup_complete":

                def complete_wizard(args):
                    site.wizard_args = dict(args)
                    site.ops.append(("setup_complete", dict(args)))
                    # The real wizard marks the installed apps' setup complete: the fake models
                    # that too, so the post-verification sees the state the wizard left.
                    site.setup_complete = True
                    # The real wizard's company stage creates the Company: the fake models that
                    # so the post-verification can fail on later facts (the fiscal year).
                    site.companies = {
                        str(args.get("company_name")): company_row(
                            abbr=str(args.get("company_abbr")),
                            default_currency=str(args.get("currency")),
                            country=str(args.get("country")),
                        )
                    }
                    return {"status": "ok"}

                return complete_wizard
            raise AssertionError(f"unexpected get_attr: {path}")

        module = types.ModuleType("frappe")
        module.is_setup_complete = is_setup_complete
        module.get_all = get_all
        module.get_attr = get_attr
        module.db = types.SimpleNamespace(commit=lambda: site.ops.append(("commit",)), get_value=get_value)
        return module


def run_wizard(
    *,
    setup_complete: bool,
    companies: dict[str, dict[str, str]],
    fiscal_years: list[dict[str, str]] | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[list[tuple[object, ...]], BaseException | None, str]:
    frappe_site = FakeWizardFrappe(
        setup_complete=setup_complete,
        companies=companies,
        fiscal_years=[{"year": "FY 2026"}] if fiscal_years is None else fiscal_years,
    )
    output, error = run_program(
        WIZARD_PROGRAM, frappe_site.module(), dict(WIZARD_INPUTS) if environ is None else environ
    )
    return frappe_site.ops, error, output


def company_row(**overrides: str) -> dict[str, str]:
    row = {"abbr": "ASL", "default_currency": "EGP", "country": "Egypt"}
    row.update(overrides)
    return row


def test_the_wizard_completion_carries_exactly_the_operator_input() -> None:
    ops, error, _output = run_wizard(setup_complete=False, companies={})
    assert error is None, error
    call = next(op for op in ops if op[0] == "setup_complete")
    assert call[1] == {
        "language": "English",
        "country": "Egypt",
        "timezone": "Africa/Cairo",
        "currency": "EGP",
        "company_name": COMPANY,
        "company_abbr": "ASL",
        "chart_of_accounts": "Standard",
        "fy_start_date": "2026-01-01",
        "fy_end_date": "2026-12-31",
    }
    # The wizard ran, its result was committed, and only then was the Company verified.
    assert ops.index(call) < ops.index(("commit",))
    assert any(op[0] == "get_value" and op[1] == "Company" for op in ops)


def test_a_missing_explicit_company_configuration_is_refused_before_the_wizard() -> None:
    environ = dict(WIZARD_INPUTS)
    environ.pop("AGENCY_COMPANY_ABBR")
    environ.pop("AGENCY_FY_END_DATE")
    ops, error, _output = run_wizard(
        setup_complete=False, companies={}, environ=environ
    )
    assert error is not None
    assert "AGENCY_COMPANY_ABBR" in str(error) and "AGENCY_FY_END_DATE" in str(error)
    assert "No default is invented" in str(error)
    assert all(op[0] != "setup_complete" for op in ops)


def test_an_invalid_fiscal_date_is_refused_before_the_wizard() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_FY_START_DATE"] = "01-01-2026"
    ops, error, _output = run_wizard(setup_complete=False, companies={}, environ=environ)
    assert error is not None
    assert "YYYY-MM-DD" in str(error)
    assert all(op[0] != "setup_complete" for op in ops)


def test_a_completed_site_with_the_correct_company_is_accepted_idempotently() -> None:
    for _ in range(2):
        ops, error, output = run_wizard(
            setup_complete=True, companies={COMPANY: company_row()}
        )
        assert error is None, error
        assert "PASS ERPNext initial setup is complete" in output
        # Verification only: the wizard was never invoked.
        assert all(op[0] != "setup_complete" for op in ops)
        assert all(op[0] != "commit" for op in ops)


def test_a_completed_site_with_conflicting_company_settings_fails_without_overwrite() -> None:
    ops, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(default_currency="USD")},
    )
    assert error is not None
    assert "default_currency" in str(error)
    assert "never overwrites" in str(error)
    # Nothing was written at all: no wizard, no commit.
    assert all(op[0] != "setup_complete" for op in ops)
    assert all(op[0] != "commit" for op in ops)


def test_an_incomplete_setup_with_an_existing_company_never_receives_a_second_one() -> None:
    ops, error, _output = run_wizard(
        setup_complete=False, companies={"Some Existing Company": company_row()}
    )
    assert error is not None
    assert "could create a second one" in str(error)
    assert all(op[0] != "setup_complete" for op in ops)


def test_a_site_with_two_companies_is_refused_before_anything_runs() -> None:
    ops, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(), "Another": company_row()},
    )
    assert error is not None
    assert "more than one Company" in str(error)
    assert all(op[0] != "setup_complete" for op in ops)


def test_a_failed_post_setup_verification_blocks_activation() -> None:
    # The wizard runs, creates the Company, but the Site answers no fiscal year afterwards:
    # the post-verification refuses instead of reporting activation success.
    environ = dict(WIZARD_INPUTS)
    frappe_site = FakeWizardFrappe(setup_complete=False, companies={}, fiscal_years=[])
    output, error = run_program(WIZARD_PROGRAM, frappe_site.module(), environ)
    assert error is not None
    assert "fiscal year" in str(error)
    assert "PASS" not in output


def test_the_wizard_result_that_is_not_ok_is_refused() -> None:
    frappe_site = FakeWizardFrappe(setup_complete=False, companies={}, fiscal_years=[{"year": "FY"}])

    module = frappe_site.module()

    def refusing_wizard(args):
        return {"status": "failed"}

    module.get_attr = lambda path: refusing_wizard  # noqa: E731 - scripted refusal
    output, error = run_program(WIZARD_PROGRAM, module, dict(WIZARD_INPUTS))
    assert error is not None
    assert "did not report success" in str(error)


# -- the scripted Frappe for the integration-account program ------------------------


class FakeAccountDocument:
    def __init__(self, values: dict[str, object], site: "FakeAccountFrappe | None" = None) -> None:
        self.__dict__.update(values)
        # Frappe child-table rows answer attribute access; the fake stores them as namespaces so
        # the programs' `row.role` reads work exactly as they do against the real framework.
        rows = getattr(self, "roles", None)
        if isinstance(rows, list):
            setattr(
                self,
                "roles",
                [
                    SimpleNamespace(**row) if isinstance(row, dict) else row
                    for row in rows
                ],
            )
        self._site = site
        self.saved = False

    def get(self, field):
        return getattr(self, field, None)

    def append(self, field, value):
        rows = getattr(self, field, None) or []
        if isinstance(value, dict):
            value = SimpleNamespace(**value)
        rows.append(value)
        setattr(self, field, rows)

    def insert(self):
        site = self._site
        if site is not None:
            site.ops.append(("insert", self.doctype, getattr(self, "email", None) or getattr(self, "role_name", None)))
            if self.doctype == "User":
                site.users[str(self.email)] = self
            elif self.doctype == "Role":
                site.roles.add(str(self.role_name))
        return self

    def save(self):
        self.saved = True
        site = self._site
        if site is not None:
            site.ops.append(("save", self.doctype, getattr(self, "email", None)))
        return self


class FakeAccountFrappe:
    def __init__(
        self,
        *,
        existing_user: FakeAccountDocument | None = None,
        permission_answers: dict[tuple[str, str], bool] | None = None,
    ) -> None:
        self.users: dict[str, FakeAccountDocument] = {}
        if existing_user is not None:
            self.users[str(existing_user.email)] = existing_user
        self.roles: set[str] = set()
        self.permission_answers = dict(
            {permission: True for permission in REQUIRED_PERMISSIONS}
            if permission_answers is None
            else permission_answers
        )
        self.ops: list[tuple[object, ...]] = []
        self.added_permissions: list[tuple[str, str, str]] = []
        self.deployment_users: tuple[str, ...] = ()

    def module(self) -> types.ModuleType:
        site = self

        def exists(doctype, name):
            site.ops.append(("exists", doctype, name))
            if doctype == "Role":
                return name in site.roles
            if doctype == "User":
                return name in site.users
            return False

        def get_doc(*args, **kwargs):
            if len(args) == 1 and isinstance(args[0], dict):
                document = FakeAccountDocument(args[0], site)
                return document
            doctype, name = args[0], args[1]
            site.ops.append(("get_doc", doctype, name))
            return site.users[name]

        def get_value(doctype, name, field, as_dict=False):
            site.ops.append(("get_value", doctype, name, field))
            user = site.users.get(name)
            if user is None:
                return None
            if isinstance(field, tuple):
                return {key: getattr(user, key, None) for key in field}
            return getattr(user, field, None)

        def has_permission(doctype, permission_type, user=None, doc=None, **kw):
            site.ops.append(("has_permission", doctype, permission_type, user))
            return bool(site.permission_answers.get((doctype, permission_type), False))

        module = types.ModuleType("frappe")
        module.db = types.SimpleNamespace(exists=exists, get_value=get_value, commit=lambda: site.ops.append(("commit",)))
        module.get_doc = get_doc
        module.has_permission = has_permission
        module.conf = SimpleNamespace(get=lambda key: site.deployment_users if key == "finance_platform_staging_deployment_users" else None)
        module.flags = SimpleNamespace(mute_emails=False)
        module.clear_cache = lambda: site.ops.append(("clear_cache",))

        permissions_module = types.ModuleType("frappe.permissions")
        permissions_module.add_permission = (
            lambda doctype, role, ptype=None, permlevel=0: site.added_permissions.append((doctype, role, str(ptype)))
        )
        module.permissions = permissions_module
        return module


def user_document(*, roles: list[str] | None = None, enabled: int = 1, user_type: str = "System User") -> FakeAccountDocument:
    return FakeAccountDocument(
        {
            "doctype": "User",
            "email": INTEGRATION_USER,
            "first_name": FIRST_NAME,
            "enabled": enabled,
            "user_type": user_type,
            "roles": [SimpleNamespace(role=role) for role in (roles or [])],
        },
        None,
    )


def run_user_program(
    frappe_site: FakeAccountFrappe,
    *,
    adopt: str = "0",
    first_name: str = FIRST_NAME,
) -> tuple[str, BaseException | None]:
    return run_program(
        USER_PROGRAM,
        frappe_site.module(),
        {
            "AGENCY_INTEGRATION_USER": INTEGRATION_USER,
            "AGENCY_INTEGRATION_USER_FIRST_NAME": first_name,
            "AGENCY_ADOPT_INTEGRATION_USER": adopt,
        },
    )


def test_the_integration_account_is_created_once_with_the_dedicated_role() -> None:
    site = FakeAccountFrappe()
    output, error = run_user_program(site)
    assert error is None, error
    assert ("insert", "User", INTEGRATION_USER) in site.ops
    created = [
        op for op in site.ops if op[0] == "insert" and op[1] == "User"
    ]
    assert len(created) == 1
    assert f"PASS integration account {INTEGRATION_USER} created" in output
    assert "api_key present: False" in output


def test_a_rerun_with_the_account_present_verifies_without_creating_again() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=[ROLE]))
    site.roles = {ROLE}
    output, error = run_user_program(site)
    assert error is None, error
    assert f"PASS integration account {INTEGRATION_USER} verified" in output
    assert ("insert", "User", INTEGRATION_USER) not in site.ops
    assert ("insert", "Role", ROLE) not in site.ops


def test_the_role_and_exactly_the_required_permissions_are_granted() -> None:
    site = FakeAccountFrappe()
    _output, error = run_user_program(site)
    assert error is None, error
    assert site.added_permissions == [
        (doctype, ROLE, permission_type) for doctype, permission_type in REQUIRED_PERMISSIONS
    ]


def test_protected_identities_are_refused_as_integration_accounts() -> None:
    for protected in ("Administrator", "Guest", "frappe"):
        site = FakeAccountFrappe()
        _output, error = run_program(
            USER_PROGRAM,
            site.module(),
            {
                "AGENCY_INTEGRATION_USER": protected,
                "AGENCY_INTEGRATION_USER_FIRST_NAME": FIRST_NAME,
                "AGENCY_ADOPT_INTEGRATION_USER": "0",
            },
        )
        assert error is not None
        assert "protected system identity" in str(error)


def test_a_deployment_principal_is_refused_and_stays_disjoint() -> None:
    site = FakeAccountFrappe()
    site.deployment_users = (INTEGRATION_USER,)
    _output, error = run_user_program(site)
    assert error is not None
    assert "disjoint" in str(error)


def test_an_existing_account_without_the_role_is_adopted_only_explicitly() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=["Sales User"]))
    _output, error = run_user_program(site, adopt="0")
    assert error is not None
    assert "AGENCY_ADOPT_INTEGRATION_USER=1" in str(error)
    # Nothing was changed by the refusal.
    assert site.users[INTEGRATION_USER].saved is False


def test_adoption_adds_only_the_integration_role_and_preserves_unrelated_ones() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=["Sales User"]))
    site.roles = {ROLE}
    output, error = run_user_program(site, adopt="1")
    assert error is None, error
    roles = [row.role for row in site.users[INTEGRATION_USER].roles]
    assert roles == ["Sales User", ROLE]
    assert f"PASS integration account {INTEGRATION_USER} adopted" in output


def test_an_account_holding_a_privileged_role_is_a_reported_conflict() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=["System Manager"]))
    _output, error = run_user_program(site, adopt="1")
    assert error is not None
    assert "System Manager" in str(error)
    assert site.users[INTEGRATION_USER].saved is False


def test_an_existing_account_that_is_not_an_enabled_system_user_is_refused() -> None:
    site = FakeAccountFrappe(existing_user=user_document(enabled=0))
    _output, error = run_user_program(site, adopt="1")
    assert error is not None
    assert "enabled System User" in str(error)


def test_creation_requires_the_explicit_account_profile_field() -> None:
    site = FakeAccountFrappe()
    _output, error = run_user_program(site, first_name="")
    assert error is not None
    assert "AGENCY_INTEGRATION_USER_FIRST_NAME" in str(error)
    assert ("insert", "User", INTEGRATION_USER) not in site.ops


def test_missing_permissions_fail_the_activation_stage() -> None:
    answers = {permission: True for permission in REQUIRED_PERMISSIONS}
    answers[("Customer", "write")] = False
    site = FakeAccountFrappe(permission_answers=answers)
    _output, error = run_user_program(site)
    assert error is not None
    assert "Customer.write" in str(error)


def test_the_persisted_roles_and_permissions_are_verified_through_the_framework() -> None:
    site = FakeAccountFrappe()
    _output, error = run_user_program(site)
    assert error is None, error
    asked = {
        (op[1], op[2]) for op in site.ops if op[0] == "has_permission"
    }
    assert set(REQUIRED_PERMISSIONS) <= asked
    assert (op for op in site.ops if op[0] == "clear_cache")


# -- the scripted Frappe for the credentials program --------------------------------


class FakeCredentialsFrappe:
    def __init__(self, *, existing_key: str | None = None, persist_key: str | None = None) -> None:
        self.persisted = existing_key
        self.persist_override = persist_key
        self.ops: list[tuple[object, ...]] = []
        self.generated_for: list[str] = []
        self.users = {INTEGRATION_USER: True}

    def module(self) -> types.ModuleType:
        site = self

        def exists(doctype, name):
            site.ops.append(("exists", doctype, name))
            return doctype == "User" and name in site.users

        def get_value(doctype, name, field):
            site.ops.append(("get_value", doctype, name, field))
            if field == "api_key":
                return site.persisted
            return None

        def get_attr(path):
            site.ops.append(("get_attr", path))
            if path == "frappe.core.doctype.user.user.generate_keys":

                def generate_keys(user):
                    site.generated_for.append(user)
                    site.persisted = (
                        "the-new-api-key" if site.persist_override is None else site.persist_override
                    )
                    return {"api_key": "the-new-api-key", "api_secret": "the-new-api-secret"}

                return generate_keys
            raise AssertionError(f"unexpected get_attr: {path}")

        module = types.ModuleType("frappe")
        module.db = types.SimpleNamespace(
            exists=exists,
            get_value=get_value,
            commit=lambda: site.ops.append(("commit",)),
        )
        module.get_attr = get_attr
        return module


def run_credentials_program(
    frappe_site: FakeCredentialsFrappe,
    *,
    handoff: str | None,
    rotate: str = "0",
) -> tuple[str, BaseException | None]:
    environ = {"AGENCY_INTEGRATION_USER": INTEGRATION_USER, "AGENCY_ROTATE_INTEGRATION_CREDENTIALS": rotate}
    if handoff is not None:
        environ["AGENCY_CREDENTIAL_HANDOFF_FILE"] = handoff
    return run_program(CREDENTIALS_PROGRAM, frappe_site.module(), environ)


def test_a_first_generation_uses_the_pinned_api_and_writes_the_restricted_handoff(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key=None)
    handoff = tmp_path / "agency-integration-credential.json"
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is None, error
    assert site.generated_for == [INTEGRATION_USER]
    assert stat_mode(handoff) == 0o600
    pair = json.loads(handoff.read_text(encoding="utf-8"))
    assert pair == {"api_key": "the-new-api-key", "api_secret": "the-new-api-secret"}
    # Nothing printed carries the secret, and the handoff line names the mode.
    assert "the-new-api-secret" not in output
    assert "the-new-api-key" not in output
    assert "mode 0600" in output
    assert "generated" in output


def stat_mode(path: Path) -> int:
    import stat

    return stat.S_IMODE(path.stat().st_mode)


def test_a_rerun_with_an_existing_key_never_rotates_silently(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is None, error
    assert site.generated_for == []
    assert "already configured" in output
    assert "no rotation was performed" in output


def test_rotation_happens_only_on_the_explicit_request(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    output, error = run_credentials_program(site, handoff=str(handoff), rotate="1")
    assert error is None, error
    assert site.generated_for == [INTEGRATION_USER]
    assert "rotated" in output
    assert json.loads(handoff.read_text(encoding="utf-8"))["api_key"] == "the-new-api-key"


def test_generation_without_a_handoff_path_is_refused() -> None:
    site = FakeCredentialsFrappe(existing_key=None)
    _output, error = run_credentials_program(site, handoff=None)
    assert error is not None
    assert "AGENCY_CREDENTIAL_HANDOFF_FILE" in str(error)
    assert site.generated_for == []


def test_a_generation_the_site_did_not_persist_is_never_reported_as_delivered(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key=None, persist_key="something-else")
    handoff = tmp_path / "agency-integration-credential.json"
    _output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "did not persist" in str(error)
    # The handoff file was never written for a credential the Site did not keep.
    assert not handoff.exists()


def test_a_lingering_handoff_file_is_reported_as_an_operator_action(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text("{}", encoding="utf-8")
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is None, error
    assert "still present" in output


# -- the deployment script's own boundaries ------------------------------------------


def test_the_credential_stage_never_accepts_a_handoff_inside_the_repository_or_bench() -> None:
    script = PROVISION
    assert '"$AGENCY_CREDENTIAL_HANDOFF_FILE" == "$REPO_ROOT"/*' in script
    assert '"$AGENCY_CREDENTIAL_HANDOFF_FILE" == "$BENCH_PATH"/*' in script
    assert "must be an absolute path" in script
    # No credential value is ever interpolated into a shell command line.
    assert "set-config" not in script.split("configure_integration_credentials() {", 1)[1].split("\n}\n", 1)[0]


def test_the_activation_stages_never_create_directories_or_drop_databases() -> None:
    assert "mkdir" not in PROVISION.split("complete_agency_setup() {", 1)[1]
    assert "drop-database" not in PROVISION
    assert "reset-password" not in PROVISION
    # Only the script's own disposable extension staging directory is ever removed.
    assert PROVISION.count("rm -rf") == 2
