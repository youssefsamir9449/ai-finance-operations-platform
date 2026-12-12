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
from typing import Any, Mapping

import frappe

from finance_platform_erpnext import guard, identity

#: The read-only contract, unchanged from the documented matching capability.
MATCH_CONTRACT = "finance-platform.purchase-invoice-match.v1"
#: The write contract: one identity, one transaction, an explicit outcome.
ENSURE_CONTRACT = "finance-platform.purchase-invoice-ensure.v1"
#: What this app answers about itself.
CAPABILITY_CONTRACT = "finance-platform.purchase-invoice-identity-capability.v1"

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

    rows = frappe.get_all(
        "Purchase Invoice",
        filters={"company": company, "bill_no": bill_no, "supplier": supplier},
        fields=list(MATCH_FIELDS),
        order_by="name asc",
        limit_page_length=2,
    )
    matches = [
        {
            "doctype": "Purchase Invoice",
            "name": str(row.get("name") or ""),
            "company": row.get("company"),
            "docstatus": row.get("docstatus"),
        }
        for row in rows
    ]
    return {
        "contract": MATCH_CONTRACT,
        "authorized": True,
        "company": company,
        "identity": {"bill_no": bill_no, "supplier": supplier},
        "complete": True,
        "match_count": len(matches),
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


@frappe.whitelist(methods=["GET"])
def purchase_invoice_identity_capability():
    """What this Site implements, and how the identity guarantee is enforced.

    Read-only, and answered only to the configured principal: a capability probe that anyone could
    call would be a directory of the Site's integration surface.
    """
    match_role, ensure_role = guard.authorized_roles()
    principal = guard.require_principal(roles=[match_role])
    return {
        "contract": CAPABILITY_CONTRACT,
        "match_contract": MATCH_CONTRACT,
        "ensure_contract": ENSURE_CONTRACT,
        "identity_doctype": identity.DOCTYPE,
        "uniqueness": "database primary key of the identity DocType",
        "database": str(frappe.db.db_type or ""),
        "authorized_as": principal,
    }
