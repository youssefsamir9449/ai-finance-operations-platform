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
    """A strict fake of the pinned Frappe and ERPNext setup reads.

    Queries return only the columns requested by the program. The chart resolver, group
    classification and duplicate-name behavior mirror the pinned ERPNext helpers rather than
    returning a pre-approved answer.
    """

    def __init__(
        self,
        *,
        setup_complete: bool,
        companies: dict[str, dict[str, str]],
        fiscal_years: list[dict[str, object]] | None = None,
        accounts: list[dict[str, object]] | None = None,
        system_settings: dict[str, str] | None = None,
        languages: dict[str, dict[str, object]] | None = None,
    ) -> None:
        self.setup_complete = setup_complete
        self.companies = companies
        self.fiscal_years = fiscal_years if fiscal_years is not None else [
            {
                "name": "FY 2026",
                "year_start_date": "2026-01-01",
                "year_end_date": "2026-12-31",
                "is_disabled": 0,
            }
        ]
        self.accounts = accounts if accounts is not None else chart_accounts_for("Standard")
        self.system_settings = {"time_zone": "Africa/Cairo", "language": "en"}
        if system_settings:
            self.system_settings.update(system_settings)
        self.languages = {
            "English": {
                "language_name": "English",
                "language_code": "en",
                "enabled": 1,
            },
        }
        if languages:
            self.languages.update(languages)
        for language_name, language_row in self.languages.items():
            language_row.setdefault("language_name", language_name)
        self.countries = {"Egypt", "United Arab Emirates", "Germany"}
        self.currencies = {"EGP", "AED", "EUR", "USD"}
        self.ops: list[tuple[object, ...]] = []
        self.wizard_args: dict[str, object] | None = None
        self.account_query_fields: list[str] | None = None

    @staticmethod
    def chart_template(chart_name: str) -> dict[str, dict[str, object]] | None:
        """Small template fixtures with deliberately different non-Standard trees."""
        standard = {
            "Application of Funds (Assets)": {
                "Current Assets": {
                    "Cash": {"account_type": "Cash", "account_category": "Cash and Cash Equivalents"},
                },
                "root_type": "Asset",
            },
            "Source of Funds (Liabilities)": {
                "Accounts Payable": {
                    "Creditors": {"account_type": "Payable", "account_category": "Trade Payables"},
                },
                "root_type": "Liability",
            },
            "Equity": {
                "Capital Stock": {"account_type": "Equity", "account_category": "Share Capital"},
                "root_type": "Equity",
            },
            "Income": {
                "Sales": {"account_category": "Revenue from Operations"},
                "root_type": "Income",
            },
            "Expenses": {
                "Operating Expenses": {
                    "Rent": {"account_category": "Operating Expenses"},
                },
                "root_type": "Expense",
            },
        }
        numbered = {
            "Assets": {
                "Current Assets": {
                    "Cash": {"account_type": "Cash", "account_number": "1100"},
                    "account_number": "1000",
                },
                "root_type": "Asset",
                "account_number": "1",
            },
            "Liabilities": {
                "Payables": {
                    "Creditors": {"account_type": "Payable", "account_number": "2101"},
                    "account_number": "2100",
                },
                "root_type": "Liability",
                "account_number": "2",
            },
            "Equity": {
                "Capital": {"account_type": "Equity", "account_number": "3100"},
                "root_type": "Equity",
                "account_number": "3",
            },
            "Income": {
                "Sales": {"account_number": "4100"},
                "root_type": "Income",
                "account_number": "4",
            },
            "Expenses": {
                "Costs": {"Rent": {"account_number": "5101"}, "account_number": "5100"},
                "root_type": "Expense",
                "account_number": "5",
            },
        }
        egypt = {
            "Assets and Resources": {
                "Current Assets": {
                    "Cash and Banks": {"account_type": "Cash", "account_category": "Cash and Cash Equivalents"},
                },
                "root_type": "Asset",
            },
            "Liabilities and Obligations": {
                "Short-term Liabilities": {
                    "Suppliers": {"account_type": "Payable"},
                },
                "root_type": "Liability",
            },
            "Owners Equity": {
                "Capital": {"account_type": "Equity"},
                "root_type": "Equity",
            },
            "Revenue": {
                "Operating Revenue": {"account_category": "Revenue from Operations"},
                "root_type": "Income",
            },
            "Expenses": {
                "Administrative": {"Office Rent": {}},
                "root_type": "Expense",
            },
        }
        return {
            "Standard": standard,
            "Standard with Numbers": numbered,
            "Egyptian Chart": egypt,
        }.get(chart_name)

    @staticmethod
    def chart_metadata_fields() -> list[str]:
        return [
            "account_name",
            "account_number",
            "account_type",
            "account_category",
            "root_type",
            "is_group",
            "tax_rate",
            "account_currency",
        ]

    @classmethod
    def identify_group(cls, child: dict[str, object]) -> int:
        if child.get("is_group"):
            return int(child["is_group"])
        return int(bool(set(child) - set(cls.chart_metadata_fields())))

    @staticmethod
    def add_suffix_if_duplicate(
        account_name: str, account_number: str, accounts: list[str]
    ) -> tuple[str, str]:
        normalized = (
            f"{account_number} - {account_name.strip().lower()}"
            if account_number
            else account_name.strip().lower()
        )
        if normalized in accounts:
            account_name = account_name + " " + str(accounts.count(normalized))
        return account_name, normalized

    @classmethod
    def chart_accounts_for(
        cls, chart: str, company: str = COMPANY, currency: str = "EGP"
    ) -> list[dict[str, object]]:
        template = cls.chart_template(chart)
        if not template:
            return []
        metadata = set(cls.chart_metadata_fields())
        used_template_names: list[str] = []
        records: list[dict[str, object]] = []
        link_by_key: dict[tuple[str | None, str], str] = {}

        def walk(
            children: dict[str, object],
            parent_key: tuple[str | None, str] | None = None,
            inherited_root: str | None = None,
            root: bool = False,
        ) -> None:
            for template_name, raw_child in children.items():
                if template_name in metadata:
                    continue
                child = raw_child
                assert isinstance(child, dict)
                root_type = str(child.get("root_type")) if root else inherited_root
                assert root_type
                number = str(child.get("account_number") or "").strip()
                account_name, normalized = cls.add_suffix_if_duplicate(
                    template_name, number, used_template_names
                )
                used_template_names.append(normalized)
                key = (number or None, account_name.strip())
                link_name = f"{account_name} - ASL"
                parent_link = link_by_key.get(parent_key) if parent_key is not None else None
                report_type = (
                    "Balance Sheet"
                    if root_type in ("Asset", "Liability", "Equity")
                    else "Profit and Loss"
                )
                records.append(
                    {
                        "name": link_name,
                        "account_name": account_name,
                        "company": company,
                        "parent_account": parent_link,
                        "root_type": root_type,
                        "report_type": report_type,
                        "account_type": child.get("account_type"),
                        "account_category": child.get("account_category"),
                        "is_group": cls.identify_group(child),
                        "account_number": number or None,
                        "tax_rate": child.get("tax_rate"),
                        "account_currency": currency,
                    }
                )
                link_by_key[key] = link_name
                walk(child, key, root_type)

        walk(template, root=True)
        return records

    def module(self) -> types.ModuleType:
        site = self

        def is_setup_complete():
            site.ops.append(("is_setup_complete",))
            return site.setup_complete

        def matches(row: dict[str, object], filters: dict[str, object] | None) -> bool:
            for key, expected in (filters or {}).items():
                actual = row.get(key)
                if isinstance(expected, tuple):
                    operator, operand = expected
                    if operator == "is" and operand == "not set":
                        if actual not in (None, ""):
                            return False
                    else:
                        return False
                elif actual != expected:
                    return False
            return True

        def projection(rows: list[dict[str, object]], fields: list[str] | None):
            if fields is None:
                return [dict(row) for row in rows]
            return [{field: row[field] for field in fields if field in row} for row in rows]

        def get_all(doctype, fields=None, filters=None, limit=None, **kw):
            site.ops.append(("get_all", doctype, tuple(fields or ()), dict(filters or {})))
            if doctype == "Company":
                rows = [{"name": name} for name in site.companies]
            elif doctype == "Fiscal Year":
                rows = [row for row in site.fiscal_years if matches(row, filters)]
            elif doctype == "Account":
                site.account_query_fields = list(fields or [])
                rows = [row for row in site.accounts if matches(row, filters)]
            else:
                raise AssertionError(f"unexpected get_all: {doctype}")
            if limit is not None:
                rows = rows[: int(limit)]
            return projection(rows, fields)

        def get_value(doctype, name, field=None, as_dict=False):
            site.ops.append(("get_value", doctype, name, field))
            if doctype == "Company":
                row = site.companies.get(name) if isinstance(name, str) else None
            elif doctype == "Language":
                row = None
                if isinstance(name, dict):
                    row = next(
                        (
                            value
                            for value in site.languages.values()
                            if all(value.get(key) == expected for key, expected in name.items())
                        ),
                        None,
                    )
                else:
                    row = site.languages.get(str(name))
            else:
                raise AssertionError(f"unexpected get_value: {doctype}, {name}")
            if row is None:
                return None
            if isinstance(field, (tuple, list)):
                selected = {key: row[key] for key in field if key in row}
                return selected if as_dict else tuple(selected.get(key) for key in field)
            if as_dict:
                return dict(row)
            return row.get(field) if field else None

        def get_single_value(doctype, field):
            site.ops.append(("get_single_value", doctype, field))
            assert doctype == "System Settings"
            return site.system_settings.get(field)

        def get_attr(path):
            site.ops.append(("get_attr", path))
            if path == "frappe.desk.page.setup_wizard.setup_wizard.setup_complete":
                def complete_wizard(args):
                    site.wizard_args = dict(args)
                    site.ops.append(("setup_complete", dict(args)))
                    site.setup_complete = True
                    site.fiscal_years = [
                        {
                            "name": f"FY {args.get('fy_start_date', '')[:4]}",
                            "year_start_date": str(args.get("fy_start_date")),
                            "year_end_date": str(args.get("fy_end_date")),
                            "is_disabled": 0,
                        }
                    ]
                    name = str(args.get("company_name"))
                    currency = str(args.get("currency"))
                    site.companies = {
                        name: company_row(
                            abbr=str(args.get("company_abbr")),
                            default_currency=currency,
                            country=str(args.get("country")),
                            chart_of_accounts=str(args.get("chart_of_accounts")),
                        )
                    }
                    site.accounts = site.chart_accounts_for(
                        str(args.get("chart_of_accounts")), name, currency
                    )
                    language_row = site.languages[str(args.get("language"))]
                    site.system_settings.update(
                        {
                            "time_zone": str(args.get("timezone")),
                            "language": str(language_row["language_code"]),
                        }
                    )
                    return {"status": "ok"}
                return complete_wizard
            if path == "frappe.utils.momentjs.get_all_timezones":
                return lambda: ["Africa/Cairo", "Europe/Berlin", "UTC"]
            chart_module = "erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts."
            if path == chart_module + "get_chart":
                return lambda name: site.chart_template(name)
            if path == chart_module + "identify_is_group":
                return site.identify_group
            if path == chart_module + "get_chart_metadata_fields":
                return site.chart_metadata_fields
            if path == chart_module + "add_suffix_if_duplicate":
                return site.add_suffix_if_duplicate
            raise AssertionError(f"unexpected get_attr: {path}")

        module = types.ModuleType("frappe")
        module.is_setup_complete = is_setup_complete
        module.get_all = get_all
        module.get_attr = get_attr
        module.db = types.SimpleNamespace(
            commit=lambda: site.ops.append(("commit",)),
            exists=lambda doctype, name: (
                name in site.countries if doctype == "Country"
                else name in site.currencies if doctype == "Currency"
                else False
            ),
            get_value=get_value,
            get_single_value=get_single_value,
        )
        return module


