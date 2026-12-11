"""Monetary precision comes from the Company, not from an assumption of two decimals.

The platform supports several customers, Sites and currencies. A Company whose currency has zero or
three decimals stores its amounts at that precision, and a verifier that quantizes at 0.01 would
either reject a correct posting or accept a wrong one. These tests pin the rule for each case, and
pin the refusal when the precision cannot be resolved.
"""

from decimal import Decimal

import pytest

from finance_platform.domain.gl import (
    UnsupportedTreatment,
    expected_gl,
    verify_gl,
)
from finance_platform.domain.precision import (
    NUMBER_FORMAT_PRECISION,
    CurrencyPrecision,
    PrecisionConfiguration,
    PrecisionUnavailable,
    resolve,
    resolve_gl_entry_precision,
)

COMPANY = "Acme Trading LLC"
VOUCHER = "PI-0001"

TWO = CurrencyPrecision.from_number_format("USD", "#,###.##", source="test:Currency/USD")
ZERO = CurrencyPrecision.from_number_format("JPY", "#,###", source="test:Currency/JPY")
THREE = CurrencyPrecision.from_number_format("KWD", "#,###.###", source="test:Currency/KWD")


def financial(*, net: str, tax: str, total: str) -> dict:
    return {
        "header": {
            "company": COMPANY,
            "supplier": "SUP-1",
            "bill_no": "INV-1",
            "currency": "USD",
            "conversion_rate": "1.000000",
            "credit_to": "Creditors - ATL",
            "project": "",
            "is_return": "0",
            "update_stock": "0",
        },
        "items": [
            {
                "expense_account": "Expenses - ATL",
                "amount": net,
                "cost_center": "Main - ATL",
                "project": "",
            }
        ],
        "taxes": [
            {
                "account_head": "VAT - ATL",
                "tax_amount": tax,
                "category": "Total",
                "add_deduct_tax": "Add",
                "cost_center": "",
            }
        ],
        "totals": {"net_total": net, "tax_total": tax, "grand_total": total},
    }


def row(account: str, *, debit: str = "0", credit: str = "0", **extra) -> dict:
    values = {
        "account": account,
        "debit": float(Decimal(debit)),
        "credit": float(Decimal(credit)),
        "party_type": "",
        "party": "",
        "cost_center": "",
        "project": "",
        "voucher_type": "Purchase Invoice",
        "voucher_no": VOUCHER,
        "company": COMPANY,
        "account_currency": "USD",
        "posting_date": "2026-12-01",
        "is_cancelled": 0,
    }
    values.update(extra)
    return values


def entries(*, credit: str, debit: str, tax: str, **extra) -> list[dict]:
    return [
        row("Creditors - ATL", credit=credit, party_type="Supplier", party="SUP-1", **extra),
        row("Expenses - ATL", debit=debit, cost_center="Main - ATL"),
        row("VAT - ATL", debit=tax),
    ]


def check(precision: CurrencyPrecision, entries_, *, net, tax, total):
    return verify_gl(
        entries_,
        expected_gl(financial(net=net, tax=tax, total=total), precision=precision),
        company=COMPANY,
        voucher_no=VOUCHER,
        precision=precision,
    )


# -- the policy itself ---------------------------------------------------------------------------
def test_the_number_format_decides_the_precision():
    assert TWO.decimals == 2 and TWO.minor_unit == Decimal("0.01")
    assert ZERO.decimals == 0 and ZERO.minor_unit == Decimal("1")
    assert THREE.decimals == 3 and THREE.minor_unit == Decimal("0.001")


def test_a_format_the_framework_does_not_resolve_is_refused():
    with pytest.raises(PrecisionUnavailable):
        CurrencyPrecision.from_number_format("USD", "#,##0.00", source="test")
    with pytest.raises(PrecisionUnavailable):
        CurrencyPrecision.from_number_format("", "#,###.##", source="test")


def test_the_expected_effect_requires_an_explicit_precision():
    with pytest.raises(TypeError):
        expected_gl(financial(net="100.00", tax="14.00", total="114.00"))  # type: ignore[call-arg]


def test_the_precision_is_reported_for_the_evidence():
    assert TWO.as_evidence() == {
        "currency": "USD",
        "decimals": 2,
        "minor_unit": "0.01",
        "number_format": "#,###.##",
        "resolution": "number_format",
        "source": "test:Currency/USD",
    }


# -- two decimals --------------------------------------------------------------------------------
def test_a_two_decimal_company_verifies_at_its_own_precision():
    result = check(
        TWO,
        entries(credit="114.00", debit="100.00", tax="14.00"),
        net="100.00",
        tax="14.00",
        total="114.00",
    )
    assert result.verified is True, result.reasons
    assert result.tolerance == "0.01"


