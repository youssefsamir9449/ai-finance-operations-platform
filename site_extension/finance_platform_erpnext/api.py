"""The whitelisted methods a customer Site exposes to the platform.

Three methods, each narrower than the last:

``find_purchase_invoice_matches``
    read-only, returns the document identities that carry one exact business identity.

``ensure_purchase_invoice_draft``
    one database transaction that either creates the Draft Purchase Invoice and reserves its
    identity, or returns the invoice that already owns the identity.

``purchase_invoice_identity_capability``
    read-only, answers with the contract versions this Site implements and how its uniqueness is
    enforced, so the platform can refuse a Site that cannot honour them.

None of them is a general query facility: no DocType parameter, no filters, no projections, no
ordering, no paging, no SQL, and no lifecycle field from the caller.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

import frappe

from finance_platform_erpnext import guard, identity

#: The read-only contract, unchanged from the documented matching capability.
MATCH_CONTRACT = "finance-platform.purchase-invoice-match.v2"
#: The write contract: one identity, one transaction, an explicit outcome.
ENSURE_CONTRACT = "finance-platform.purchase-invoice-ensure.v1"
#: What this app answers about itself.
CAPABILITY_CONTRACT = "finance-platform.purchase-invoice-identity-capability.v2"

SUPPORTED_FRAPPE_MAJOR_VERSIONS = frozenset({15, 16})
BACKFILL_PATCH = "finance_platform_erpnext.patches.v1_0.backfill_purchase_invoice_identities"
REQUIRED_IDENTITY_COLUMNS = frozenset(
    {"name", "reservation_key", "identity_tuple", "company", "bill_no", "supplier", "purchase_invoice"}
)

#: Fields a caller may never set. A Draft created through this endpoint is created by the platform,
#: not defined by it: the document's lifecycle, identity and audit fields belong to the Site.
FORBIDDEN_DOCUMENT_FIELDS = frozenset(
    {
        "doctype",
        "name",
        "docstatus",
        "status",
        "owner",
        "creation",
        "modified",
        "modified_by",
        "amended_from",
        "amendment_date",
        "__islocal",
        "__unsaved",
        "idx",
        "parent",
        "parentfield",
        "parenttype",
    }
)

#: The fields the read-only match returns. Nothing about amounts, children or the supplier.
MATCH_FIELDS = ("name", "company", "docstatus")


def _as_mapping(raw: Any, *, label: str) -> Mapping[str, Any]:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise frappe.ValidationError(f"{label} is not valid JSON") from exc
        if isinstance(parsed, Mapping):
            return parsed
    raise frappe.ValidationError(f"{label} must be an object")


def _required_text(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise frappe.ValidationError(f"{label} is required")
    return value


def _match_identity(company: Any, bill_no: Any, supplier: Any) -> tuple[str, str, str]:
    company = guard.require_company(company)
    bill_no = _required_text(bill_no, label="bill_no")
    supplier = _required_text(supplier, label="supplier")
    # The key derivation refuses anything unusable, and never normalises a value.
    identity.canonical_identity(company, bill_no, supplier)
    return company, bill_no, supplier


@frappe.whitelist(methods=["GET"])
def find_purchase_invoice_matches(company=None, bill_no=None, supplier=None):
    """Return the identities of the Purchase Invoices that carry this exact business identity.

    The query deliberately runs through ``frappe.get_all`` inside this one-purpose method: a normal
    List is permission-filtered, and a matching invoice hidden by User Permissions or a
    permission-query condition would be absent from a valid empty List response. The bypass is
    bounded by the authorization above it and by the exact three-column projection below.
    """
    match_role, _ensure_role = guard.authorized_roles()
    guard.require_principal(roles=[match_role])
    company, bill_no, supplier = _match_identity(company, bill_no, supplier)

    filters = {"company": company, "bill_no": bill_no, "supplier": supplier}
    # One bounded query provides one coherent snapshot. The third row is only an overflow
    # sentinel; no unbounded result or separate COUNT snapshot is exposed to the caller.
    rows = frappe.get_all(
        "Purchase Invoice",
        filters=filters,
        fields=list(MATCH_FIELDS),
        order_by="name asc",
        limit_page_length=3,
    )
    overflow = len(rows) > 2
    matches = [
        {
            "doctype": "Purchase Invoice",
            "name": str(row.get("name") or ""),
            "company": row.get("company"),
            "docstatus": row.get("docstatus"),
        }
        for row in rows[:2]
    ]
    return {
        "contract": MATCH_CONTRACT,
        "authorized": True,
        "company": company,
        "identity": {"bill_no": bill_no, "supplier": supplier},
        "complete": not overflow,
        "overflow": overflow,
        "match_count": None if overflow else len(matches),
        "match_count_lower_bound": 3 if overflow else None,
        "matches": matches,
    }


def _validated_document(raw: Any, *, company: str, bill_no: str, supplier: str) -> dict[str, Any]:
    document = dict(_as_mapping(raw, label="document"))
    forbidden = sorted(set(document) & FORBIDDEN_DOCUMENT_FIELDS)
    if forbidden:
        raise frappe.ValidationError(
            f"the document may not set {', '.join(forbidden)}; this endpoint creates a Draft"
        )
    for field, expected in (("company", company), ("bill_no", bill_no), ("supplier", supplier)):
        if document.get(field) != expected:
            raise frappe.ValidationError(
                f"the document {field} must equal the identity the request names"
            )
    if not isinstance(document.get("items"), (list, tuple)) or not document["items"]:
        raise frappe.ValidationError("the document must carry its items")
    return document


def _response(*, outcome: str, document: Mapping[str, Any], company: str, bill_no: str, supplier: str, principal: str, role: str):
    name = document.get("name")
    docstatus = document.get("docstatus")
    if not isinstance(name, str) or not name.strip():
        raise frappe.ValidationError("the Purchase Invoice has no valid document identity")
    if type(docstatus) is not int:
        raise frappe.ValidationError("the Purchase Invoice has no valid lifecycle state")
    if document.get("company") != company:
        raise frappe.ValidationError("the Purchase Invoice is not attributed to the requested Company")
    if document.get("bill_no") != bill_no or document.get("supplier") != supplier:
        raise frappe.ValidationError("the Purchase Invoice does not carry the requested identity")
    return {
        "contract": ENSURE_CONTRACT,
        "outcome": outcome,
        "authorized": True,
        "authorized_as": principal,
        "authorized_role": role,
        "company": company,
        "identity": {"bill_no": bill_no, "supplier": supplier},
        "doctype": "Purchase Invoice",
        "name": name,
        "docstatus": docstatus,
    }


def _existing_owner(
    company: str, bill_no: str, supplier: str, *, current_read: bool = False
) -> tuple[str, Mapping[str, Any]] | None:
    """The invoice that owns this identity, if a reservation already names one.

    Winner recovery passes current_read=True after rolling back its savepoint. The initial
    preflight remains a normal read; recovery must not reuse its older transaction snapshot.
    """
    key = identity.identity_key(company, bill_no, supplier)
    row = identity.reservation_row(key, for_update=current_read)
    if row is None:
        return None
    owner = identity._verified(row, company=company, bill_no=bill_no, supplier=supplier)
    document = identity.owning_document(owner)
    name = identity.validate_owner(document, company=company, bill_no=bill_no, supplier=supplier)
    assert document is not None
    return name, document


@frappe.whitelist(methods=["POST"])
def ensure_purchase_invoice_draft(company=None, bill_no=None, supplier=None, document=None):
    """Create the Draft Purchase Invoice for one identity, or return the one that owns it.

    The whole decision - reserve, create, or adopt - happens inside the request's transaction. There
    is no commit here and no second transaction: the reservation and the invoice are written
    together or not at all.
    """
    match_role, ensure_role = guard.authorized_roles()
    # Both authorities are required: this call matches and it creates.
    principal = guard.require_principal(roles=[match_role, ensure_role])
    company, bill_no, supplier = _match_identity(company, bill_no, supplier)
    payload = _validated_document(document, company=company, bill_no=bill_no, supplier=supplier)

    existing = _existing_owner(company, bill_no, supplier)
    if existing is not None:
        name, owner = existing
        docstatus = owner.get("docstatus")
        if docstatus != 0:
            raise frappe.ValidationError(
                f"Purchase Invoice {name} owns this identity and is not a Draft; refusing to create "
                "another invoice for it"
            )
        return _response(
            outcome="existing",
            document=owner,
            company=company,
            bill_no=bill_no,
            supplier=supplier,
            principal=principal,
            role=ensure_role,
        )

    marker = f"fp_ensure_{identity.identity_key(company, bill_no, supplier)[:16]}"
    frappe.db.savepoint(marker)
    try:
        invoice = frappe.get_doc({"doctype": "Purchase Invoice", **payload})
        invoice.insert()
    except identity.IdentityConflict as conflict:
        # Another transaction committed the reservation first. This one's attempted invoice is
        # rolled back to the savepoint and never reaches the database.
        frappe.db.rollback(save_point=marker)
        winner_name, winner = _recover(company, bill_no, supplier, conflict)
        return _response(
            outcome="existing",
            document=winner,
            company=company,
            bill_no=bill_no,
            supplier=supplier,
            principal=principal,
            role=ensure_role,
        )
    except Exception:
        frappe.db.rollback(save_point=marker)
        raise
    else:
        frappe.db.release_savepoint(marker)

    return _response(
        outcome="created",
        document={
            "name": invoice.name,
            "company": invoice.get("company"),
            "bill_no": invoice.get("bill_no"),
            "supplier": invoice.get("supplier"),
            "docstatus": invoice.docstatus,
        },
        company=company,
        bill_no=bill_no,
        supplier=supplier,
        principal=principal,
        role=ensure_role,
    )


def _recover(company: str, bill_no: str, supplier: str, conflict: identity.IdentityConflict):
    """Read the winner of a reservation race and prove it is the invoice this identity names."""
    recovered = _existing_owner(company, bill_no, supplier, current_read=True)
    if recovered is None:
        # The winner's transaction has not committed its invoice yet, or its reservation is gone.
        # Neither is a state this endpoint may paper over by creating a second invoice.
        raise frappe.ValidationError(
            f"the identity was reserved by {conflict.owner} while this request was creating, and the "
            "owning Purchase Invoice cannot be read yet; retry the request"
        )
    name, owner = recovered
    if owner.get("docstatus") != 0:
        raise frappe.ValidationError(
            f"Purchase Invoice {name} won this identity and is not a Draft; refusing to adopt it"
        )
    return name, owner


def _version_components(value: Any, *, label: str) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise frappe.ValidationError(f"{label} is not an identifiable version")
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", value.strip())
    if match is None:
        raise frappe.ValidationError(f"{label} is not an identifiable version")
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _reservation_schema() -> tuple[list[str], list[str]]:
    """Verify DocType metadata and the physical table's actual primary key."""
    if not frappe.db.exists("DocType", identity.DOCTYPE):
        raise frappe.ValidationError("the Purchase Invoice identity reservation DocType is not installed")

    meta = frappe.get_meta(identity.DOCTYPE)
    if getattr(meta, "autoname", None) != "field:reservation_key":
        raise frappe.ValidationError("the identity DocType does not name records from reservation_key")
    fields = {getattr(field, "fieldname", None): field for field in getattr(meta, "fields", [])}
    required_fields = REQUIRED_IDENTITY_COLUMNS - {"name"}
    if not required_fields.issubset(fields):
        raise frappe.ValidationError("the identity DocType is missing required reservation fields")
    key_field = fields["reservation_key"]
    if (
        getattr(key_field, "fieldtype", None) != "Data"
        or getattr(key_field, "unique", 0) not in (1, True)
        or getattr(key_field, "reqd", 0) not in (1, True)
        or getattr(key_field, "length", 0) != 64
    ):
        raise frappe.ValidationError("reservation_key is not the required unique 64-character field")

    columns = sorted(set(frappe.db.get_table_columns(identity.DOCTYPE)))
    if not REQUIRED_IDENTITY_COLUMNS.issubset(columns):
        raise frappe.ValidationError("the physical identity reservation table is missing required columns")

    table_name = "tab" + identity.DOCTYPE
    if frappe.db.db_type == "mariadb":
        rows = frappe.db.sql(
            "SELECT COLUMN_NAME AS column_name "
            "FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND CONSTRAINT_NAME = 'PRIMARY' "
            "ORDER BY ORDINAL_POSITION",
            (table_name,),
            as_dict=True,
        )
    elif frappe.db.db_type == "postgres":
        rows = frappe.db.sql(
            "SELECT kcu.column_name AS column_name "
            "FROM information_schema.key_column_usage kcu "
            "JOIN information_schema.table_constraints tc "
            "ON tc.constraint_name = kcu.constraint_name "
            "AND tc.table_schema = kcu.table_schema AND tc.table_name = kcu.table_name "
            "WHERE tc.table_schema = current_schema() AND tc.table_name = %s "
            "AND tc.constraint_type = 'PRIMARY KEY' ORDER BY kcu.ordinal_position",
            (table_name,),
            as_dict=True,
        )
    else:
        raise frappe.ValidationError("the active database engine is not supported by the identity contract")
    primary_key = [str(row.get("column_name") or "") for row in rows]
    if primary_key != ["name"]:
        raise frappe.ValidationError(
            "the identity reservation table does not have the required physical PRIMARY KEY on name"
        )
    return columns, primary_key