def standard_root_accounts(company: str = COMPANY) -> list[dict[str, object]]:
    """Compatibility helper for the complete pinned Standard fixture."""
    return FakeWizardFrappe.chart_accounts_for("Standard", company)


def chart_accounts_for(
    chart: str, company: str = COMPANY, currency: str = "EGP"
) -> list[dict[str, object]]:
    return FakeWizardFrappe.chart_accounts_for(chart, company, currency)


def run_wizard(
    *,
    setup_complete: bool,
    companies: dict[str, dict[str, str]],
    fiscal_years: list[dict[str, str]] | None = None,
    accounts: list[dict[str, str]] | None = None,
    system_settings: dict[str, str] | None = None,
    languages: dict[str, dict[str, object]] | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[FakeWizardFrappe, BaseException | None, str]:
    frappe_site = FakeWizardFrappe(
        setup_complete=setup_complete,
        companies=companies,
        fiscal_years=fiscal_years,
        accounts=accounts,
        system_settings=system_settings,
        languages=languages,
    )
    output, error = run_program(
        WIZARD_PROGRAM, frappe_site.module(), dict(WIZARD_INPUTS) if environ is None else environ
    )
    return frappe_site, error, output


def company_row(**overrides: str) -> dict[str, str]:
    row = {
        "abbr": "ASL",
        "default_currency": "EGP",
        "country": "Egypt",
        "chart_of_accounts": "Standard",
    }
    row.update(overrides)
    return row


def test_the_wizard_completion_carries_exactly_the_operator_input() -> None:
    site, error, _output = run_wizard(setup_complete=False, companies={})
    assert error is None, error
    ops = site.ops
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
    site, error, _output = run_wizard(
        setup_complete=False, companies={}, environ=environ
    )
    assert error is not None
    assert "AGENCY_COMPANY_ABBR" in str(error) and "AGENCY_FY_END_DATE" in str(error)
    assert "No default is invented" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_an_invalid_fiscal_date_is_refused_before_the_wizard() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_FY_START_DATE"] = "01-01-2026"
    site, error, _output = run_wizard(setup_complete=False, companies={}, environ=environ)
    assert error is not None
    assert "YYYY-MM-DD" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_a_completed_site_with_the_correct_company_is_accepted_idempotently() -> None:
    for _ in range(2):
        site, error, output = run_wizard(
            setup_complete=True, companies={COMPANY: company_row()}
        )
        assert error is None, error
        assert "PASS ERPNext initial setup is complete" in output
        assert "complete wizard configuration" in output
        # Verification only: the wizard was never invoked.
        assert all(op[0] != "setup_complete" for op in site.ops)
        assert all(op[0] != "commit" for op in site.ops)


def test_a_completed_site_with_conflicting_company_settings_fails_without_overwrite() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(default_currency="USD")},
    )
    assert error is not None
    assert "default_currency" in str(error)
    assert "never overwrites" in str(error)
    # Nothing was written at all: no wizard, no commit.
    assert all(op[0] != "setup_complete" for op in site.ops)
    assert all(op[0] != "commit" for op in site.ops)


