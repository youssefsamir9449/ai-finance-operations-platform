"""The Purchase Invoice business identity, and the row that reserves it.

A supplier invoice identity is the exact tuple ``(company, bill_no, supplier)``. The platform's
matching contract treats it as the identity of one supplier invoice on one customer Site, so two
Purchase Invoices with the same tuple must never both exist in the same Company.

The reservation is a DocType whose primary key *is* the identity key, so the database - not this
module, not a Python lock, and not a read followed by an insert - decides which transaction owns an
identity. Everything here assumes that: a losing insert raises, and the loser reads the winner.

Nothing in this module trims, case-folds or otherwise normalises the three values. Two identities
that differ by one space are two identities, exactly as they are two different supplier invoice
numbers to an accountant.
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

import frappe

#: The DocType that holds one permanent reservation per identity.
DOCTYPE = "Finance Platform Purchase Invoice Identity"

#: The fields that make up the identity, in canonical order.
IDENTITY_FIELDS = ("company", "bill_no", "supplier")


class IdentityIncomplete(ValueError):
    """The document does not carry a complete identity, so it is outside the matching contract."""


class IdentityConflict(frappe.ValidationError):
    """Another Purchase Invoice already owns this identity."""

    def __init__(self, key: str, owner: str, *, company: str, bill_no: str, supplier: str) -> None:
        self.key = key
        self.owner = owner
        super().__init__(
            f"supplier invoice identity ({company}, {bill_no}, {supplier}) is already reserved by "
            f"Purchase Invoice {owner}"
        )


class ReservationCorrupt(frappe.ValidationError):
    """A reservation exists but cannot be trusted to name this identity."""


def canonical_identity(company: Any, bill_no: Any, supplier: Any) -> str:
    """An unambiguous serialisation of the identity tuple.

    Each part is length-prefixed, so no combination of values can produce the same string as a
    different tuple (``("ab", "c")`` and ``("a", "bc")`` are different). The values are used exactly
    as the caller sent them.
    """
    parts = []
    for name, value in zip(IDENTITY_FIELDS, (company, bill_no, supplier)):
        if not isinstance(value, str) or not value.strip():
            raise IdentityIncomplete(f"{name} is required for a complete supplier invoice identity")
        parts.append(f"{len(value)}:{value}")
    return "|".join(parts)


def identity_key(company: Any, bill_no: Any, supplier: Any) -> str:
    """The deterministic primary key of the reservation row for this identity."""
    return hashlib.sha256(canonical_identity(company, bill_no, supplier).encode("utf-8")).hexdigest()


def is_complete(document: Mapping[str, Any]) -> bool:
    """Whether the document carries all three identity values, as non-empty strings."""
    return all(
        isinstance(document.get(field), str) and document.get(field, "").strip()
        for field in IDENTITY_FIELDS
    )


def reservation_row(key: str, *, for_update: bool = False) -> dict[str, Any] | None:
    """Read a reservation, optionally as a database current/locking read.

    The normal preflight lookup remains a consistent read. Duplicate-key recovery must instead use
    for_update=True: MariaDB/InnoDB REPEATABLE READ can otherwise keep this transaction on the
    snapshot established by an earlier read, even though the unique insert has waited for and lost
    to a committed row. Frappe v15 and v16 expose this option through the database API; the supported ERPNext v15/v16 Site backend is MariaDB.
    """
    row = frappe.db.get_value(
        DOCTYPE,
        key,
        ["name", "company", "bill_no", "supplier", "identity_tuple", "purchase_invoice"],
        as_dict=True,
        cache=False,
        for_update=for_update,
    )
    return dict(row) if row else None


def _verified(row: Mapping[str, Any], *, company: str, bill_no: str, supplier: str) -> str:
    """The owning Purchase Invoice of a reservation, after proving it names this exact identity."""
    expected = canonical_identity(company, bill_no, supplier)
    if row.get("name") != identity_key(company, bill_no, supplier):
        raise ReservationCorrupt(
            f"reservation {row.get('name')!r} is not stored under the expected identity key"
        )
    stored = row.get("identity_tuple")
    if stored != expected:
        # The key is a hash; a row whose stored tuple does not reproduce it is not this identity,
        # whatever the key says. That is either a collision or tampering, and both fail closed.
        raise ReservationCorrupt(
            f"reservation {row.get('name')!r} does not store the identity it is keyed by"
        )
    if row.get("company") != company or row.get("bill_no") != bill_no or row.get("supplier") != supplier:
        raise ReservationCorrupt(
            f"reservation {row.get('name')!r} stores a tuple that does not match its key"
        )
    owner = row.get("purchase_invoice")
    if not isinstance(owner, str) or not owner.strip():
        raise ReservationCorrupt(f"reservation {row.get('name')!r} names no owning Purchase Invoice")
    return owner


def claim(
    *,
    company: str,
    bill_no: str,
    supplier: str,
    purchase_invoice: str,
    savepoint: str | None = None,
) -> tuple[str, bool]:
    """Reserve this identity for ``purchase_invoice``, or prove another invoice already owns it.

    Returns ``(owner, created)``. Raises :class:`IdentityConflict` when a different Purchase Invoice
    owns the identity, and :class:`ReservationCorrupt` when the stored row cannot be trusted.

    The insert is the concurrency primitive. A competing transaction that commits first makes this
    insert fail with a primary-key violation; the failure is rolled back to the savepoint it was
    made under, because a PostgreSQL transaction is unusable until then, and only after that is the
    winner read.
    """
    key = identity_key(company, bill_no, supplier)
    existing = reservation_row(key)
    if existing is not None:
        owner = _verified(existing, company=company, bill_no=bill_no, supplier=supplier)
        if owner != purchase_invoice:
            raise IdentityConflict(key, owner, company=company, bill_no=bill_no, supplier=supplier)
        return owner, False

    marker = savepoint or f"fp_identity_{key[:16]}"
    frappe.db.savepoint(marker)
    try:
        frappe.get_doc(
            {
                "doctype": DOCTYPE,
                "reservation_key": key,
                "identity_tuple": canonical_identity(company, bill_no, supplier),
                "company": company,
                "bill_no": bill_no,
                "supplier": supplier,
                "purchase_invoice": purchase_invoice,
            }
        ).insert(ignore_permissions=True)
    except frappe.DuplicateEntryError:
        # The database rejected the second insert. Recover the transaction, then read the winner.
        frappe.db.rollback(save_point=marker)
        # Roll back before this locking read: PostgreSQL rejects further statements after a
        # unique violation until the transaction is rolled back to a savepoint. On MariaDB it also bypasses an older REPEATABLE READ snapshot.
        winner = reservation_row(key, for_update=True)
        if winner is None:
            raise ReservationCorrupt(
                "the identity reservation was taken and then disappeared; refusing to continue"
            )
        owner = _verified(winner, company=company, bill_no=bill_no, supplier=supplier)
        if owner != purchase_invoice:
            raise IdentityConflict(
                key, owner, company=company, bill_no=bill_no, supplier=supplier
            )
        return owner, False
    except Exception:
        frappe.db.rollback(save_point=marker)
        raise
    else:
        frappe.db.release_savepoint(marker)
    return purchase_invoice, True


def owning_document(owner: str, *, for_update: bool = False) -> dict[str, Any] | None:
    """Read the owner directly, optionally as a current locking read after a lost race.

    Do not put db.exists() in front of this lookup: under REPEATABLE READ it is another consistent
    read and can reuse the old snapshot. The locking read itself must decide whether the owner exists.
    """
    document = frappe.db.get_value(
        "Purchase Invoice",
        owner,
        ["name", "company", "bill_no", "supplier", "docstatus"],
        as_dict=True,
        cache=False,
        for_update=for_update,
    )
    if not document:
        return None
    document = dict(document)
    if document.get("name") != owner:
        raise ReservationCorrupt(
            f"reservation names Purchase Invoice {owner!r}, but the current owner read returned "
            f"{document.get('name')!r}"
        )
    return document


def validate_owner(document: Mapping[str, Any] | None, *, company: str, bill_no: str, supplier: str) -> str:
    """Prove the owning document still is the invoice this identity names, and return its name."""
    if document is None:
        raise ReservationCorrupt(
            "the reservation names a Purchase Invoice that no longer exists; refusing to guess"
        )
    if (
        document.get("company") != company
        or document.get("bill_no") != bill_no
        or document.get("supplier") != supplier
    ):
        raise ReservationCorrupt(
            f"Purchase Invoice {document.get('name')!r} no longer carries the identity its "
            "reservation claims; refusing to adopt it"
        )
    name = document.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ReservationCorrupt("the owning Purchase Invoice has no valid document identity")
    return name


def reserve_on_validate(document, method: str | None = None) -> None:  # type: ignore[no-untyped-def]
    """Frappe ``validate`` hook: reserve the identity of any Purchase Invoice that has one.

    This runs on every insert and every save of a Draft, inside the request's transaction, after
    Frappe has assigned the document name and before the row is written. The reservation and the
    Purchase Invoice therefore commit or roll back together: a failed invoice insert takes the
    reservation with it, and no reservation outlives a document that was never written.

    An identity that is genuinely incomplete is skipped, because it is outside the platform's
    matching contract: ERPNext allows a Purchase Invoice with no supplier invoice number, and that
    document is nobody's supplier invoice identity. Skipping is deliberate and is what keeps this
    hook from refusing ordinary Site work. A document that carries all three is reserved.
    """
    values = {field: document.get(field) for field in IDENTITY_FIELDS}
    if not is_complete(values):
        return
    claim(
        company=values["company"],
        bill_no=values["bill_no"],
        supplier=values["supplier"],
        purchase_invoice=document.name,
    )