def test_two_decimal_tolerance_is_exactly_one_minor_unit():
    passing = check(
        TWO,
        entries(credit="114.01", debit="100.01", tax="14.00"),
        net="100.00",
        tax="14.00",
        total="114.00",
    )
    assert passing.verified is True, passing.reasons
    failing = check(
        TWO,
        entries(credit="114.02", debit="100.02", tax="14.00"),
        net="100.00",
        tax="14.00",
        total="114.00",
    )
    assert failing.verified is False
    assert any("amount differs" in reason for reason in failing.reasons)


# -- zero decimals -------------------------------------------------------------------------------
def test_a_zero_decimal_company_verifies_without_decimals():
    result = check(
        ZERO,
        entries(credit="114", debit="100", tax="14"),
        net="100",
        tax="14",
        total="114",
    )
    assert result.verified is True, result.reasons
    assert result.tolerance == "1"


def test_zero_decimal_tolerance_is_one_unit_and_no_wider():
    passing = check(
        ZERO,
        entries(credit="115", debit="100", tax="15"),
        net="100",
        tax="14",
        total="114",
    )
    assert passing.verified is True, passing.reasons
    failing = check(
        ZERO,
        entries(credit="116", debit="100", tax="16"),
        net="100",
        tax="14",
        total="114",
    )
    assert failing.verified is False
    assert any("amount differs" in reason for reason in failing.reasons)


def test_a_zero_decimal_company_rejects_a_fractional_posting():
    result = check(
        ZERO,
        entries(credit="114.5", debit="100.5", tax="14"),
        net="100",
        tax="14",
        total="114",
    )
    assert result.verified is False
    assert any("more precision" in reason for reason in result.reasons)


# -- three decimals ------------------------------------------------------------------------------
def test_a_three_decimal_company_verifies_at_three_decimals():
    result = check(
        THREE,
        entries(credit="114.000", debit="100.000", tax="14.000"),
        net="100.000",
        tax="14.000",
        total="114.000",
    )
    assert result.verified is True, result.reasons
    assert result.tolerance == "0.001"


def test_three_decimal_tolerance_is_one_minor_unit():
    passing = check(
        THREE,
        entries(credit="114.001", debit="100.001", tax="14.000"),
        net="100.000",
        tax="14.000",
        total="114.000",
    )
    assert passing.verified is True, passing.reasons
    failing = check(
        THREE,
        entries(credit="114.002", debit="100.002", tax="14.000"),
        net="100.000",
        tax="14.000",
        total="114.000",
    )
    assert failing.verified is False


def test_a_two_decimal_assumption_would_have_rejected_a_three_decimal_posting():
    """The amount is correct at the Company's precision, and wrong only under a 2dp assumption."""
    entries_ = entries(credit="114.001", debit="100.000", tax="14.001")
    at_three = check(
        THREE, entries_, net="100.000", tax="14.001", total="114.001"
    )
    assert at_three.verified is True, at_three.reasons
    at_two = check(TWO, entries_, net="100.000", tax="14.001", total="114.001")
    assert at_two.verified is False


def test_each_row_is_rounded_at_the_configured_precision_then_merged():
    """ERPNext rounds each row at the Company precision before merging similar entries."""
    two_lines = [
        {"expense_account": "Expenses - ATL", "amount": "0.004", "cost_center": "Main - ATL"},
        {"expense_account": "Expenses - ATL", "amount": "0.004", "cost_center": "Main - ATL"},
    ]
    data = financial(net="0.008", tax="0", total="0.008")
    data["items"] = two_lines
    expense = [
        item
        for item in expected_gl(data, precision=THREE)
        if item.account == "Expenses - ATL"
    ][0]
    assert expense.amount == Decimal("0.008")



def test_approved_amounts_finer_than_the_company_precision_are_quantized():
    expected = expected_gl(
        financial(net="100.001", tax="14.00", total="114.001"), precision=TWO
    )
    for item in expected:
        assert item.amount == item.amount.quantize(Decimal("0.01"))
    # And a posting that carries those extra decimals is refused rather than rounded to fit.
    result = verify_gl(
        entries(credit="114.001", debit="100.001", tax="14.00"),
        expected,
        company=COMPANY,
        voucher_no=VOUCHER,
        precision=TWO,
    )
    assert result.verified is False
    assert any("more precision" in reason for reason in result.reasons)