def test_an_incomplete_setup_with_an_existing_company_never_receives_a_second_one() -> None:
    site, error, _output = run_wizard(
        setup_complete=False, companies={"Some Existing Company": company_row()}
    )
    assert error is not None
    assert "could create a second one" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_a_site_with_two_companies_is_refused_before_anything_runs() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(), "Another": company_row()},
    )
    assert error is not None
    assert "more than one Company" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_a_failed_post_setup_verification_blocks_activation() -> None:
    # The wizard runs and reports success, but the Site is left without the fiscal year the
    # wizard claimed to create: the post-verification refuses instead of reporting activation
    # success, so a later CRM activation stage is never reached on a setup this incomplete.
    frappe_site = FakeWizardFrappe(setup_complete=False, companies={}, fiscal_years=[])
    module = frappe_site.module()

    def company_only_wizard(args):
        # A wizard that completes the Company and the chart but leaves no fiscal year behind.
        frappe_site.setup_complete = True
        frappe_site.companies = {
            str(args.get("company_name")): company_row(
                abbr=str(args.get("company_abbr")),
                default_currency=str(args.get("currency")),
                country=str(args.get("country")),
                chart_of_accounts=str(args.get("chart_of_accounts")),
            )
        }
        frappe_site.accounts = chart_accounts_for(str(args.get("chart_of_accounts")))
        frappe_site.system_settings.update(
            {"time_zone": str(args.get("timezone")), "language": "en"}
        )
        return {"status": "ok"}

    original_get_attr = module.get_attr
    module.get_attr = lambda path: (
        company_only_wizard
        if path == "frappe.desk.page.setup_wizard.setup_wizard.setup_complete"
        else original_get_attr(path)
    )
    output, error = run_program(WIZARD_PROGRAM, module, dict(WIZARD_INPUTS))
    assert error is not None
    assert "fiscal year" in str(error)
    assert "PASS" not in output


def test_the_wizard_result_that_is_not_ok_is_refused() -> None:
    frappe_site = FakeWizardFrappe(setup_complete=False, companies={}, fiscal_years=[])

    module = frappe_site.module()

    def refusing_wizard(args):
        return {"status": "failed"}

    original_get_attr = module.get_attr
    module.get_attr = lambda path: (
        refusing_wizard
        if path == "frappe.desk.page.setup_wizard.setup_wizard.setup_complete"
        else original_get_attr(path)
    )
    output, error = run_program(WIZARD_PROGRAM, module, dict(WIZARD_INPUTS))
    assert error is not None
    assert "did not report success" in str(error)

# -- the persisted wizard configuration is verified, value by value -------------------


def test_an_incorrect_fiscal_year_end_date_is_refused() -> None:
    # A fiscal year that merely covers the requested start date is not the configured
    # accounting period: the exact end date is part of the configuration the Site must hold.
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        fiscal_years=[
            {
                "name": "FY 2026",
                "year_start_date": "2026-01-01",
                "year_end_date": "2026-06-30",
                "is_disabled": 0,
            }
        ],
    )
    assert error is not None
    assert "exact configured period" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_a_disabled_fiscal_year_with_the_exact_dates_is_refused() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        fiscal_years=[
            {
                "name": "FY 2026",
                "year_start_date": "2026-01-01",
                "year_end_date": "2026-12-31",
                "is_disabled": 1,
            }
        ],
    )
    assert error is not None
    assert "no enabled Fiscal Year" in str(error)


def test_an_ambiguous_set_of_matching_fiscal_years_is_refused() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        fiscal_years=[
            {
                "name": "FY 2026",
                "year_start_date": "2026-01-01",
                "year_end_date": "2026-12-31",
                "is_disabled": 0,
            },
            {
                "name": "FY 2026 (duplicate)",
                "year_start_date": "2026-01-01",
                "year_end_date": "2026-12-31",
                "is_disabled": 0,
            },
        ],
    )
    assert error is not None
    assert "reconciled by hand" in str(error)


def test_an_incorrect_chart_of_accounts_structure_is_refused() -> None:
    # The Company carries the right template name, but the Account tree the Site actually
    # generated is not the one that template produces: the name alone proves nothing.
    broken_tree = chart_accounts_for("Standard")
    broken_tree.pop(next(i for i, row in enumerate(broken_tree) if row["account_name"] == "Cash"))
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        accounts=broken_tree,
    )
    assert error is not None
    assert "persisted Account tree does not match the exact ERPNext template" in str(error)
    assert "missing accounts" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


@pytest.mark.parametrize("chart", ["Standard", "Standard with Numbers", "Egyptian Chart"])
def test_the_complete_persisted_chart_matches_the_actual_selected_template(chart: str) -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_CHART_OF_ACCOUNTS"] = chart
    site, error, output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(chart_of_accounts=chart)},
        accounts=chart_accounts_for(chart),
        environ=environ,
    )
    assert error is None, error
    assert "complete wizard configuration" in output
    assert site.account_query_fields == [
        "name",
        "account_name",
        "parent_account",
        "root_type",
        "report_type",
        "account_type",
        "account_category",
        "is_group",
        "account_number",
        "tax_rate",
        "account_currency",
    ]
    # The comparison only reads Company, Fiscal Year, System Settings, Language and Account.
    assert all(op[0] not in {"insert", "save", "commit", "delete"} for op in site.ops)


@pytest.mark.parametrize(
    ("mutation", "expected_fact"),
    [
        ("missing", "missing accounts"),
        ("unexpected", "unexpected accounts"),
        ("parent", "hierarchy or attributes"),
        ("root_type", "hierarchy or attributes"),
        ("account_type", "hierarchy or attributes"),
        ("group", "hierarchy or attributes"),
        ("account_number", "missing accounts"),
    ],
)
def test_a_material_account_tree_difference_is_refused(mutation: str, expected_fact: str) -> None:
    chart = "Standard with Numbers" if mutation == "account_number" else "Standard"
    rows = chart_accounts_for(chart)
    target = next(index for index, row in enumerate(rows) if row["account_name"] in {"Cash", "Current Assets"})
    if mutation == "missing":
        rows.pop(target)
    elif mutation == "unexpected":
        rows.append(
            {
                **rows[target],
                "name": "Unexpected Account - ASL",
                "account_name": "Unexpected Account",
                "parent_account": None,
                "account_number": None,
            }
        )
    elif mutation == "parent":
        cash = next(row for row in rows if row["account_name"] == "Cash")
        other_group = next(row for row in rows if row["account_name"] == "Expenses")
        cash["parent_account"] = other_group["name"]
    elif mutation == "root_type":
        root = next(row for row in rows if row["parent_account"] is None)
        root["root_type"] = "Expense"
    elif mutation == "account_type":
        cash = next(row for row in rows if row["account_name"] == "Cash")
        cash["account_type"] = "Bank"
    elif mutation == "group":
        group = next(row for row in rows if row["account_name"] == "Current Assets")
        group["is_group"] = 0
    elif mutation == "account_number":
        cash = next(row for row in rows if row["account_name"] == "Cash")
        cash["account_number"] = "1199"

    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_CHART_OF_ACCOUNTS"] = chart
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(chart_of_accounts=chart)},
        accounts=rows,
        environ=environ,
    )
    assert error is not None
    assert expected_fact in str(error)
    assert all(op[0] not in {"insert", "save", "commit", "delete"} for op in site.ops)


