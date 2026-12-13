"""One conditional write: the originating Deal a Customer came from, established exactly once.

The platform could read `Customer.crm_deal` and then PUT it. Those are two operations, and between
them another provisioning request can establish its own origin for the same Customer: both requests
read an empty field, both write, and the second overwrites the first. The origin is supposed to be
immutable - the Deal that created the Customer - so a check-then-write over REST cannot implement
it. Frappe's REST resource routes offer no conditional update on a field value, which is the same
problem `company_update` solves for Company-scoped documents, and the solution here is the same
shape: move the read and the write inside one Site-side transaction.

One request takes a row lock on the Customer, checks the calling user's own write permission
against the locked document, and reads the origin the lock protects. The field is written only when
it is empty, and the answer reports the persisted value - this request's Deal when the claim
established it, or the Deal a concurrent request committed first. An existing origin is never
replaced, whatever two requests send.

Authorization is the extension's own site-side boundary, not the generic Customer-write permission
alone: the caller must be one of the Site's configured integration accounts
(`finance_platform_staging_integration_users` in `site_config.json`, the same allowlist the
administrative methods use), and the Customer write permission is still checked through the
framework against the locked document. An account that merely happens to hold generic Customer
write access is refused; the platform's integration account is the only caller this endpoint
serves.

The Deal is verified, not merely trusted: it must exist as a CRM Deal, and the caller must hold the
framework's own read permission for that Deal, so the endpoint never writes an origin pointing at a
nonexistent Deal and never reads a Deal the integration account is not permitted to see. The
existence check answers a boolean through the database, it does not expose the document, and it does
not replace the platform's own verification that the Deal belongs to the Customer's legal party -
that verification is the caller's, on the answers this endpoint returns.

What this file is not: it has never run on a Site in this repository's environment. The platform's
client treats the endpoint as absent until a Site reports it installed and refuses the origin
assignment rather than falling back to the non-atomic read-then-PUT. The Site-side evidence has to
be produced on a real Agency Site.

Storage: `frappe.get_doc(..., for_update=True)` takes a row lock on a transactional engine, and the
lock lasts for the request's transaction. The storage verification is the one shared implementation
in `company_update`, imported rather than duplicated: it asks the database for its engine and the
active transaction state and refuses when either cannot be established, so a MyISAM table - where
the lock would be silently absent - fails closed instead of looking safe.
"""

import frappe

#: The one storage-verification implementation, imported rather than duplicated. It refuses a
#: non-MariaDB database, a non-InnoDB table and an inactive request transaction, because a row
#: lock any of those cannot hold is a lock in name only.
from finance_platform_staging.company_update import _require_transactional_storage

#: The Site-side integration-account allowlist, imported rather than duplicated: the extension has
#: one integration authority model, and this endpoint sits inside it exactly like the administrative
#: methods do. The allowlist lives in the Site's `site_config.json`, never in the request.
from finance_platform_staging.api import _integration_allowlist

#: The single field this endpoint may write. It is the CRM app's own custom field on Customer; the
#: platform completes it for the Customers it creates, because upstream sets it only when upstream
#: creates the Customer.
ORIGIN_FIELD = "crm_deal"

#: The DocType the origin must point at: an existing CRM Deal. A Customer whose origin names a Deal
#: that does not exist is a broken record, and an endpoint that wrote one would have manufactured it.
ORIGIN_TARGET_DOCTYPE = "CRM Deal"


def _refuse(message):
    """Refuse the request with a permanent error: the caller must not retry this unchanged."""
    frappe.throw(message, frappe.PermissionError)


def _require_integration_caller():
    """Refuse every caller outside the Site's integration-account allowlist.

    The claim is the platform's own single Customer-origin authority. A generic Customer writer -
    a salesperson, a script, an integration the Site never authorized - must not be able to
    establish origins through it, so the caller must be one of the Site-configured integration
    accounts, exactly the boundary the extension's administrative methods already use. The
    framework's own document permissions are still enforced afterwards, against the locked
    document: this boundary narrows who may call, it does not replace the permission check.
    """
    principal = str(getattr(frappe.session, "user", "") or "")
    if not principal or principal == "Guest":
        _refuse("an origin claim is available only to an authenticated Site integration account")
    allowlist = _integration_allowlist()
    if principal not in allowlist:
        _refuse(
            f"{principal} is not a Site-authorized integration account for this origin claim"
        )
    return principal