# -- the pinned number-format table ---------------------------------------------------------------
def test_the_supported_mapping_matches_the_pinned_frappe_table():
    import json
    from pathlib import Path

    fixture_path = (
        Path(__file__).resolve().parents[1] / "fixtures" / "frappe_number_format_map.json"
    )
    fixture = json.loads(fixture_path.read_text())
    assert fixture["provenance"]["symbol"] == "NUMBER_FORMAT_MAP"
    assert fixture["provenance"]["commit"] == "fcf94125c523f1eecbd84f5fa4d59233a096b2b9"
    assert NUMBER_FORMAT_PRECISION == fixture["formats"]
    assert len(NUMBER_FORMAT_PRECISION) == 11


@pytest.mark.parametrize(
    "number_format,decimals",
    [
        ("#,###.##", 2),
        ("#.###,##", 2),
        ("# ###.##", 2),
        ("# ###,##", 2),
        ("#'###.##", 2),
        ("#, ###.##", 2),
        ("#,##,###.##", 2),
        ("#,###.###", 3),
        ("#.###", 0),
        ("#,###", 0),
        ("#.########", 8),
    ],
)
def test_every_pinned_format_resolves_to_its_precision(number_format, decimals):
    precision = CurrencyPrecision.from_number_format("USD", number_format, source="test")
    assert precision.decimals == decimals


@pytest.mark.parametrize("number_format", ["#,##0.00", "###,##0.00", "", "0.00", "#,###.## "])
def test_an_unknown_or_malformed_format_is_refused(number_format):
    with pytest.raises(PrecisionUnavailable):
        CurrencyPrecision.from_number_format("USD", number_format, source="test")


# -- the pinned precedence -----------------------------------------------------------------------
def config(**overrides) -> PrecisionConfiguration:
    values = dict(
        company="Acme Trading LLC",
        currency="USD",
        field_doctype="GL Entry",
        field_name="debit",
        field_type="Currency",
        field_options="Company:company:default_currency",
        field_precision=None,
        global_currency_precision_configured=False,
        global_currency_precision=None,
        global_number_format="#,###.##",
        use_number_format_from_currency=True,
        currency_number_format="#,###.###",
        effective_precision=3,
        effective_number_format="#,###.###",
        smallest_currency_fraction_value="0.01",
        source="frappe.model.meta.get_field_precision",
    )
    values.update(overrides)
    return PrecisionConfiguration(**values)


def test_an_explicit_docfield_precision_wins_over_every_currency_default():
    precision = resolve(
        config(
            field_precision=4,
            global_currency_precision_configured=True,
            global_currency_precision=0,
            currency_number_format="#,###.###",
            effective_precision=4,
            effective_number_format="",
        )
    )
    assert precision.decimals == 4
    assert precision.resolution == "docfield.precision"


def test_a_global_precision_overrides_a_conflicting_currency_format():
    precision = resolve(
        config(
            global_currency_precision_configured=True,
            global_currency_precision=2,
            currency_number_format="#,###.###",
            effective_precision=2,
            effective_number_format="",
        )
    )
    assert precision.decimals == 2
    assert precision.resolution == "global.currency_precision"


def test_a_configured_global_zero_is_a_real_precision():
    precision = resolve(
        config(
            global_currency_precision_configured=True,
            global_currency_precision=0,
            currency_number_format="#,###.###",
            effective_precision=0,
            effective_number_format="",
        )
    )
    assert precision.decimals == 0
    assert precision.minor_unit == Decimal("1")


def test_a_global_precision_applies_whether_the_currency_format_setting_is_on_or_off():
    for setting in (True, False):
        precision = resolve(
            config(
                global_currency_precision_configured=True,
                global_currency_precision=3,
                use_number_format_from_currency=setting,
                effective_precision=3,
                effective_number_format="",
            )
        )
        assert precision.decimals == 3


def test_the_currency_format_is_used_when_it_is_enabled_and_present():
    precision = resolve(config())
    assert precision.decimals == 3
    assert precision.resolution == "currency.number_format"


def test_the_global_format_is_used_when_the_currency_format_is_disabled():
    precision = resolve(
        config(
            use_number_format_from_currency=False,
            currency_number_format="#,###.###",
            effective_precision=2,
            effective_number_format="#,###.##",
        )
    )
    assert precision.decimals == 2
    assert precision.resolution == "global.number_format"


def test_an_empty_currency_format_falls_back_to_the_global_format():
    precision = resolve(
        config(
            currency_number_format="",
            effective_precision=2,
            effective_number_format="#,###.##",
        )
    )
    assert precision.decimals == 2
    assert precision.resolution == "global.number_format"


def test_a_missing_global_format_without_an_override_fails_closed():
    with pytest.raises(PrecisionUnavailable):
        resolve(config(global_number_format="", currency_number_format=""))