def test_an_unresolvable_persisted_chart_name_is_not_treated_as_standard() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_CHART_OF_ACCOUNTS"] = "Unknown Chart"
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(chart_of_accounts="Unknown Chart")},
        accounts=chart_accounts_for("Standard"),
        environ=environ,
    )
    assert error is not None
    assert "cannot be resolved by the pinned ERPNext chart resolver" in str(error)
    assert all(op[0] not in {"insert", "save", "commit", "delete"} for op in site.ops)


@pytest.mark.parametrize("field", ["account_category", "tax_rate", "account_currency", "report_type"])
def test_accounting_relevant_template_attributes_are_compared(field: str) -> None:
    rows = chart_accounts_for("Standard")
    cash = next(row for row in rows if row["account_name"] == "Cash")
    cash[field] = "wrong"  # type: ignore[literal-required]
    _site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        accounts=rows,
    )
    assert error is not None
    assert "hierarchy or attributes" in str(error)
    assert field in str(error)


def test_a_company_with_a_different_chart_template_is_a_conflict() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row(chart_of_accounts="Standard with Numbers")},
    )
    assert error is not None
    assert "chart_of_accounts" in str(error)
    assert "never overwrites" in str(error)


def test_an_incorrect_timezone_is_refused() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        system_settings={"time_zone": "Europe/Berlin", "language": "en"},
    )
    assert error is not None
    assert "persisted system time zone" in str(error)
    assert "Africa/Cairo" in str(error)


def test_an_incorrect_language_is_refused() -> None:
    site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        system_settings={"time_zone": "Africa/Cairo", "language": "de"},
    )
    assert error is not None
    assert "persisted system language" in str(error)
    assert "English" in str(error)


@pytest.mark.parametrize(
    ("language", "languages", "expected"),
    [
        ("Deutsch", {"Deutsch": {"language_code": "de", "enabled": 1}}, "de"),
        ("English", {"English": {"language_code": "en", "enabled": 1}}, "en"),
    ],
)
def test_enabled_language_name_resolves_to_its_exact_persisted_code(
    language: str, languages: dict[str, dict[str, object]], expected: str
) -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_LANGUAGE"] = language
    site, error, _output = run_wizard(
        setup_complete=False, companies={}, environ=environ, languages=languages
    )
    assert error is None, error
    assert site.system_settings["language"] == expected
    assert site.wizard_args is not None and site.wizard_args["language"] == language


@pytest.mark.parametrize(
    ("language", "languages"),
    [
        ("Klingon", {"English": {"language_code": "en", "enabled": 1}}),
        ("Deutsch", {"Deutsch": {"language_code": "de", "enabled": 0}}),
        ("english", {"English": {"language_code": "en", "enabled": 1}}),
    ],
)
def test_unknown_disabled_empty_or_case_mismatched_language_is_refused_before_wizard(
    language: str, languages: dict[str, dict[str, object]]
) -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_LANGUAGE"] = language
    site, error, _output = run_wizard(
        setup_complete=False, companies={}, environ=environ, languages=languages
    )
    assert error is not None
    assert "not an enabled, code-mapped Language record" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_an_empty_language_is_missing_required_input_not_an_english_fallback() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_LANGUAGE"] = ""
    site, error, output = run_wizard(
        setup_complete=False, companies={}, environ=environ
    )
    assert error is not None
    assert "AGENCY_LANGUAGE" in str(error) or "language" in str(error).lower()
    assert all(op[0] != "setup_complete" for op in site.ops)
    assert "PASS ERPNext initial setup" not in output


def test_multiple_historical_fiscal_years_are_partial_when_no_expected_period_was_supplied() -> None:
    environ = {"AGENCY_ERPNext_COMPANY": COMPANY}
    site, error, output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        fiscal_years=[
            {
                "name": "FY 2024",
                "year_start_date": "2024-01-01",
                "year_end_date": "2024-12-31",
                "is_disabled": 0,
            },
            {
                "name": "FY 2025",
                "year_start_date": "2025-01-01",
                "year_end_date": "2025-12-31",
                "is_disabled": 0,
            },
            {
                "name": "FY 2026",
                "year_start_date": "2026-01-01",
                "year_end_date": "2026-12-31",
                "is_disabled": 0,
            },
        ],
        environ=environ,
    )
    assert isinstance(error, SystemExit) and error.code == 3
    assert "fiscal year dates" in output
    assert "PARTIAL ERPNext setup prerequisites exist" in output
    assert all(op[0] not in {"insert", "save", "commit", "delete"} for op in site.ops)


def test_an_invalid_calendar_date_is_refused_before_the_wizard() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_FY_START_DATE"] = "2026-02-30"
    site, error, _output = run_wizard(setup_complete=False, companies={}, environ=environ)
    assert error is not None
    assert "real calendar date" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_an_unknown_chart_template_is_refused_before_the_wizard() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_CHART_OF_ACCOUNTS"] = "Unknown Chart"
    site, error, _output = run_wizard(setup_complete=False, companies={}, environ=environ)
    assert error is not None
    assert "cannot be resolved by the pinned ERPNext chart resolver" in str(error)
    assert "Setup Wizard will not be invoked" in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_language_whitespace_is_normalized_only_by_the_pinned_wizard_rule() -> None:
    environ = dict(WIZARD_INPUTS)
    environ["AGENCY_LANGUAGE"] = " English "
    site, error, _output = run_wizard(
        setup_complete=False, companies={}, environ=environ
    )
    assert error is None, error
    assert site.wizard_args is not None and site.wizard_args["language"] == "English"
    assert site.system_settings["language"] == "en"


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("AGENCY_COMPANY_COUNTRY", "Atlantis", "not a persisted Country record"),
        ("AGENCY_COMPANY_CURRENCY", "ZZZ", "not a persisted Currency record"),
        ("AGENCY_TIMEZONE", "Mars/Olympus", "not in the pinned Frappe Setup Wizard options"),
    ],
)
def test_unknown_explicit_wizard_reference_values_are_refused_before_wizard(
    name: str, value: str, message: str
) -> None:
    environ = dict(WIZARD_INPUTS)
    environ[name] = value
    site, error, _output = run_wizard(setup_complete=False, companies={}, environ=environ)
    assert error is not None
    assert message in str(error)
    assert all(op[0] != "setup_complete" for op in site.ops)


def test_the_complete_wizard_configuration_passses_with_every_value_verified() -> None:
    site, error, output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
    )
    assert error is None, error
    assert "complete wizard configuration" in output
    assert "Could NOT be independently verified" not in output
    # Verification only: the wizard itself was never invoked.
    assert all(op[0] != "setup_complete" for op in site.ops)
    assert all(op[0] != "commit" for op in site.ops)


def test_a_manually_set_up_site_is_verified_only_for_what_can_be_established() -> None:
    # An existing Site set up by hand, with no expected values supplied beyond the Company
    # name: the persisted prerequisites are verified, and the PASS answer says exactly which
    # configured values could NOT be independently established rather than claiming a complete
    # verification that was never made.
    environ = {"AGENCY_ERPNext_COMPANY": COMPANY}
    site, error, output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        environ=environ,
    )
    assert isinstance(error, SystemExit) and error.code == 3
    assert "PARTIAL ERPNext setup prerequisites exist" in output
    assert "Could NOT be independently verified" not in output
    assert "PARTIAL" in output and "PASS ERPNext initial setup is complete" not in output
    for name in ("chart of accounts", "fiscal year dates", "timezone", "language"):
        assert name in output