def _database_facts(frappe_major: int) -> tuple[str, str, str]:
    database = str(frappe.db.db_type or "").lower()
    if database == "mariadb":
        rows = frappe.db.sql(
            "SELECT VERSION() AS database_version, @@transaction_isolation AS transaction_isolation",
            as_dict=True,
        )
        minimum = (10, 6, 6) if frappe_major == 15 else (11, 8, 0)
    elif database == "postgres":
        rows = frappe.db.sql(
            "SELECT current_setting('server_version') AS database_version, "
            "current_setting('transaction_isolation') AS transaction_isolation",
            as_dict=True,
        )
        minimum = (9, 0, 0)
    else:
        raise frappe.ValidationError("the active database engine is not supported by the identity contract")
    if len(rows) != 1:
        raise frappe.ValidationError("the active database did not report its server version and isolation level")
    database_version = str(rows[0].get("database_version") or "")
    isolation = str(rows[0].get("transaction_isolation") or "")
    version = _version_components(database_version, label="database server")
    if version < minimum:
        raise frappe.ValidationError(
            f"database server {database_version!r} is below the supported minimum for Frappe {frappe_major}"
        )
    normalized_isolation = isolation.strip().replace("-", " ").lower()
    if normalized_isolation not in {
        "read uncommitted", "read committed", "repeatable read", "serializable"
    }:
        raise frappe.ValidationError("the active database did not report a recognized transaction isolation level")
    # PostgreSQL's REPEATABLE READ keeps the transaction snapshot fixed; FOR UPDATE cannot
    # turn it into a MariaDB-style current read of a row committed after that snapshot. The
    # duplicate-recovery contract therefore requires statement-level READ COMMITTED on PostgreSQL.
    if database == "postgres" and normalized_isolation != "read committed":
        raise frappe.ValidationError(
            "PostgreSQL identity recovery requires READ COMMITTED transaction isolation"
        )
    return database, database_version, isolation