def test_a_site_whose_effective_precision_disagrees_with_its_configuration_is_refused():
    with pytest.raises(PrecisionUnavailable) as exc:
        resolve(config(effective_precision=2))
    assert "will not choose between them" in str(exc.value)


def test_a_site_whose_effective_format_disagrees_with_its_configuration_is_refused():
    with pytest.raises(PrecisionUnavailable):
        resolve(config(effective_number_format="#,###.##"))


def test_smallest_currency_fraction_value_never_overrides_the_resolved_precision():
    precision = resolve(
        config(
            global_currency_precision_configured=True,
            global_currency_precision=3,
            smallest_currency_fraction_value="0.01",
            effective_precision=3,
            effective_number_format="",
        )
    )
    assert precision.decimals == 3


# -- strict parsing of the Site-side response ----------------------------------------------------
def site_message(**overrides) -> dict:
    message = {
        "company": "Acme Trading LLC",
        "currency": "USD",
        "field": {
            "doctype": "GL Entry",
            "fieldname": "debit",
            "fieldtype": "Currency",
            "options": "Company:company:default_currency",
            "precision": None,
        },
        "global_currency_precision": {"configured": False, "value": None},
        "global_number_format": "#,###.##",
        "use_number_format_from_currency": True,
        "currency_number_format": "",
        "effective_precision": 2,
        "effective_number_format": "#,###.##",
        "smallest_currency_fraction_value": "0.01",
        "source": "frappe.model.meta.get_field_precision",
    }
    message.update(overrides)
    return message


def parsed(**overrides) -> PrecisionConfiguration:
    return PrecisionConfiguration.from_site_response(
        site_message(**overrides), company="Acme Trading LLC", currency="USD"
    )


def test_a_complete_site_response_is_parsed_and_resolved():
    precision = resolve(parsed())
    assert precision.decimals == 2
    assert precision.resolution == "global.number_format"


@pytest.mark.parametrize(
    "overrides",
    [
        {"company": "Acme Foods LLC"},
        {"currency": "EUR"},
        {"field": None},
        {"field": {"doctype": "Sales Invoice", "fieldname": "debit"}},
        {"field": {"doctype": "GL Entry", "fieldname": "remarks"}},
        {"global_currency_precision": None},
        {"global_currency_precision": {"configured": "yes", "value": None}},
        {"global_currency_precision": {"configured": True, "value": None}},
        {"global_currency_precision": {"configured": False, "value": 2}},
        {"use_number_format_from_currency": 1},
        {"effective_precision": "2"},
        {"effective_precision": True},
        {"effective_precision": None},
        {"source": ""},
    ],
)
def test_a_malformed_site_response_is_refused(overrides):
    with pytest.raises(PrecisionUnavailable):
        parsed(**overrides)


def test_a_non_object_response_is_refused():
    with pytest.raises(PrecisionUnavailable):
        PrecisionConfiguration.from_site_response(
            ["not", "a", "mapping"], company="Acme Trading LLC", currency="USD"
        )


# -- the GL Entry amount-field metadata the resolution depends on --------------------------------
def test_the_gl_entry_amount_fields_are_currency_fields_with_no_explicit_precision():
    """The pinned metadata is the reason the Company's currency decides the precision.

    If a future Site customized `debit` with an explicit precision, that would win instead, which is
    why the resolver reads the DocField metadata rather than assuming this shape.
    """
    import json
    from pathlib import Path

    fixture_path = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "erpnext_gl_entry_amount_fields.json"
    )
    fixture = json.loads(fixture_path.read_text())
    assert fixture["provenance"]["path"] == "erpnext/accounts/doctype/gl_entry/gl_entry.json"
    assert fixture["provenance"]["commit"] == "58f9eef4af9a05a9a37e20d095716f0da49e7edf"
    for name in ("debit", "credit"):
        field = fixture["fields"][name]
        assert field["fieldtype"] == "Currency"
        assert field["options"] == "Company:company:default_currency"
        assert field["precision"] is None


def test_a_site_that_customized_the_amount_field_precision_is_followed():
    precision = resolve(
        config(
            field_precision=6,
            global_currency_precision_configured=True,
            global_currency_precision=2,
            effective_precision=6,
            effective_number_format="",
        )
    )
    assert precision.decimals == 6
    assert precision.resolution == "docfield.precision"


def test_the_company_currency_is_not_the_invoice_currency():
    """The resolved precision belongs to the Company's currency, whatever the invoice is in."""
    precision = resolve(
        config(
            currency="AED",
            global_currency_precision_configured=True,
            global_currency_precision=2,
            effective_precision=2,
            effective_number_format="",
        )
    )
    assert precision.currency == "AED"


