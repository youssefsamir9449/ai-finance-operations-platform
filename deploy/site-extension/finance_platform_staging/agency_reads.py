"""Permission-aware, snapshot-consistent complete reads for the agency Site.

This is deliberately one named POST operation. It never accepts a DocType or a query language outside
its allowlists, and it never exposes a generic RPC or raw SQL document reader. The rows themselves are
read through frappe.get_list(), so Frappe's document permissions, User Permissions, shares and
permission-query conditions remain in force.

The result is complete only while every page observes the same InnoDB REPEATABLE READ snapshot in the
same active Frappe request transaction. If the session or any participating table cannot establish
that contract, the method refuses before returning rows.
"""

from collections.abc import Mapping

import frappe

ALLOWED_DOCTYPES = frozenset(
    {
        "Customer",
        "Quotation",
        "Project",
        "Task",
        "Timesheet",
        "Sales Invoice",
        "Payment Entry",
    }
)
COMPANY_SCOPED_DOCTYPES = frozenset(
    {"Quotation", "Project", "Timesheet", "Sales Invoice", "Payment Entry"}
)
ALLOWED_FILTER_OPERATORS = frozenset({"=", "like"})
MAX_ROWS = 500
MAX_PAGE_SIZE = 100
AGENCY_COMPANY_CONFIG_KEY = "finance_platform_staging_agency_company"

# get_list's row query is permission-aware. These are the InnoDB tables whose data participates in
# the document and permission decisions made by that query.
PERMISSION_TABLES = (
    "tabUser",
    "tabHas Role",
    "tabUser Permission",
    "tabDocPerm",
    "tabDocShare",
    "tabRole",
    "tabDocType",
    "tabDocField",
    "tabCustom Field",
)


def _refuse(message, exception=frappe.ValidationError):
    frappe.throw(message, exception)


def _session_isolation():
    """Read the active MariaDB session isolation level without guessing a default."""
    probes = (
        ("transaction_isolation", "SHOW SESSION VARIABLES LIKE 'transaction_isolation'"),
        ("tx_isolation", "SHOW SESSION VARIABLES LIKE 'tx_isolation'"),
    )
    for expected_name, query in probes:
        try:
            rows = frappe.db.sql(query, as_dict=True)
        except Exception as exc:
            _refuse(
                "MariaDB session isolation could not be established "
                f"({type(exc).__name__}); a complete read cannot claim a shared snapshot"
            )
        if not isinstance(rows, (list, tuple)):
            _refuse("MariaDB returned malformed session isolation metadata")
        if not rows:
            continue
        if len(rows) != 1 or not isinstance(rows[0], Mapping):
            _refuse("MariaDB returned ambiguous session isolation metadata")
        values = {str(key).casefold(): value for key, value in rows[0].items()}
        if set(values) != {"variable_name", "value"}:
            _refuse("MariaDB returned malformed session isolation fields")
        if str(values["variable_name"]).casefold() != expected_name:
            _refuse("MariaDB returned a different isolation variable than the one requested")
        raw = values["value"]
        if not isinstance(raw, str) or not raw.strip():
            _refuse("MariaDB returned an empty session isolation value")
        return raw.strip().upper().replace("_", "-").replace(" ", "-")
    _refuse("MariaDB exposes neither transaction_isolation nor tx_isolation")