def _verify_backfill_coverage() -> tuple[int, int]:
    """Prove every current complete invoice identity has its own verified reservation.

    Historical reservation rows are intentionally permanent: an invoice may have changed identity
    or been deleted after processing. They remain valid locks and are not treated as failed coverage.
    The Patch Log alone is not enough because uninstalling the app drops its DocType table while the
    framework's Patch Log can remain; this read-only scan detects that state after reinstall.
    """
    expected: dict[str, str] = {}
    start = 0
    while True:
        invoices = frappe.get_all(
            "Purchase Invoice",
            fields=["name", "company", "bill_no", "supplier"],
            order_by="name asc",
            limit_start=start,
            limit_page_length=500,
        )
        if not invoices:
            break
        for invoice in invoices:
            if not identity.is_complete(invoice):
                continue
            key = identity.identity_key(
                invoice.get("company"), invoice.get("bill_no"), invoice.get("supplier")
            )
            name = invoice.get("name")
            if not isinstance(name, str) or not name.strip():
                raise frappe.ValidationError("a complete Purchase Invoice has no valid document name")
            if key in expected:
                raise frappe.ValidationError(
                    f"multiple current Purchase Invoices carry the same identity key {key}"
                )
            expected[key] = name
        start += 500

    actual: dict[str, str] = {}
    start = 0
    while True:
        reservations = frappe.get_all(
            identity.DOCTYPE,
            fields=[
                "name", "company", "bill_no", "supplier", "identity_tuple", "purchase_invoice"
            ],
            order_by="name asc",
            limit_start=start,
            limit_page_length=500,
        )
        if not reservations:
            break
        for reservation in reservations:
            key = reservation.get("name")
            if not isinstance(key, str) or not key or key in actual:
                raise frappe.ValidationError("the identity reservation table contains an invalid or repeated key")
            owner = identity._verified(
                reservation,
                company=reservation.get("company"),
                bill_no=reservation.get("bill_no"),
                supplier=reservation.get("supplier"),
            )
            actual[key] = owner
        start += 500

    for key, invoice_name in expected.items():
        if actual.get(key) != invoice_name:
            raise frappe.ValidationError(
                f"Purchase Invoice {invoice_name} is missing its verified identity reservation"
            )
    return len(expected), len(actual)