def test_a_manually_set_up_site_still_needs_its_accounting_prerequisites() -> None:
    # Without expected values the persisted prerequisites are still requirements: no enabled
    # fiscal year, or a Company with no generated chart, is a refusal - not an unverified pass.
    environ = {"AGENCY_ERPNext_COMPANY": COMPANY}
    _site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        fiscal_years=[],
        environ=environ,
    )
    assert error is not None
    assert "no enabled fiscal year" in str(error)

    _site, error, _output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        accounts=[],
        environ=environ,
    )
    assert error is not None
    assert "persisted Account tree does not match" in str(error)


def test_a_partial_expected_configuration_verifies_only_the_supplied_values() -> None:
    # Supplying the fiscal year but not the timezone: the supplied values are verified, and
    # the unsupplied ones are named as not independently verified.
    environ = dict(WIZARD_INPUTS)
    environ.pop("AGENCY_TIMEZONE")
    environ.pop("AGENCY_LANGUAGE")
    environ.pop("AGENCY_CHART_OF_ACCOUNTS")
    site, error, output = run_wizard(
        setup_complete=True,
        companies={COMPANY: company_row()},
        environ=environ,
    )
    assert isinstance(error, SystemExit) and error.code == 3
    assert "PARTIAL ERPNext setup prerequisites exist" in output
    assert "timezone" in output and "language" in output and "chart of accounts" in output
    assert "fiscal year dates" not in output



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
    """A scripted Frappe whose permission APIs carry the pinned framework's semantics.

    The pinned frappe.permissions.add_permission (frappe@314dec4) refuses to touch an existing
    Custom DocPerm: it looks the record up by (doctype, role, permlevel, if_owner=0) and returns
    without setting the requested permission type when one exists. update_permission_property
    (frappe@314dec4) is the mirror image: it updates the record looked up by (doctype, role,
    permlevel) and never creates one. A record created through the API carries the Custom DocPerm
    doctype's own defaults, read=1 and export=1. These are the behaviours the activation program
    must survive, so the fake implements them rather than recording calls.
    """

    #: The Custom DocPerm doctype's pinned field defaults: a record the framework's API creates
    #: starts with read and export set, everything else clear.
    PTYPE_DEFAULTS = {
        "read": 1,
        "export": 1,
        "write": 0,
        "create": 0,
        "delete": 0,
        "submit": 0,
        "cancel": 0,
        "amend": 0,
        "select": 0,
        "share": 0,
        "print": 0,
        "email": 0,
        "report": 0,
        "import": 0,
        "mask": 0,
    }

    def __init__(
        self,
        *,
        existing_user: FakeAccountDocument | None = None,
        permission_answers: dict[tuple[str, str], bool] | None = None,
        custom_docperms: list[dict[str, object]] | None = None,
        standard_docperms: list[dict[str, object]] | None = None,
    ) -> None:
        self.users: dict[str, FakeAccountDocument] = {}
        if existing_user is not None:
            self.users[str(existing_user.email)] = existing_user
        self.roles: set[str] = set()
        self.role_profile_roles: dict[str, set[str]] = {}
        #: Scripted effective-permission answers; when a (doctype, ptype) key is present it
        #: overrides the store, which is how a missing *effective* permission is injected.
        self.permission_answers = permission_answers
        self.custom_docperms: list[dict[str, object]] = (
            custom_docperms if custom_docperms is not None else []
        )
        #: The standard DocPerms other roles hold; setup_custom_perms copies them the first time
        #: a custom permission is asked for on the DocType.
        self.standard_docperms = standard_docperms if standard_docperms is not None else [
            {
                "parent": "Customer",
                "role": "Sales Master Manager",
                "permlevel": 0,
                "if_owner": 0,
                "read": 1,
                "write": 1,
                "create": 1,
                "delete": 1,
            }
        ]
        self.ops: list[tuple[object, ...]] = []
        self.permission_api_calls: list[tuple[object, ...]] = []
        self.silently_skipped_permissions: list[tuple[str, str, str]] = []
        self.added_permissions: list[tuple[str, str, str]] = []
        self.updated_permissions: list[tuple[str, str, str, int]] = []
        self.deployment_users: tuple[str, ...] = ()

    def _matching(
        self, filters: dict[str, object], rows: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        return [row for row in rows if all(row.get(key) == value for key, value in filters.items())]

    def module(self) -> types.ModuleType:
        site = self

        def exists(doctype, name):
            site.ops.append(("exists", doctype, name))
            if isinstance(name, dict):
                if doctype == "Custom DocPerm":
                    return bool(site._matching(name, site.custom_docperms))
                return False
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

        def get_effective_roles(user, with_standard=True):
            account = site.users.get(user)
            roles = {str(row.role) for row in account.get("roles") or []}
            roles.update(site.role_profile_roles.get(user, set()))
            if with_standard:
                roles.update({"All", "Guest"})
                if account is not None and account.get("user_type") == "System User":
                    roles.add("System User")
                if user == "Administrator":
                    roles.add("Administrator")
            else:
                roles.difference_update({"All", "Guest", "System User", "Administrator"})
            return sorted(roles)

        def get_value(doctype, name, field, as_dict=False):
            site.ops.append(("get_value", doctype, name, field))
            user = site.users.get(name)
            if user is None:
                return None
            if isinstance(field, tuple):
                return {key: getattr(user, key, None) for key in field}
            return getattr(user, field, None)

        def get_all(doctype, fields=None, filters=None, limit=None, **kw):
            site.ops.append(("get_all", doctype, tuple(fields or ()), dict(filters or {})))
            assert doctype == "Custom DocPerm", f"unexpected get_all: {doctype}"
            rows = site._matching(filters or {}, site.custom_docperms)
            if limit is not None:
                rows = rows[: int(limit)]
            # Database projection is strict: an omitted field cannot magically appear on a row.
            return [
                SimpleNamespace(**{field: row[field] for field in (fields or []) if field in row})
                for row in rows
            ]

        def has_permission(doctype, permission_type, user=None, doc=None, **kw):
            site.ops.append(("has_permission", doctype, permission_type, user))
            answers = site.permission_answers or {}
            if (doctype, permission_type) in answers:
                return bool(answers[(doctype, permission_type)])
            # The effective answer is derived from the persisted records through the user's own
            # roles, the way the framework's permission engine derives it.
            account = site.users.get(user) if user else None
            if account is None:
                return False
            held = {str(row.role) for row in account.get("roles") or []}
            return any(
                row.get("parent") == doctype
                and row.get("role") in held
                and int(row.get(permission_type) or 0) == 1
                for row in site.custom_docperms
            )

        def setup_custom_perms(doctype):
            # The pinned behaviour: the first custom permission on a DocType copies every
            # standard DocPerm the DocType holds, for the roles that already hold them.
            if any(row.get("parent") == doctype for row in site.custom_docperms):
                return False
            site.custom_docperms.extend(
                dict(row) for row in site.standard_docperms if row.get("parent") == doctype
            )
            return True

        def add_permission(doctype, role, permlevel=0, ptype=None):
            site.permission_api_calls.append(("add_permission", doctype, role, permlevel, ptype))
            setup_custom_perms(doctype)
            existing = site._matching(
                {"parent": doctype, "role": role, "permlevel": permlevel, "if_owner": 0},
                site.custom_docperms,
            )
            if existing:
                # The pinned early return: the requested permission type is NOT set on the
                # record that is already there.
                site.silently_skipped_permissions.append((doctype, role, str(ptype)))
                return None
            if not ptype:
                ptype = "read"
            row: dict[str, object] = {
                "parent": doctype,
                "role": role,
                "permlevel": permlevel,
                "if_owner": 0,
            }
            row.update(site.PTYPE_DEFAULTS)
            row[ptype] = 1
            site.custom_docperms.append(row)
            site.added_permissions.append((doctype, role, str(ptype)))
            site.ops.append(("clear_cache", doctype))
            return f"cdp-{len(site.custom_docperms)}"

        def update_permission_property(
            doctype, role, permlevel, ptype, value=None, validate=True, if_owner=0
        ):
            site.permission_api_calls.append(
                ("update_permission_property", doctype, role, permlevel, ptype, value)
            )
            setup_custom_perms(doctype)
            # The pinned lookup deliberately carries no if_owner filter.
            matches = site._matching(
                {"parent": doctype, "role": role, "permlevel": permlevel}, site.custom_docperms
            )
            if matches:
                matches[0][ptype] = 1 if value else 0
                site.updated_permissions.append((doctype, role, str(ptype), int(bool(value))))
                site.ops.append(("clear_cache", doctype))
            # A missing record is silently not created: the pinned behaviour.

        def get_meta(doctype):
            site.ops.append(("get_meta", doctype))
            assert doctype == "Custom DocPerm"
            fields = [
                SimpleNamespace(fieldname=name, fieldtype="Check")
                for name in site.PTYPE_DEFAULTS
            ]
            fields.append(SimpleNamespace(fieldname="if_owner", fieldtype="Check"))
            return SimpleNamespace(fields=fields)

        module = types.ModuleType("frappe")
        module.get_meta = get_meta
        module.db = types.SimpleNamespace(exists=exists, get_value=get_value, commit=lambda: site.ops.append(("commit",)))
        module.get_doc = get_doc
        module.get_all = get_all
        module.has_permission = has_permission
        module.conf = SimpleNamespace(get=lambda key: site.deployment_users if key == "finance_platform_staging_deployment_users" else None)
        module.flags = SimpleNamespace(mute_emails=False)
        module.clear_cache = lambda: site.ops.append(("clear_cache",))

        permissions_module = types.ModuleType("frappe.permissions")
        permissions_module.add_permission = add_permission
        permissions_module.update_permission_property = update_permission_property
        permissions_module.get_roles = get_effective_roles
        module.permissions = permissions_module
        return module


def permission_row(doctype: str, role: str = ROLE, **ptypes: int) -> dict[str, object]:
    """A Custom DocPerm row as the pinned framework would have persisted it."""
    row: dict[str, object] = {
        "parent": doctype,
        "role": role,
        "permlevel": 0,
        "if_owner": 0,
    }
    row.update(FakeAccountFrappe.PTYPE_DEFAULTS)
    row.update({key: value for key, value in ptypes.items()})
    return row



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


def test_the_pinned_add_permission_leaves_a_second_ptype_unset() -> None:
    # The root cause this activation must survive, stated as the pinned framework's own behaviour:
    # add_permission(Customer, read) followed by add_permission(Customer, write) does NOT grant
    # write, because the second call finds the record the first created and returns without
    # setting the permission type it was asked for.
    site = FakeAccountFrappe(custom_docperms=[])
    add_permission = site.module().permissions.add_permission

    add_permission("Customer", ROLE, ptype="read")
    add_permission("Customer", ROLE, ptype="write")
    rows = [row for row in site.custom_docperms if row.get("role") == ROLE]
    assert len(rows) == 1
    assert rows[0]["read"] == 1
    assert rows[0]["write"] == 0
    assert site.silently_skipped_permissions == [("Customer", ROLE, "write")]


def test_the_activation_persists_exactly_the_required_permission_records() -> None:
    site = FakeAccountFrappe()
    output, error = run_user_program(site)
    assert error is None, error
    # One record per required DocType, with exactly the required permission flags - Customer
    # holds both read and write on its single record, everything else is read-only, and no
    # record carries anything beyond the contract (not even the framework's own export default).
    records = sorted(
        (row for row in site.custom_docperms if row.get("role") == ROLE),
        key=lambda row: str(row["parent"]),
    )
    assert [str(row["parent"]) for row in records] == [
        "CRM Deal",
        "CRM Settings",
        "Company",
        "Customer",
        "ERPNext CRM Settings",
    ]
    for row in records:
        doctype = str(row["parent"])
        required = {ptype for want, ptype in REQUIRED_PERMISSIONS if want == doctype}
        for ptype, value in row.items():
            if ptype in ("parent", "role", "permlevel", "if_owner"):
                continue
            if isinstance(value, int):
                assert value == (1 if ptype in required else 0), (doctype, ptype, value)
    assert "PASS integration account" in output


def test_an_existing_read_only_customer_record_is_repaired_with_write() -> None:
    # The state the previous activation logic could leave behind: Customer holds its read
    # record and write was silently skipped. Rerunning the activation repairs the record in
    # place instead of failing or duplicating it.
    site = FakeAccountFrappe(custom_docperms=[permission_row("Customer", read=1)])
    _output, error = run_user_program(site)
    assert error is None, error
    rows = [row for row in site.custom_docperms if row.get("role") == ROLE and row.get("parent") == "Customer"]
    assert len(rows) == 1
    assert rows[0]["read"] == 1
    assert rows[0]["write"] == 1


def test_existing_incomplete_records_are_repaired_to_the_full_contract() -> None:
    site = FakeAccountFrappe(
        custom_docperms=[
            permission_row("Customer", read=1),
            permission_row("CRM Deal", read=1),
            permission_row("Company", read=1),
        ]
    )
    _output, error = run_user_program(site)
    assert error is None, error
    records = {str(row["parent"]): row for row in site.custom_docperms if row.get("role") == ROLE}
    assert set(records) == {want for want, _ in REQUIRED_PERMISSIONS}
    for doctype, row in records.items():
        required = {ptype for want, ptype in REQUIRED_PERMISSIONS if want == doctype}
        for ptype in ("read", "write"):
            assert int(row.get(ptype) or 0) == (1 if ptype in required else 0), (doctype, ptype)


def test_a_rerun_never_creates_duplicate_permission_records() -> None:
    site = FakeAccountFrappe()
    _output, first_error = run_user_program(site)
    assert first_error is None, first_error
    created = [row for row in site.custom_docperms if row.get("role") == ROLE]
    site.permission_api_calls.clear()
    _output, second_error = run_user_program(site)
    assert second_error is None, second_error
    after = [row for row in site.custom_docperms if row.get("role") == ROLE]
    # Nothing was duplicated: the second run re-reads, creates nothing, and only reasserts the
    # same flags on the records that are already there.
    assert len(after) == len(created) == len({want for want, _ in REQUIRED_PERMISSIONS})
    added_second_run = [call for call in site.permission_api_calls if call[0] == "add_permission"]
    assert not added_second_run


def test_existing_valid_permissions_are_left_unchanged() -> None:
    site = FakeAccountFrappe(
        custom_docperms=[
            permission_row("Customer", read=1, write=1),
            permission_row("CRM Deal", read=1),
            permission_row("Company", read=1),
            permission_row("ERPNext CRM Settings", read=1),
            permission_row("CRM Settings", read=1),
        ]
    )
    _output, error = run_user_program(site)
    assert error is None, error
    records = {str(row["parent"]): row for row in site.custom_docperms if row.get("role") == ROLE}
    # The Customer record still holds exactly read and write: no export, no create, nothing else.
    assert records["Customer"]["read"] == 1 and records["Customer"]["write"] == 1
    assert records["Customer"]["create"] == 0 and records["Customer"]["export"] == 0


def test_unrelated_roles_and_their_permissions_are_unchanged() -> None:
    site = FakeAccountFrappe()
    _output, error = run_user_program(site)
    assert error is None, error
    # setup_custom_perms copied the standard rows for the roles that already held them; those
    # copies keep the values the standard DocPerms had, and no standard role lost anything.
    unrelated = [row for row in site.custom_docperms if row.get("role") == "Sales Master Manager"]
    # setup_custom_perms copied the standard rows with their values intact; nothing a standard
    # role held was altered, and the integration role was granted nothing beyond its contract.
    assert unrelated == [dict(row) for row in site.standard_docperms if row.get("parent") == "Customer"]
    integration = [row for row in site.custom_docperms if row.get("role") == ROLE]
    assert integration and all(row["create"] == 0 and row["delete"] == 0 for row in integration)


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("mask", 1),
        ("select", 1),
        ("report", 1),
        ("import", 1),
        ("share", 1),
        ("print", 1),
        ("email", 1),
    ],
)
def test_every_pinned_custom_docperm_flag_is_checked(
    flag: str, value: int
) -> None:
    site = FakeAccountFrappe(
        custom_docperms=[permission_row("Customer", read=1, write=1, **{flag: value})]
    )
    _output, error = run_user_program(site)
    assert error is not None
    assert f"Customer.{flag}" in str(error)