def _require_snapshot_transaction(doctype):
    """Require one active, non-autocommit MariaDB REPEATABLE READ transaction."""
    if getattr(frappe.db, "db_type", None) != "mariadb":
        _refuse("complete agency reads require MariaDB; the current database type is not verified")

    isolation = _session_isolation()
    if isolation != "REPEATABLE-READ":
        _refuse(
            "complete agency reads require session isolation REPEATABLE READ; "
            f"the current session uses {isolation or 'an unknown level'}"
        )

    try:
        auto_rows = frappe.db.sql(
            "SELECT @@session.autocommit AS autocommit",
            as_dict=True,
        )
        transaction_rows = frappe.db.sql(
            "SHOW SESSION STATUS LIKE 'In_transaction'",
            as_dict=True,
        )
    except Exception as exc:
        _refuse(
            "the active MariaDB transaction could not be verified "
            f"({type(exc).__name__})"
        )
    if (
        not isinstance(auto_rows, (list, tuple))
        or len(auto_rows) != 1
        or not isinstance(auto_rows[0], Mapping)
    ):
        _refuse("MariaDB returned malformed autocommit metadata")
    autocommit = auto_rows[0].get("autocommit")
    if str(autocommit).strip() not in {"0", "0.0"}:
        _refuse("complete agency reads require autocommit to be disabled")
    if (
        not isinstance(transaction_rows, (list, tuple))
        or len(transaction_rows) != 1
        or not isinstance(transaction_rows[0], Mapping)
    ):
        _refuse("MariaDB did not prove that the Frappe request transaction is active")
    status = {str(key).casefold(): value for key, value in transaction_rows[0].items()}
    if set(status) != {"variable_name", "value"}:
        _refuse("MariaDB returned malformed transaction-status metadata")
    if str(status["variable_name"]).casefold() != "in_transaction":
        _refuse("MariaDB returned an unexpected transaction-status variable")
    if str(status["value"]).strip().upper() not in {"1", "ON"}:
        _refuse("the Frappe request has no active MariaDB transaction to provide a snapshot")

    tables = (f"tab{doctype}", *PERMISSION_TABLES)
    placeholders = ", ".join(["%s"] * len(tables))
    try:
        rows = frappe.db.sql(
            "SELECT TABLE_NAME AS table_name, ENGINE AS engine "
            "FROM information_schema.TABLES "
            f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ({placeholders})",
            tables,
            as_dict=True,
        )
    except Exception as exc:
        _refuse(
            "the storage engines for the document and permission tables could not be verified "
            f"({type(exc).__name__})"
        )
    if not isinstance(rows, (list, tuple)) or not all(isinstance(row, Mapping) for row in rows):
        _refuse("MariaDB returned malformed storage-engine metadata")

    engines = {
        str(row.get("table_name") or ""): str(row.get("engine") or "").casefold()
        for row in rows
    }
    missing = sorted(set(tables) - set(engines))
    nontransactional = sorted(
        table for table in tables if engines.get(table) != "innodb"
    )
    if missing or nontransactional:
        details = []
        if missing:
            details.append(f"missing tables: {missing}")
        if nontransactional:
            details.append(
                "tables not verified as InnoDB: "
                + str({table: engines.get(table) or "unknown" for table in nontransactional})
            )
        _refuse("a stable permission-aware snapshot cannot be established (" + "; ".join(details) + ")")


def _validate_filter(meta, condition, index):
    if not isinstance(condition, (list, tuple)) or len(condition) != 3:
        _refuse(f"filter {index} must be exactly [field, operator, value]")
    fieldname, operator, value = condition
    if not isinstance(fieldname, str) or not fieldname.strip():
        _refuse(f"filter {index} has no field name")
    if fieldname != "name" and not meta.has_field(fieldname):
        _refuse(f"filter {index} names unsupported field {fieldname!r}")
    if operator not in ALLOWED_FILTER_OPERATORS:
        _refuse(f"filter {index} uses unsupported operator {operator!r}")
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        _refuse(f"filter {index} has an unsupported value type")
    if isinstance(value, str) and (not value or len(value) > 2000):
        _refuse(f"filter {index} has an empty or oversized value")
    if operator == "like" and not isinstance(value, str):
        _refuse(f"filter {index} uses like with a non-text value")
    return [fieldname, operator, value]


def _validated_filters(doctype, raw_filters, meta, company):
    if not isinstance(raw_filters, list) or len(raw_filters) > 20:
        _refuse("filters must be a list containing no more than 20 conditions")
    filters = [
        _validate_filter(meta, condition, index)
        for index, condition in enumerate(raw_filters)
    ]

    if doctype in COMPANY_SCOPED_DOCTYPES:
        configured_company = frappe.conf.get(AGENCY_COMPANY_CONFIG_KEY)
        if not isinstance(configured_company, str) or not configured_company.strip():
            _refuse(
                f"the Site must configure {AGENCY_COMPANY_CONFIG_KEY} before agency reads are enabled"
            )
        if company != configured_company.strip():
            _refuse("the requested Company does not match the Site's independently configured agency Company",
                    frappe.PermissionError)
        company_filters = [row for row in filters if row[0] == "company"]
        if len(company_filters) != 1 or company_filters[0] != ["company", "=", configured_company.strip()]:
            _refuse("a Company-scoped complete read must contain exactly the Site's Company equality filter",
                    frappe.PermissionError)
    elif company not in (None, ""):
        _refuse("a non-Company-scoped read must not supply a Company authority")

    return filters


