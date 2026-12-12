"""The identity reservation DocType.

The row is written by the app, never by a user: the DocType has read-only permissions and no create
or write grant for anyone, and the app inserts it with ``ignore_permissions`` inside the same
transaction as the Purchase Invoice. That bypass is this module's, not a reusable helper.

A reservation is permanent. It is not deleted when its invoice is cancelled or deleted, and it cannot
be deleted through the Desk: releasing an identity is an audited operator decision, not a side effect
of tidying up documents.
"""

from __future__ import annotations

import frappe
from frappe.model.document import Document


class FinancePlatformPurchaseInvoiceIdentity(Document):
    def validate(self) -> None:
        # The key is derived, never chosen. A row whose stored tuple does not reproduce its key is a
        # collision or an edit, and either way it must not be saved as if it were sound.
        from finance_platform_erpnext import identity

        expected = identity.canonical_identity(
            self.get("company"), self.get("bill_no"), self.get("supplier")
        )
        if self.get("identity_tuple") != expected:
            frappe.throw("the stored identity tuple does not match the identity fields")
        if self.name != identity.identity_key(
            self.get("company"), self.get("bill_no"), self.get("supplier")
        ):
            frappe.throw("the reservation key is not the key of this identity")

    def on_trash(self) -> None:
        frappe.throw(
            "an identity reservation is permanent: releasing a supplier invoice identity is a "
            "separately authorised maintenance operation, not a document delete",
            title="Identity reservation cannot be deleted",
        )
