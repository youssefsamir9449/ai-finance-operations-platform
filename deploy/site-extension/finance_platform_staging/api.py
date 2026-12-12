"""The Site-side methods the staging kit calls, and nothing else.

Every method here is either a question the kit asks or a convergence it asks for, and every one of them
is gated by the same authority check. A whitelisted method is a method the framework will route to a
caller; it is not an authorized one, so `_require_authority` decides who may call it at all.

The authority is the deployment's, not an integration user's: the users the kit configures are the
accounting integrations, and one of them must never be able to reconfigure another. The deployment
principal is named in the Site's configuration (`finance_platform_staging_deployment_users`); when that
list is missing or empty, every method refuses, because a deployment that has not named its operators
has no operators.

What this app does not do is install itself. A Site API call cannot put Python on a Bench: the app is
installed by an operator with `bench get-app` and `bench --site ... install-app`, and the kit verifies
that it happened instead of pretending to cause it.

The company permissions are the security-relevant part. A user is isolated when the set of Company User
Permissions it holds is exactly the set the deployment intends - not when it holds any Company row at
all, and not when it holds none.
"""

import frappe

#: The roles this app may ever assign. Anything else is refused in code rather than by convention.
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

#: Accounts this app will never touch, whatever the configuration says.
PROTECTED_USERS = frozenset({"Administrator", "Guest"})

#: The Site config key that names the deployment principals allowed to call these methods.
AUTHORITY_KEY = "finance_platform_staging_deployment_users"


def _refuse(message, exception=frappe.PermissionError):
    frappe.throw(message, exception)


def _session_user():
    return str(getattr(frappe.session, "user", "") or "")


def _require_authority():
    """Refuse anyone who is not a named deployment principal.

    Guest, an unauthenticated caller, an integration user and a system manager are all refused unless
    they are named in the Site's own deployment list. The list is configuration, not a role: a role can
    be granted by anyone who may edit roles, and this is meant to be narrower than that.
    """
    user = _session_user()
    if not user or user == "Guest":
        _refuse("this method is not available to an unauthenticated caller")
    configured = frappe.conf.get(AUTHORITY_KEY) or ()
    if isinstance(configured, str):
        configured = [part.strip() for part in configured.split(",") if part.strip()]
    if not configured:
        _refuse(
            f"no deployment principal is configured on this Site ({AUTHORITY_KEY}); the staging "
            "extension refuses every call until an operator names one"
        )
    if user not in configured:
        _refuse(f"{user} is not a deployment principal for this Site")
    return user


def _integration_users(users):
    """The configured integration users, as a list of {user, roles, companies}.

    Anything that is not a list of objects with a user and a list of Companies is refused: this is the
    only shape the kit sends, and a looser reader would be a way to reach arbitrary users.
    """
    parsed = frappe.parse_json(users or "[]")
    if not isinstance(parsed, list) or not parsed:
        _refuse("a non-empty list of integration users is required")
    out = []
    for entry in parsed:
        if not isinstance(entry, dict):
            _refuse("each integration user must be an object")
        user = str(entry.get("user") or "").strip()
        if not user:
            _refuse("each integration user must name the user")
        if user in PROTECTED_USERS:
            _refuse(f"{user} is not an integration account this app may modify")
        roles = entry.get("roles") or []
        if not isinstance(roles, list):
            _refuse(f"the roles for {user} must be a list")
        companies = entry.get("companies") or []
        if not isinstance(companies, list) or not companies:
            _refuse(f"{user} must be restricted to at least one Company")
        out.append({"user": user, "roles": list(roles), "companies": list(companies)})
    return out


def _company_rows(user):
    rows = frappe.get_all(
        "User Permission",
        filters={"user": user, "allow": "Company"},
        fields=["name", "for_value", "applicable_for"],
    )
    return sorted(rows, key=lambda row: str(row.get("for_value") or ""))


def _user_state(user):
    """The roles and Company permissions a user holds, as the kit will compare and restore them."""
    return {
        "roles": sorted(str(row.role) for row in frappe.get_doc("User", user).roles),
        "companies": sorted(str(row.get("for_value") or "") for row in _company_rows(user)),
    }


@frappe.whitelist()
def version():
    """What this app is. Read-only, and available to any authenticated non-Guest caller."""
    user = _session_user()
    if not user or user == "Guest":
        _refuse("this method is not available to an unauthenticated caller")
    from finance_platform_staging import __version__

    return {"app": "finance_platform_staging", "version": __version__}


@frappe.whitelist()
def user_roles(user=None):
    """The roles a user holds, so the kit compares the Site with its configuration."""
    _require_authority()
    if not user:
        _refuse("user is required")
    return sorted(str(row.role) for row in frappe.get_doc("User", str(user)).roles)


@frappe.whitelist()
def company_permissions(users=None):
    """The Company User Permissions each configured user actually holds."""
    _require_authority()
    state = {}
    for entry in _integration_users(users):
        state[entry["user"]] = sorted(
            str(row.get("for_value") or "") for row in _company_rows(entry["user"])
        )
    return state


