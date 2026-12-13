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
    if getattr(frappe.db, "db_type", None) != "mariadb":
        frappe.throw(
            "a conditional update requires MariaDB; the database engine is not verified",
            frappe.ValidationError,
        )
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

    # InnoDB row locks are transaction-scoped. A FOR UPDATE statement under autocommit would
    # release its lock at statement end, before the POST request has completed.
    try:
        autocommit_rows = frappe.db.sql(
            "SELECT @@session.autocommit AS autocommit",
            as_dict=True,
        )
        transaction_rows = frappe.db.sql(
            "SHOW SESSION STATUS LIKE 'In_transaction'",
            as_dict=True,
        )
    except Exception as exc:
        frappe.throw(
            "the active MariaDB request transaction could not be established "
            f"({type(exc).__name__}); the conditional update cannot retain its row lock",
            frappe.ValidationError,
        )
    if (
        not isinstance(autocommit_rows, (list, tuple))
        or len(autocommit_rows) != 1
        or not isinstance(autocommit_rows[0], dict)
    ):
        frappe.throw("MariaDB returned malformed autocommit metadata", frappe.ValidationError)
    if str(autocommit_rows[0].get("autocommit")).strip() not in {"0", "0.0"}:
        frappe.throw(
            "the conditional update requires autocommit to be disabled so its row lock remains held",
            frappe.ValidationError,
        )
    if (
        not isinstance(transaction_rows, (list, tuple))
        or len(transaction_rows) != 1
        or not isinstance(transaction_rows[0], dict)
    ):
        frappe.throw(
            "MariaDB did not prove that the Frappe POST request transaction is active",
            frappe.ValidationError,
        )
    status = {str(key).casefold(): value for key, value in transaction_rows[0].items()}
    if (
        set(status) != {"variable_name", "value"}
        or str(status["variable_name"]).casefold() != "in_transaction"
        or str(status["value"]).strip().upper() not in {"1", "ON"}
    ):
        frappe.throw(
            "the Frappe POST request has no verified active MariaDB transaction for the row lock",
            frappe.ValidationError,
        )


@frappe.whitelist(methods=["POST"])
def conditional_update(doctype=None, name=None, values=None, company=None):
    """Lock, check, and change one Company-scoped document in a single transaction."""
    if not isinstance(doctype, str) or doctype not in ALLOWED_DOCTYPES:
        _refuse(f"{doctype!r} is not a DocType this endpoint updates")
    if not isinstance(name, str) or not name.strip():
        _refuse("a conditional update must name the document it updates")
    if not isinstance(company, str) or not company.strip():
        _refuse("a conditional update must name the Company it acts for")
    if not isinstance(values, dict) or not values:
        _refuse("a conditional update must carry the fields it changes")
    if not all(isinstance(field, str) and field for field in values):
        _refuse("a conditional update must use non-empty string field names")

    immutable = sorted(set(values) & IMMUTABLE_FIELDS)
    if immutable:
        _refuse(f"a conditional update does not change {immutable}")
    unknown = sorted(set(values) - ALLOWED_FIELDS)
    if unknown:
        _refuse(f"a conditional update does not change {unknown}")

    _require_transactional_storage(doctype)

    # Frappe 15 and Frappe 16 both pass get_doc(..., for_update=True) through load_from_db() as a real
    # SELECT ... FOR UPDATE on MariaDB, including child-table reads. The object used for permission
    # checks and save is therefore loaded only after the locking read has acquired the row lock.
    document = frappe.get_doc(doctype, name, for_update=True)
    held = str(getattr(document, "company", "") or "")
    if not held or held != company:
        _refuse(f"{doctype} {name} is not in Company {company}")

    # Check document-level permission against the very same locked Document instance. Do not pass a
    # name here: that makes Frappe load another document and reopens the stale-read window.
    if not frappe.has_permission(doctype, "write", doc=document):
        _refuse(f"this user may not write {doctype} {name}")

    for field, value in values.items():
        if not document.meta.has_field(field):
            _refuse(f"{doctype} has no field {field!r}")
        setattr(document, field, value)

    # Save normally. Frappe rechecks write permission; ignore_permissions is never enabled.
    document.flags.ignore_permissions = False
    document.save()

    # A locking read is a current read under InnoDB REPEATABLE READ, unlike a normal reload. It
    # verifies the Company after controller hooks/save logic while the original lock is still held.
    after_rows = frappe.db.sql(
        f"select company from `tab{doctype}` where name = %s for update",
        (name,),
        as_dict=True,
    )
    if not after_rows:
        _refuse(f"{doctype} {name} disappeared during the conditional update")
    after = str((after_rows[0] or {}).get("company") or "")
    if after != company or str(getattr(document, "company", "") or "") != company:
        _refuse(f"{doctype} {name} is no longer in Company {company} after the update")

    return {
        "updated": True,
        "doctype": doctype,
        "name": name,
        "company": after,
        "changed": sorted(values),
    }
