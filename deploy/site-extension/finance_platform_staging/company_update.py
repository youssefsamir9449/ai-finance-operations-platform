"""The one write this extension performs on a business document, and why it exists.

The platform can read a document and then PUT it. Those are two operations, and between them another
actor can change the document's Company: the read proved something that is no longer true when the
write lands. Frappe's REST resource routes offer no conditional update on a field value, so the
platform cannot close that window from the outside.

This method closes it from the inside. One request takes a row lock on the document, reads the Company
that lock protects, refuses a document in another Company or in none, refuses any attempt to change the
Company, checks the calling user's own write permission, applies an allowlisted field set, and answers
with the Company it validated. Everything happens inside one database transaction, so the Company that
was checked is the Company that was written to.

What this file is not: it is not tested, and it has never run on a Site. No Frappe Site exists in the
platform repository's environment, so the platform treats this endpoint as absent until a Site reports
it installed, and refuses a Company-scoped update rather than falling back to the unlocked path. The
Site-side evidence that closes Gate A18 has to be produced on a real staging Site.

Storage: `SELECT ... FOR UPDATE` takes a row lock on a transactional engine. Frappe's default is
MariaDB with InnoDB, which is the only storage this has been written against. The method asks the
database what engine the DocType's table uses and refuses when it cannot establish that the engine is
transactional, so a MyISAM table - where the lock would be silently absent - fails closed instead of
looking safe. On a database where that question cannot be answered, the method refuses too: an
unverified locking guarantee is not a guarantee.
"""

import frappe

#: The DocTypes this method may write. A Company-scoped document outside this set is not updatable
#: through it, and the platform's client refuses the same set.
ALLOWED_DOCTYPES = frozenset(
    {
        "Quotation",
        "Project",
        "Timesheet",
        "Sales Invoice",
        "Payment Entry",
    }
)

#: The fields it may change. The platform keeps its own copy of this list and refuses anything outside
#: it before the request is built; the copy here is what the Site enforces, and a field that is in one
#: list and not the other is refused by whichever side does not have it.
ALLOWED_FIELDS = frozenset(
    {
        "status",
        "project_name",
        "expected_start_date",
        "expected_end_date",
        "description",
        "remarks",
        "title",
        "subject",
        "hours",
        "notes",
    }
)

#: Fields that identify a document rather than describe it. None of them is updatable, and `company`
#: least of all: a conditional update that could move a document between Companies would be the very
#: thing it exists to prevent.
IMMUTABLE_FIELDS = frozenset({"name", "company", "doctype", "modified", "owner", "creation"})

#: The only storage engines whose row locks this method is written for.
TRANSACTIONAL_ENGINES = frozenset({"innodb"})


def _refuse(message):
    """Refuse the request with a permanent error: the caller must not retry this unchanged."""
    frappe.throw(message, frappe.PermissionError)


def _require_transactional_storage(doctype):
    """Refuse unless the DocType's table is known to be transactional.

    A lock on a table whose engine ignores `FOR UPDATE` would be a lock in name only, so the engine is
    asked for rather than assumed. Anything the check cannot establish - an unknown engine, a database
    that does not answer the question - is a refusal.
    """
    table = f"tab{doctype}"
    try:
        rows = frappe.db.sql(
            "select engine from information_schema.tables "
            "where table_schema = database() and table_name = %s",
            (table,),
            as_dict=True,
        )
    except Exception as exc:  # noqa: BLE001 - an unanswerable question must fail closed
        frappe.throw(
            f"the storage engine of {table} could not be established ({exc}); a conditional update "
            "needs a storage engine whose row locks are known to hold",
            frappe.ValidationError,
        )
    engine = str((rows[0] or {}).get("engine") or "") if rows else ""
    if engine.lower() not in TRANSACTIONAL_ENGINES:
        frappe.throw(
            f"{table} is stored with {engine or 'an unknown engine'}; a conditional update needs a "
            "transactional engine, or the lock it takes is not a lock",
            frappe.ValidationError,
        )


@frappe.whitelist(methods=["POST"])
def conditional_update(doctype=None, name=None, values=None, company=None):
    """Lock, check, and change one Company-scoped document in a single transaction."""
    if doctype not in ALLOWED_DOCTYPES:
        _refuse(f"{doctype!r} is not a DocType this endpoint updates")
    if not isinstance(name, str) or not name.strip():
        _refuse("a conditional update must name the document it updates")
    if not isinstance(company, str) or not company.strip():
        _refuse("a conditional update must name the Company it acts for")
    if not isinstance(values, dict) or not values:
        _refuse("a conditional update must carry the fields it changes")

    immutable = sorted(set(values) & IMMUTABLE_FIELDS)
    if immutable:
        _refuse(f"a conditional update does not change {immutable}")
    unknown = sorted(set(values) - ALLOWED_FIELDS)
    if unknown:
        _refuse(f"a conditional update does not change {unknown}")

    # The caller's own permission, checked before anything is locked. A user who may not write this
    # DocType learns that here, not after the transaction has begun.
    if not frappe.has_permission(doctype, "write", doc=name):
        _refuse(f"this user may not write {doctype} {name}")

    _require_transactional_storage(doctype)

    # The lock, and the Company it protects, from the same statement inside the request's transaction.
    locked = frappe.db.sql(
        f"select name, company from `tab{doctype}` where name = %s for update",
        (name,),
        as_dict=True,
    )
    if not locked:
        frappe.throw(f"{doctype} {name} does not exist", frappe.DoesNotExistError)
    held = str((locked[0] or {}).get("company") or "")
    if not held or held != company:
        _refuse(f"{doctype} {name} is not in Company {company}")

    document = frappe.get_doc(doctype, name)
    # Read again from the document rather than trusting the row: the two must agree, and a document
    # whose Company is empty or different is refused before a single field is written.
    if str(getattr(document, "company", "") or "") != company:
        _refuse(f"{doctype} {name} is not in Company {company}")

    for field, value in values.items():
        if not document.meta.has_field(field):
            _refuse(f"{doctype} has no field {field!r}")
        setattr(document, field, value)

    document.flags.ignore_permissions = False
    document.save()

    # The document is read back inside the same transaction, so the answer describes what was written.
    after = str(getattr(frappe.get_doc(doctype, name), "company", "") or "")
    if after != company:
        _refuse(f"{doctype} {name} is no longer in Company {company} after the update")

    return {
        "updated": True,
        "doctype": doctype,
        "name": name,
        "company": after,
        "changed": sorted(values),
    }