@frappe.whitelist()
def isolation(users=None):
    """Whether each user holds exactly the Company set it is meant to, and no more.

    An empty set is not isolation, an unexpected extra Company is not isolation, and neither is a
    missing one. The answer is computed from the User Permission rows themselves, not from whether a
    row exists.
    """
    _require_authority()
    per_user = {}
    for entry in _integration_users(users):
        held = sorted(str(row.get("for_value") or "") for row in _company_rows(entry["user"]))
        expected = sorted({str(company) for company in entry["companies"]})
        per_user[entry["user"]] = {
            "expected": expected,
            "held": held,
            "isolated": bool(held) and held == expected,
            "missing": sorted(set(expected) - set(held)),
            "unexpected": sorted(set(held) - set(expected)),
        }
    return {"isolated": all(row["isolated"] for row in per_user.values()), "per_user": per_user}


@frappe.whitelist()
def apply_permissions(users=None):
    """Converge each configured user's roles and Company permissions to the configuration.

    Roles outside the allowlist are refused rather than filtered, because a configuration that asks for
    one is a mistake the operator needs to see. Company permissions are converged in both directions:
    a missing Company is added and an unexpected one is removed, since an extra Company is a wider
    visibility than the deployment intended.
    """
    _require_authority()
    applied = []
    for entry in _integration_users(users):
        roles = [str(role) for role in entry["roles"]]
        outside = sorted(set(roles) - ASSIGNABLE_ROLES)
        if outside:
            _refuse(f"{entry['user']}: {outside} is outside the roles this app may assign")
        user = frappe.get_doc("User", entry["user"])
        current = sorted(str(row.role) for row in user.roles)
        if current != sorted(roles):
            user.set("roles", [{"role": role} for role in roles])
            user.save(ignore_permissions=False)
        expected = {str(company) for company in entry["companies"]}
        held = {str(row.get("for_value") or "") for row in _company_rows(entry["user"])}
        for company in sorted(expected - held):
            permission = frappe.get_doc(
                {
                    "doctype": "User Permission",
                    "user": entry["user"],
                    "allow": "Company",
                    "for_value": company,
                    "apply_to_all_doctypes": 1,
                }
            )
            permission.insert(ignore_permissions=False)
        for row in _company_rows(entry["user"]):
            if str(row.get("for_value") or "") not in expected:
                frappe.delete_doc(
                    "User Permission", row["name"], ignore_permissions=False, force=True
                )
        applied.append({"user": entry["user"], "roles": sorted(roles), "companies": sorted(expected)})
    return {"applied": applied, "state": company_permissions(users)}


@frappe.whitelist()
def restore_state(state=None):
    """Put each user back to the roles and Company permissions a captured snapshot recorded.

    The snapshot is what the kit read before it changed anything. Restoration is exact: a role or a
    Company row that was not there is not left behind, and one that was there is put back. The answer
    is the state after restoring, so the caller verifies rather than trusts.
    """
    _require_authority()
    parsed = frappe.parse_json(state or "{}")
    if not isinstance(parsed, dict) or not parsed:
        _refuse("a non-empty snapshot of the previous state is required")
    restored = {}
    for user, snapshot in parsed.items():
        if str(user) in PROTECTED_USERS:
            _refuse(f"{user} is not an integration account this app may modify")
        if not isinstance(snapshot, dict):
            _refuse(f"the snapshot for {user} must be an object")
        roles = [str(role) for role in snapshot.get("roles") or []]
        outside = sorted(set(roles) - ASSIGNABLE_ROLES)
        if outside:
            _refuse(f"{user}: {outside} is outside the roles this app may assign")
        document = frappe.get_doc("User", str(user))
        if sorted(str(row.role) for row in document.roles) != sorted(roles):
            document.set("roles", [{"role": role} for role in roles])
            document.save(ignore_permissions=False)
        wanted = {str(company) for company in snapshot.get("companies") or []}
        held = {str(row.get("for_value") or "") for row in _company_rows(str(user))}
        for company in sorted(wanted - held):
            frappe.get_doc(
                {
                    "doctype": "User Permission",
                    "user": str(user),
                    "allow": "Company",
                    "for_value": company,
                    "apply_to_all_doctypes": 1,
                }
            ).insert(ignore_permissions=False)
        for row in _company_rows(str(user)):
            if str(row.get("for_value") or "") not in wanted:
                frappe.delete_doc(
                    "User Permission", row["name"], ignore_permissions=False, force=True
                )
        restored[str(user)] = _user_state(str(user))
    return {"restored": restored}


@frappe.whitelist()
def user_state(users=None):
    """The roles and Company permissions each configured user holds, for capture and verification."""
    _require_authority()
    return {entry["user"]: _user_state(entry["user"]) for entry in _integration_users(users)}
