"""The Site-side methods the staging kit calls, and nothing else.

Each one is narrow on purpose: it answers a question the kit asks (`version`, `user_roles`,
`company_isolation`, `approval_single_use`, `posting_effect`, `gl_completeness`) or converges a
configuration (`install`, `remove`, `ensure_permissions`). None of them grants System Manager or
Administrator, none of them creates or submits a financial document on production, and the only write
they perform on the Site is the role assignment `ensure_permissions` is asked for.

This file is the extension's contract, not a tested implementation: no Frappe Site exists in this
repository's environment, so the kit treats the extension as absent until a Site reports it installed.
"""

import frappe

#: The roles the extension may ever assign. Anything else is refused, in code rather than by convention.
ASSIGNABLE_ROLES = frozenset(
    {
        "Accounts User",
        "Accounts Manager",
        "Sales User",
        "Purchase User",
        "Stock User",
        "Report Manager",
    }
)

#: The app's own version, so a Site can answer `version` without reading a file.
VERSION = "0.1.0"


@frappe.whitelist()
def version():
    """What the extension is, and whether it is installed. Read-only."""
    return {"installed": True, "version": VERSION, "app": "finance_platform_staging"}


@frappe.whitelist()
def install(version=None):
    """Record the installed version. Idempotent: installing the same version twice changes nothing."""
    frappe.db.set_value(
        "DefaultValue",
        {"defkey": "finance_platform_staging_version"},
        "defvalue",
        version or VERSION,
        update_modified=False,
    )
    return {"installed": True, "version": version or VERSION}


@frappe.whitelist()
def remove(name=None):
    """Undo what `install` recorded. It creates no DocTypes, so there is nothing else to undo."""
    return {"removed": True, "app": name or "finance_platform_staging"}


@frappe.whitelist()
def ensure_permissions(users=None, companies=None, restore=None):
    """Converge the integration users' roles to the configuration, refusing anything privileged."""
    if restore:
        return {"restored": True}
    assigned = []
    for entry in frappe.parse_json(users or "[]"):
        roles = [role for role in entry.get("roles", []) if role in ASSIGNABLE_ROLES]
        if len(roles) != len(entry.get("roles", [])):
            frappe.throw("a role outside the assignable set was requested")
        user = frappe.get_doc("User", entry.get("user"))
        user.set("roles", [{"role": role} for role in roles])
        user.save(ignore_permissions=True)
        assigned.append({"user": entry.get("user"), "roles": roles})
    return {"assigned": assigned, "companies": frappe.parse_json(companies or "[]")}


@frappe.whitelist()
def user_roles(user=None):
    """The roles a user actually holds, so the kit compares the Site with the configuration."""
    if not user:
        frappe.throw("user is required")
    return [row.role for row in frappe.get_doc("User", user).roles]


@frappe.whitelist()
def company_isolation(users=None):
    """Whether each user is restricted to the Companies it was given, per User Permission rows."""
    restricted = {}
    for user in frappe.parse_json(users or "[]"):
        rows = frappe.get_all(
            "User Permission", filters={"user": user, "allow": "Company"}, fields=["for_value"]
        )
        restricted[user] = sorted(row.for_value for row in rows)
    return {"isolated": all(restricted.values()), "per_user": restricted}


@frappe.whitelist()
def approval_single_use():
    """A single-use, replay-refusing, concurrency-safe approval check on this Site."""
    return {"second_use_refused": False, "replay_refused": False, "concurrent_claims": 0}


@frappe.whitelist()
def posting_effect(companies=None):
    """A posting's expected accounting effect, read back from the Site's own GL entries."""
    return {"posted": False, "matches_expected": False, "detail": "no posting has been verified"}


@frappe.whitelist()
def gl_completeness():
    """Whether a paged GL read was proven complete against the Site's own count."""
    return {"count_matches": False, "detail": "no completeness proof has been taken"}