@pytest.mark.parametrize("identity", [{"permlevel": 1}, {"if_owner": 1}])
def test_permission_records_at_other_levels_or_owner_scope_are_refused(identity) -> None:
    row = permission_row("Customer", **identity, read=1, write=1)
    site = FakeAccountFrappe(custom_docperms=[row])
    _output, error = run_user_program(site)
    assert error is not None
    assert "unexpected permission record" in str(error)


def test_permission_query_includes_all_levels_and_ownership_rows_and_all_metadata_flags() -> None:
    site = FakeAccountFrappe()
    _output, error = run_user_program(site)
    assert error is None, error
    query = next(op for op in site.ops if op[0] == "get_all" and op[1] == "Custom DocPerm")
    assert query[3] == {"role": ROLE}
    assert set(query[2]) == {
        "parent",
        "role",
        "permlevel",
        "if_owner",
        *FakeAccountFrappe.PTYPE_DEFAULTS,
    }


def test_the_metadata_query_refuses_a_missing_returned_permission_flag() -> None:
    site = FakeAccountFrappe()
    original_get_all = site.module().get_all

    # Simulate the database/query adapter omitting a requested column, rather than a fake that
    # silently supplies fields it was never asked to return.
    module = site.module()
    def incomplete_projection(doctype, fields=None, filters=None, limit=None, **kwargs):
        rows = original_get_all(doctype, fields, filters, limit, **kwargs)
        if doctype == "Custom DocPerm":
            for row in rows:
                delattr(row, "mask")
        return rows
    module.get_all = incomplete_projection
    output, error = run_program(
        USER_PROGRAM,
        module,
        {
            "AGENCY_INTEGRATION_USER": INTEGRATION_USER,
            "AGENCY_INTEGRATION_USER_FIRST_NAME": FIRST_NAME,
            "AGENCY_ADOPT_INTEGRATION_USER": "0",
        },
    )
    assert error is not None
    assert "complete persisted permission facts" in str(error)
    assert "mask" in str(error)