def _validated_fields(doctype, raw_fields, meta):
    if not isinstance(raw_fields, list) or not raw_fields:
        _refuse("fields must be a non-empty list")
    if len(raw_fields) > 40 or not all(
        isinstance(field, str) and field.strip() for field in raw_fields
    ):
        _refuse("fields contains malformed or excessive entries")
    if len(set(raw_fields)) != len(raw_fields):
        _refuse("fields must not contain duplicates")
    for fieldname in raw_fields:
        if fieldname != "name" and not meta.has_field(fieldname):
            _refuse(f"requested field {fieldname!r} does not exist on {doctype}")
    if "name" not in raw_fields:
        _refuse("the name identity field is required")
    if doctype in COMPANY_SCOPED_DOCTYPES and "company" not in raw_fields:
        _refuse("Company-scoped complete reads must request the company field")
    return list(raw_fields)


@frappe.whitelist(methods=["POST"])
def complete_read(doctype=None, filters=None, fields=None, company=None, max_rows=None, page_size=None):
    """Return a complete permission-aware result from one verified transaction snapshot."""
    if not isinstance(doctype, str) or doctype not in ALLOWED_DOCTYPES:
        _refuse(f"{doctype!r} is not an agency DocType this endpoint may read")
    if isinstance(max_rows, bool) or max_rows != MAX_ROWS:
        _refuse(f"complete agency reads use the fixed maximum of {MAX_ROWS} rows")
    if isinstance(page_size, bool) or not isinstance(page_size, int):
        _refuse("page_size must be an integer")
    if page_size < 1 or page_size > MAX_PAGE_SIZE:
        _refuse(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    # Check the request/session contract before the first document query. Every following page uses
    # frappe.get_list in this same request and the same already-active REPEATABLE READ transaction.
    _require_snapshot_transaction(doctype)
    meta = frappe.get_meta(doctype)
    validated_fields = _validated_fields(doctype, fields, meta)
    validated_filters = _validated_filters(doctype, filters, meta, company)

    rows = []
    seen = set()
    offset = 0
    while True:
        requested = min(page_size, MAX_ROWS + 1 - len(rows))
        page = frappe.get_list(
            doctype,
            filters=validated_filters,
            fields=validated_fields,
            order_by="name asc",
            start=offset,
            page_length=requested,
        )
        if not isinstance(page, (list, tuple)):
            _refuse("Frappe returned a malformed list page")
        if not page:
            break
        if len(page) > requested:
            _refuse("Frappe returned more rows than the requested page length")

        for index, row in enumerate(page):
            if not isinstance(row, Mapping):
                _refuse(f"Frappe row {index} is not an object")
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                _refuse("Frappe returned a row without a valid document identity")
            missing = [field for field in validated_fields if field not in row]
            if missing:
                _refuse(
                    f"Frappe row is missing requested fields: {', '.join(missing)}"
                )
            if name in seen:
                _refuse(f"Frappe returned duplicate document identity {name!r}")
            if doctype in COMPANY_SCOPED_DOCTYPES and row.get("company") != company:
                _refuse("Frappe returned a row outside the agency Company", frappe.PermissionError)
            seen.add(name)
            rows.append(dict(row))
            if len(rows) > MAX_ROWS:
                _refuse(f"the result exceeds the {MAX_ROWS}-row completeness maximum")

        offset += len(page)

    return {
        "doctype": doctype,
        "company": company if doctype in COMPANY_SCOPED_DOCTYPES else None,
        "rows": rows,
        "snapshot": "mariadb-innodb-repeatable-read",
    }
