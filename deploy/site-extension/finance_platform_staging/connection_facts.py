"""Read-only connection facts for the designated integration account.

The platform's Agency connection verification needs one answer only the Site can give: whether this
credential - the one the platform will use - actually holds the permissions the Agency workflow
requires, answered by the framework's own permission engine rather than inferred from a read probe.
A REST read proves the read permission and nothing about write permission, so this endpoint answers
`frappe.has_permission` for the caller itself, for exactly the DocTypes and permission types the
origin claim and the platform's customer lifecycle depend on.

The authority is the extension's own integration boundary, the one `customer_origin.claim_origin`
already enforces: the caller must be one of the Site-configured integration accounts
(`finance_platform_staging_integration_users` in `site_config.json`). A caller outside that
allowlist is refused, so a successful call is itself the Site-side proof that the credential is the
designated integration account the platform configured.

The endpoint is read-only by construction: it answers facts about the caller, changes no document,
accepts no arguments, and never returns another user's data, document contents or Site configuration
beyond the caller's own permission answers.
"""

import frappe

#: The Site-side integration-account allowlist boundary, imported rather than duplicated from the
#: extension's one authority model. `claim_origin` sits inside exactly this boundary; this
#: read-only endpoint sits inside the same one.
from finance_platform_staging.customer_origin import _require_integration_caller

#: The permission answers the Agency workflow depends on, and nothing else. Customer write is the
#: claim's own permission check against the locked Customer; Customer read is what the platform's
#: adoption reads need; CRM Deal read is what the Deal verification needs. The platform's own
#: connection contract documents these as the required permissions, and this endpoint is where the
#: Site answers them for the actual credential.
PERMISSION_FACTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Customer", ("read", "write")),
    ("CRM Deal", ("read",)),
)


@frappe.whitelist(methods=["GET"])
def connection_facts():
    """The caller's own integration authority: identity and the permission answers it acts with.

    The answer reports only the calling principal and its own permission answers. A credential that
    is not one of the Site's integration accounts never reaches this code: the allowlist refusal
    happens first, and the platform's connection verification treats that refusal as the
    authorization failure it is.
    """
    principal = _require_integration_caller()
    permissions = {
        doctype: {
            permission: bool(frappe.has_permission(doctype, permission))
            for permission in permission_types
        }
        for doctype, permission_types in PERMISSION_FACTS
    }
    return {"user": principal, "permissions": permissions}
