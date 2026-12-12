"""What this app hooks into.

One document event, and nothing else: the identity reservation has to run for every Purchase Invoice
that a Site creates through the normal document lifecycle, whichever path created it. There is no
scheduler job, no override of a core method, and no fixture.
"""

from __future__ import annotations

app_name = "finance_platform_erpnext"
app_title = "Finance Platform Purchase Invoice Identity"
app_publisher = "Finance Platform"
app_description = (
    "Reserves the supplier invoice identity (company, bill_no, supplier) of a Purchase Invoice in a "
    "database-enforced row, and exposes the platform's narrow ensure capability."
)
app_license = "MIT"

#: The only document event. `validate` runs on insert and on save of a Draft, after Frappe has
#: assigned the document name and before the row is written, inside the request's transaction - so
#: the reservation and the invoice commit or roll back together. Submitting an invoice does not run
#: `validate`, which is correct: a submitted invoice's identity was reserved when it was created.
doc_events = {
    "Purchase Invoice": {
        "validate": "finance_platform_erpnext.identity.reserve_on_validate",
    }
}