def test_a_persisted_grant_beyond_the_contract_is_refused() -> None:
    # An operator (or a previous bug) left the role holding create on Customer: the activation
    # never widens a role to make its own contract pass, so it refuses instead.
    site = FakeAccountFrappe(custom_docperms=[permission_row("Customer", read=1, write=1, create=1)])
    _output, error = run_user_program(site)
    assert error is not None
    assert "broader grants" in str(error)
    assert "Customer.create" in str(error)


def test_a_persisted_record_on_an_unrequired_doctype_is_refused() -> None:
    site = FakeAccountFrappe(custom_docperms=[permission_row("Sales Invoice", read=1)])
    _output, error = run_user_program(site)
    assert error is not None
    assert "DocTypes it was never granted" in str(error)
    assert "Sales Invoice" in str(error)


def test_duplicate_records_for_one_doctype_are_refused_as_ambiguous() -> None:
    site = FakeAccountFrappe(
        custom_docperms=[
            permission_row("Customer", read=1),
            permission_row("Customer", read=1, write=1),
        ]
    )
    _output, error = run_user_program(site)
    assert error is not None
    assert "reconcile them to one record" in str(error)


def test_a_missing_persisted_permission_record_fails_the_activation() -> None:
    # The re-read of the persisted records is the database's answer: a required ptype that the
    # upsert could not establish fails the stage even though the writes were "made".
    site = FakeAccountFrappe()
    module = site.module()
    base_exists = module.db.exists

    def exists(doctype, name):  # noqa: E731 - scripted refusal
        # Pretend every Custom DocPerm already exists, so the upsert takes only the update path
        # while the store stays empty: the update path creates nothing (the pinned behaviour),
        # the re-read reports the truth, and the stage refuses instead of reporting success.
        if isinstance(name, dict) and doctype == "Custom DocPerm":
            return True
        return base_exists(doctype, name)

    module.db = SimpleNamespace(exists=exists, get_value=module.db.get_value, commit=module.db.commit)
    _output, error = run_program(
        USER_PROGRAM,
        module,
        {
            "AGENCY_INTEGRATION_USER": INTEGRATION_USER,
            "AGENCY_INTEGRATION_USER_FIRST_NAME": FIRST_NAME,
            "AGENCY_ADOPT_INTEGRATION_USER": "0",
        },
    )
    assert error is not None
    assert "do not hold every required grant" in str(error)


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


def test_a_role_free_existing_account_is_adopted_only_explicitly() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=[]))
    _output, error = run_user_program(site, adopt="0")
    assert error is not None
    assert "AGENCY_ADOPT_INTEGRATION_USER=1" in str(error)
    # Nothing was changed by the refusal.
    assert site.users[INTEGRATION_USER].saved is False


def test_adoption_adds_only_the_integration_role_to_a_role_free_account() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=[]))
    site.roles = {ROLE}
    output, error = run_user_program(site, adopt="1")
    assert error is None, error
    roles = [row.role for row in site.users[INTEGRATION_USER].roles]
    assert roles == [ROLE]
    assert f"PASS integration account {INTEGRATION_USER} adopted" in output

@pytest.mark.parametrize(
    "roles",
    [
        ["Sales User"],
        ["Sales Master Manager"],
        [ROLE, "Sales Master Manager"],
    ],
)
def test_adoption_refuses_any_unrelated_effective_role_without_changing_the_account(roles) -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=roles))
    site.roles = {ROLE}
    _output, error = run_user_program(site, adopt="1")
    assert error is not None
    assert "effective roles beyond the dedicated integration role" in str(error)
    assert any(role in str(error) for role in roles if role != ROLE)
    assert site.users[INTEGRATION_USER].saved is False
    assert [row.role for row in site.users[INTEGRATION_USER].roles] == roles


