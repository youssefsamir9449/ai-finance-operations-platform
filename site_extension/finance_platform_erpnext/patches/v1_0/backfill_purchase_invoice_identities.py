"""Backfill identity reservations for the Purchase Invoices a Site already has.

The guarantee this app adds is only real if it also holds for documents that existed before the app
was installed. So the patch:

1. reads every Purchase Invoice that carries a complete identity;
2. counts them by identity and stops, before writing anything, if any identity is held by more than
   one invoice - the Site already contains a duplicate, and choosing a winner here would be the
   platform deciding which of two accounting documents is the real one;
3. otherwise writes one reservation per identity, verifying each one against the invoice it names;
4. reports the invoices whose identity is incomplete, which are deliberately not reserved.

The patch writes nothing when step 2 finds a conflict: a partially applied guarantee is worse than
none, because it looks enforced. It is safe to rerun.
"""

from __future__ import annotations

import frappe

from finance_platform_erpnext import identity

PAGE = 500


def _complete_invoices():
    """Every Purchase Invoice with a complete identity, oldest name first, one page at a time."""
    start = 0
    while True:
        rows = frappe.get_all(
            "Purchase Invoice",
            filters={"bill_no": ["is", "set"]},
            fields=["name", "company", "bill_no", "supplier", "docstatus"],
            order_by="name asc",
            limit_start=start,
            limit_page_length=PAGE,
        )
        if not rows:
            return
        for row in rows:
            if identity.is_complete(row):
                yield row
        start += PAGE


def _all_invoices():
    """Every Purchase Invoice, for the incomplete-identity count."""
    start = 0
    while True:
        rows = frappe.get_all(
            "Purchase Invoice",
            fields=["name", "company", "bill_no", "supplier"],
            order_by="name asc",
            limit_start=start,
            limit_page_length=PAGE,
        )
        if not rows:
            return
        yield from rows
        start += PAGE


def _conflicts() -> list[dict]:
    """Identities held by more than one Purchase Invoice, with the names, and nothing written."""
    holders: dict[tuple[str, str, str], list[str]] = {}
    for row in _complete_invoices():
        key = (row["company"], row["bill_no"], row["supplier"])
        holders.setdefault(key, []).append(row["name"])
    return [
        {"company": company, "bill_no": bill_no, "supplier": supplier, "documents": names}
        for (company, bill_no, supplier), names in sorted(holders.items())
        if len(names) > 1
    ]


def _refuse(conflicts: list[dict]) -> None:
    lines = [
        f"{item['company']} / {item['bill_no']} / {item['supplier']}: "
        f"{', '.join(item['documents'])}"
        for item in conflicts
    ]
    message = (
        "this Site already holds more than one Purchase Invoice for the same supplier invoice "
        "identity, so the uniqueness guarantee cannot be enabled. Nothing was reserved. An operator "
        "must resolve each group before the app is installed:\n" + "\n".join(lines)
    )
    frappe.log_error(title="Purchase Invoice identity backfill refused", message=message)
    frappe.throw(message, title="Duplicate supplier invoice identities")


def _reserve(row: dict) -> bool:
    """One reservation, verified against the invoice it names. Returns True when one was written."""
    company, bill_no, supplier = row["company"], row["bill_no"], row["supplier"]
    key = identity.identity_key(company, bill_no, supplier)
    existing = identity.reservation_row(key)
    if existing is not None:
        owner = identity._verified(existing, company=company, bill_no=bill_no, supplier=supplier)
        if owner != row["name"]:
            raise identity.ReservationCorrupt(
                f"identity ({company}, {bill_no}, {supplier}) is reserved by {owner}, and the "
                f"backfill found it on {row['name']}"
            )
        return False
    frappe.get_doc(
        {
            "doctype": identity.DOCTYPE,
            "reservation_key": key,
            "identity_tuple": identity.canonical_identity(company, bill_no, supplier),
            "company": company,
            "bill_no": bill_no,
            "supplier": supplier,
            "purchase_invoice": row["name"],
        }
    ).insert(ignore_permissions=True)
    return True


def execute() -> None:
    conflicts = _conflicts()
    if conflicts:
        _refuse(conflicts)

    reserved = 0
    for row in _complete_invoices():
        if _reserve(row):
            reserved += 1

    incomplete = sum(1 for row in _all_invoices() if not identity.is_complete(row))
    summary = (
        f"reserved {reserved} supplier invoice identities; {incomplete} Purchase Invoice(s) carry an "
        "incomplete identity and are not reserved"
    )
    frappe.log_error(title="Purchase Invoice identity backfill complete", message=summary)
    print(summary)