@frappe.whitelist(methods=["GET"])
def purchase_invoice_identity_capability():
    """Return readiness only after verifying the installed Site, physical schema and backfill.

    This is read-only. It never runs a migration or repairs an incomplete installation.
    """
    match_role, _ensure_role = guard.authorized_roles()
    principal = guard.require_principal(roles=[match_role])

    frappe_version = str(getattr(frappe, "__version__", "") or "")
    frappe_major, _minor, _patch = _version_components(frappe_version, label="Frappe")
    if frappe_major not in SUPPORTED_FRAPPE_MAJOR_VERSIONS:
        raise frappe.ValidationError(f"Frappe {frappe_version!r} is not a supported version")

    database, database_version, isolation = _database_facts(frappe_major)
    columns, primary_key = _reservation_schema()

    if not frappe.db.exists("DocType", "Patch Log"):
        raise frappe.ValidationError("Frappe Patch Log is unavailable; backfill readiness cannot be verified")
    applied_patch = frappe.db.get_value(
        "Patch Log", {"patch": BACKFILL_PATCH, "skipped": 0}, "patch", cache=False
    )
    if applied_patch != BACKFILL_PATCH:
        raise frappe.ValidationError(
            "the Purchase Invoice identity backfill patch has not completed successfully on this Site"
        )
    invoice_count, reservation_count = _verify_backfill_coverage()

    return {
        "contract": CAPABILITY_CONTRACT,
        "match_contract": MATCH_CONTRACT,
        "ensure_contract": ENSURE_CONTRACT,
        "identity_doctype": identity.DOCTYPE,
        "uniqueness": "database primary key of the identity DocType",
        "database": database,
        "database_version": database_version,
        "transaction_isolation": isolation,
        "frappe_version": frappe_version,
        "doctype_installed": True,
        "schema_columns": columns,
        "identity_primary_key": primary_key,
        "identity_autoname": "field:reservation_key",
        "identity_unique_field": "reservation_key",
        "schema_verified": True,
        "backfill_patch": BACKFILL_PATCH,
        "backfill_completed": True,
        "backfill_coverage_verified": True,
        "backfill_invoice_count": invoice_count,
        "backfill_reservation_count": reservation_count,
        "ready": True,
        "authorized_as": principal,
    }