# -- the amount-field metadata is validated, not just parsed -------------------------------------
def amount_field(**overrides) -> dict:
    field = {
        "doctype": "GL Entry",
        "fieldname": "debit",
        "fieldtype": "Currency",
        "options": "Company:company:default_currency",
        "precision": None,
    }
    field.update(overrides)
    return field


def amount_config(fieldname: str, **overrides) -> PrecisionConfiguration:
    values = {"field_name": fieldname}
    values.update(overrides)
    return config(**values)


@pytest.mark.parametrize("fieldname", ["debit", "credit"])
def test_the_requested_amount_field_is_accepted_with_its_own_metadata(fieldname):
    parsed = PrecisionConfiguration.from_site_response(
        site_message(field=amount_field(fieldname=fieldname)),
        company=COMPANY,
        currency="USD",
        field_name=fieldname,
    )
    assert parsed.field_name == fieldname
    assert parsed.field_type == "Currency"
    assert parsed.field_options == "Company:company:default_currency"
    assert parsed.field_precision is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"doctype": "Sales Invoice"},
        {"doctype": "GL Entry " + "Child"},
        {"doctype": ""},
        {"doctype": None},
        {"fieldname": "remarks"},
        {"fieldname": "Debit"},
        {"fieldname": ""},
        {"fieldname": None},
        {"fieldtype": "Float"},
        {"fieldtype": "Data"},
        {"fieldtype": "currency"},
        {"fieldtype": ""},
        {"fieldtype": None},
        {"options": "currency"},
        {"options": "Company:company:default_currency " + "x"},
        {"options": "Currency"},
        {"options": ""},
        {"options": None},
    ],
)
def test_amount_field_metadata_that_does_not_match_the_requested_field_is_refused(overrides):
    with pytest.raises(PrecisionUnavailable):
        PrecisionConfiguration.from_site_response(
            site_message(field=amount_field(**overrides)),
            company=COMPANY,
            currency="USD",
            field_name="debit",
        )


def test_debit_metadata_cannot_answer_a_credit_request():
    with pytest.raises(PrecisionUnavailable) as exc:
        PrecisionConfiguration.from_site_response(
            site_message(field=amount_field()),
            company=COMPANY,
            currency="USD",
            field_name="credit",
        )
    assert "credit" in str(exc.value)


def test_credit_metadata_cannot_answer_a_debit_request():
    with pytest.raises(PrecisionUnavailable) as exc:
        PrecisionConfiguration.from_site_response(
            site_message(field=amount_field(fieldname="credit")),
            company=COMPANY,
            currency="USD",
            field_name="debit",
        )
    assert "debit" in str(exc.value)


def test_metadata_without_an_explicit_precision_is_unset_not_defaulted():
    field = amount_field()
    field.pop("precision")
    parsed = PrecisionConfiguration.from_site_response(
        site_message(field=field), company=COMPANY, currency="USD"
    )
    assert parsed.field_precision is None


def test_a_plausible_effective_answer_does_not_excuse_malformed_metadata():
    """The effective answer agreeing with the metadata is not what makes the metadata acceptable."""
    message = site_message(field=amount_field(options="Currency"))
    assert message["effective_precision"] == 2
    with pytest.raises(PrecisionUnavailable):
        PrecisionConfiguration.from_site_response(message, company=COMPANY, currency="USD")


# -- the two amount fields must agree on the effective precision ----------------------------------
def test_both_amount_fields_resolving_to_the_same_precision_is_accepted():
    precision = resolve_gl_entry_precision(amount_config("debit"), amount_config("credit"))
    assert precision.decimals == 3
    assert "both amount fields agree" in precision.source


def test_a_site_whose_two_amount_fields_resolve_to_different_precisions_is_refused():
    with pytest.raises(PrecisionUnavailable) as exc:
        resolve_gl_entry_precision(
            amount_config("debit"),
            amount_config(
                "credit",
                field_precision=2,
                effective_precision=2,
                effective_number_format="",
            ),
        )
    assert "GL Entry.debit" in str(exc.value) and "GL Entry.credit" in str(exc.value)


def test_a_site_whose_two_amount_fields_report_different_currencies_is_refused():
    with pytest.raises(PrecisionUnavailable):
        resolve_gl_entry_precision(
            amount_config("debit"), amount_config("credit", currency="AED")
        )


def test_a_site_whose_two_amount_fields_report_different_companies_is_refused():
    with pytest.raises(PrecisionUnavailable):
        resolve_gl_entry_precision(
            amount_config("debit"), amount_config("credit", company="Acme Foods LLC")
        )