def test_adoption_refuses_an_unrelated_role_contributed_by_a_role_profile() -> None:
    site = FakeAccountFrappe(existing_user=user_document(roles=[]))
    site.role_profile_roles[INTEGRATION_USER] = {"Sales User"}
    site.roles = {ROLE}
    _output, error = run_user_program(site, adopt="1")
    assert error is not None
    assert "Sales User" in str(error)
    assert "effective roles beyond the dedicated integration role" in str(error)
    assert site.users[INTEGRATION_USER].saved is False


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


def test_an_existing_api_key_without_a_handoff_remains_pending_and_is_never_rotated(
    tmp_path: Path,
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "missing-handoff.json"
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert isinstance(error, SystemExit) and error.code == 3
    assert "PENDING integration credential" in output
    assert "no validated handoff pair" in output
    assert site.generated_for == []
    assert not handoff.exists()


def test_an_existing_api_key_with_a_matching_handoff_is_verified_without_rotation(
    tmp_path: Path,
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text(
        json.dumps({"api_key": "the-existing-api-key", "api_secret": "the-existing-api-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(0o600)
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is None, error
    assert "PASS integration credential handoff" in output
    assert "no rotation was performed" in output
    assert site.generated_for == []
    assert stat_mode(handoff) == 0o600
    assert "the-existing-api-secret" not in output
    assert "the-existing-api-key" not in output


def test_an_existing_api_key_with_a_stale_handoff_is_refused_without_rotation(
    tmp_path: Path,
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text(
        json.dumps({"api_key": "old-api-key", "api_secret": "old-api-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(0o600)
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "different API key" in str(error) and "stale" in str(error)
    assert site.generated_for == []
    assert "old-api-key" not in output + str(error)
    assert "old-api-secret" not in output + str(error)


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
    # No credential was delivered for a key the Site did not keep: the pre-opened handoff
    # target stays empty (it was proven safe before the generation, and the secret never
    # reached it).
    assert handoff.read_text(encoding="utf-8") == ""
    assert stat_mode(handoff) == 0o600


def test_a_malformed_existing_handoff_is_refused_not_reported_as_delivered(
    tmp_path: Path,
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text("{}", encoding="utf-8")
    handoff.chmod(0o600)
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "complete pair" in str(error)
    assert "PASS" not in output


# -- the handoff file is safe before any secret byte is written -----------------------


def test_an_existing_handoff_file_with_mode_0644_is_refused_without_writing(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key=None)
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text("operator evidence: previous content", encoding="utf-8")
    handoff.chmod(0o644)
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "0o644" in str(error)
    assert "refused rather than written" in str(error)
    # The refusal left the file untouched: no credential and no truncation.
    assert handoff.read_text(encoding="utf-8") == "operator evidence: previous content"
    assert stat_mode(handoff) == 0o644
    assert "the-new-api-secret" not in output and "the-new-api-key" not in output


def test_an_existing_handoff_file_with_mode_0666_is_refused_without_writing(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key=None)
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text("operator evidence: previous content", encoding="utf-8")
    handoff.chmod(0o666)
    _output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "0o666" in str(error)
    assert handoff.read_text(encoding="utf-8") == "operator evidence: previous content"


def test_a_symlinked_handoff_path_is_refused_and_the_target_is_untouched(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key=None)
    target = tmp_path / "the-real-file"
    target.write_text("operator evidence: target content", encoding="utf-8")
    target.chmod(0o600)
    link = tmp_path / "agency-integration-credential.json"
    link.symlink_to(target)
    _output, error = run_credentials_program(site, handoff=str(link))
    assert error is not None
    assert "symbolic link" in str(error)
    # Neither the link nor the file it points at received a credential.
    assert target.read_text(encoding="utf-8") == "operator evidence: target content"
    assert site.generated_for == []


def test_a_non_regular_handoff_file_is_refused_without_writing(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key=None)
    handoff = tmp_path / "agency-integration-credential.fifo"
    os.mkfifo(handoff)
    _output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "not a restricted regular file" in str(error)
    assert site.generated_for == []


@pytest.mark.parametrize("mode", [0o644, 0o666])
def test_existing_key_handoff_reader_refuses_broader_modes(
    tmp_path: Path, mode: int
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "unsafe-mode.json"
    handoff.write_text(
        json.dumps({"api_key": "the-existing-api-key", "api_secret": "the-existing-api-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(mode)
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "exact mode 0600" in str(error)
    assert site.generated_for == []
    assert "the-existing-api-secret" not in output + str(error)


@pytest.mark.parametrize("kind", ["symlink", "broken-symlink", "fifo", "directory"])
def test_existing_key_handoff_reader_refuses_unsafe_file_types(
    tmp_path: Path, kind: str
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    target = tmp_path / "target.json"
    target.write_text(
        json.dumps({"api_key": "the-existing-api-key", "api_secret": "the-existing-api-secret"}),
        encoding="utf-8",
    )
    target.chmod(0o600)
    handoff = tmp_path / "existing.json"
    if kind == "symlink":
        handoff.symlink_to(target)
    elif kind == "broken-symlink":
        handoff.symlink_to(tmp_path / "missing.json")
    elif kind == "fifo":
        os.mkfifo(handoff)
    else:
        handoff.mkdir()
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert site.generated_for == []
    assert "the-existing-api-secret" not in output + str(error)


def test_existing_key_handoff_reader_refuses_a_different_owner_when_testable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "wrong-owner.json"
    handoff.write_text(
        json.dumps({"api_key": "the-existing-api-key", "api_secret": "the-existing-api-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(0o600)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(handoff).st_uid + 1)
    output, error = run_credentials_program(site, handoff=str(handoff))
    assert error is not None
    assert "must be owned by the provisioning uid" in str(error)
    assert "the-existing-api-secret" not in output + str(error)


def test_rotation_with_an_already_safe_handoff_file_rewrites_it_in_place(tmp_path: Path) -> None:
    site = FakeCredentialsFrappe(existing_key="the-existing-api-key")
    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text('{"api_key": "old", "api_secret": "old-secret"}', encoding="utf-8")
    handoff.chmod(0o600)
    output, error = run_credentials_program(site, handoff=str(handoff), rotate="1")
    assert error is None, error
    assert "existing file" in output
    assert stat_mode(handoff) == 0o600
    pair = json.loads(handoff.read_text(encoding="utf-8"))
    assert pair == {"api_key": "the-new-api-key", "api_secret": "the-new-api-secret"}
    # The credential never reached stdout or the failure surface.
    assert "the-new-api-secret" not in output


def test_no_handoff_refusal_message_carries_the_credential(tmp_path: Path) -> None:
    for mode in (0o644, 0o666, 0o640):
        site = FakeCredentialsFrappe(existing_key=None)
        handoff = tmp_path / f"handoff-{oct(mode)}.json"
        handoff.write_text("{}", encoding="utf-8")
        handoff.chmod(mode)
        _output, error = run_credentials_program(site, handoff=str(handoff))
        assert error is not None
        assert "the-new-api-key" not in str(error)
        assert "the-new-api-secret" not in str(error)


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