def _require_deal_exists(deal):
    """Refuse a Deal the Site cannot confirm, respecting the caller's own CRM permission.

    Two questions, both fail-closed: does the CRM Deal exist (`frappe.db.exists` answers a boolean
    through the database; it returns no document data), and may this caller read that Deal
    (`frappe.has_permission`, the framework's own document-permission answer for the named doc)?
    A nonexistent Deal is refused outright, and so is an existing Deal the integration account has
    no read permission for: the endpoint never bypasses the CRM permission boundary to verify its
    own argument, and never writes an origin pointing at a Deal it could not confirm.
    """
    if not frappe.db.exists(ORIGIN_TARGET_DOCTYPE, deal):
        frappe.throw(
            f"an origin claim must name an existing {ORIGIN_TARGET_DOCTYPE}: {deal!r} does not exist "
            "on this Site, and a Customer origin must never point at a Deal that does not exist",
            frappe.DoesNotExistError,
        )
    if not frappe.has_permission(ORIGIN_TARGET_DOCTYPE, "read", doc=deal):
        _refuse(
            f"this user may not read {ORIGIN_TARGET_DOCTYPE} {deal}, so it cannot be verified as "
            "the originating Deal of a Customer"
        )


@frappe.whitelist(methods=["POST"])
def claim_origin(customer=None, deal=None):
    """Establish the originating Deal on one Customer, once, under a row lock.

    The answer is the persisted origin after the operation, never a promise: `claimed` is True only
    when this request's Deal was written, and `crm_deal` carries whichever Deal the locked row holds
    when the transaction ends - this request's, or the one a concurrent request committed first.
    """
    if not isinstance(customer, str) or not customer.strip():
        _refuse("an origin claim must name the Customer it establishes the origin for")
    if not isinstance(deal, str) or not deal.strip():
        _refuse("an origin claim must name the Deal the Customer came from")
    customer = customer.strip()
    deal = deal.strip()

    _require_integration_caller()
    _require_deal_exists(deal)
    _require_transactional_storage("Customer")

    # The locking read: frappe.get_doc with for_update loads the document after acquiring the row
    # lock, so the permission check and every read below see the record this transaction holds.
    document = frappe.get_doc("Customer", customer, for_update=True)
    if not document.meta.has_field(ORIGIN_FIELD):
        _refuse(f"Customer has no {ORIGIN_FIELD} field, so it cannot record an originating Deal")
    if not frappe.has_permission("Customer", "write", doc=document):
        _refuse(f"this user may not write Customer {customer}")

    held = str(document.get(ORIGIN_FIELD) or "")
    if held:
        # The origin is immutable once established: return the winner, replace nothing.
        return {"claimed": False, "crm_deal": held, "customer": customer}

    setattr(document, ORIGIN_FIELD, deal)
    # Save normally. Frappe rechecks write permission; ignore_permissions is never enabled.
    document.flags.ignore_permissions = False
    document.save()

    # A locking read is a current read under InnoDB REPEATABLE READ. It verifies the persisted
    # field while the original lock is still held, so the answer is what the transaction wrote.
    after_rows = frappe.db.sql(
        f"select {ORIGIN_FIELD} from `tabCustomer` where name = %s for update",
        (customer,),
        as_dict=True,
    )
    if not after_rows:
        _refuse(f"Customer {customer} disappeared during the origin claim")
    persisted = str((after_rows[0] or {}).get(ORIGIN_FIELD) or "")
    if persisted != deal:
        _refuse(
            f"the Site did not keep the originating Deal on Customer {customer}: it reports "
            f"{persisted or 'no Deal'!r} after the claim"
        )
    return {"claimed": True, "crm_deal": persisted, "customer": customer}
