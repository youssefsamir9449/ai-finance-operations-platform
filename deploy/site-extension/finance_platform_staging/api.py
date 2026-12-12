"""Narrow Site-side contract for staging integration-account deployment.

Only principals in the Site's deployment-principal list may call administrative methods.
Only accounts independently listed in the Site's integration-account list may be targets.
The request can select neither list. Company User Permissions are captured and restored as
complete access-relevant rows, not reduced to Company names.

The explicit writes below use ignore_permissions=True only after _require_authority() succeeds and
the Site-side integration-target allowlist has been matched exactly. They mutate only the named
allowlisted User role table or Company User Permission rows with fixed fields. No request-supplied
DocType, field list, document payload, or arbitrary operation is accepted.
"""

import json

import frappe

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
PROTECTED_USERS = frozenset({"Administrator", "Guest", "frappe"})
AUTHORITY_KEY = "finance_platform_staging_deployment_users"
INTEGRATION_USERS_KEY = "finance_platform_staging_integration_users"
PERMISSION_FIELDS = (
    "name",
    "user",
    "allow",
    "for_value",
    "apply_to_all_doctypes",
    "applicable_for",
    "is_default",
    "hide_descendants",
)


def _refuse(message, exception=frappe.PermissionError):
    frappe.throw(message, exception)


def _session_user():
    return str(getattr(frappe.session, "user", "") or "")


def _configured_names(key):
    configured = frappe.conf.get(key) or ()
    if not isinstance(configured, (list, tuple, set, frozenset)):
        _refuse(f"{key} must be a Site-side list of usernames")
    if not all(isinstance(value, str) and value.strip() for value in configured):
        _refuse(f"{key} must contain only non-empty usernames")
    names = [value.strip() for value in configured]
    if not names or len(set(names)) != len(names):
        _refuse(f"{key} must contain a non-empty list of unique usernames")
    if set(names) & PROTECTED_USERS:
        _refuse(f"{key} contains a protected system identity")
    return tuple(sorted(names))


def _integration_allowlist():
    return _configured_names(INTEGRATION_USERS_KEY)


def _require_authority():
    """Require a Frappe Desk user separately from the Site-side deployment allowlist."""
    from frappe.permissions import validate_desk_user

    validate_desk_user()
    principal = _session_user()
    if not principal or principal == "Guest":
        _refuse("this method is not available to an unauthenticated caller")
    authorities = _configured_names(AUTHORITY_KEY)
    integrations = set(_integration_allowlist())
    if set(authorities) & integrations:
        _refuse("deployment principals and integration accounts must be disjoint")
    if principal not in authorities:
        _refuse(f"{principal} is not a deployment principal for this Site")
    if principal in integrations or principal in PROTECTED_USERS:
        _refuse("the deployment principal cannot be an integration or protected account")
    return principal


def _parse_json(value, label):
    try:
        parsed = frappe.parse_json(value) if isinstance(value, str) else value
    except Exception:
        _refuse(f"{label} is not valid JSON")
    return parsed


def _integration_users(users):
    """Require the request's targets to equal the independent Site-side allowlist."""
    parsed = _parse_json(users or "[]", "integration users")
    if not isinstance(parsed, list) or not parsed:
        _refuse("a non-empty list of integration users is required")
    allowlist = set(_integration_allowlist())
    out = []
    supplied = []
    for entry in parsed:
        if not isinstance(entry, dict) or set(entry) != {"user", "roles", "companies"}:
            _refuse("each integration user must contain exactly user, roles and companies")
        user = str(entry.get("user") or "").strip()
        if not user:
            _refuse("each integration user must name the user")
        if user in PROTECTED_USERS or user not in allowlist:
            _refuse(f"{user} is not a Site-authorized integration account")
        roles = entry.get("roles")
        companies = entry.get("companies")
        if not isinstance(roles, list) or not all(isinstance(role, str) and role.strip() for role in roles):
            _refuse(f"the roles for {user} must be a list of non-empty role names")
        if len(set(roles)) != len(roles):
            _refuse(f"the roles for {user} contain duplicates")
        outside = sorted(set(roles) - ASSIGNABLE_ROLES)
        if outside:
            _refuse(f"{user}: {outside} is outside the roles this app may assign")
        if not isinstance(companies, list) or not all(
            isinstance(company, str) and company.strip() for company in companies
        ):
            _refuse(f"the Companies for {user} must be a list of Company names")
        if len(set(companies)) != len(companies):
            _refuse(f"the Companies for {user} contain duplicates")
        supplied.append(user)
        out.append({"user": user, "roles": list(roles), "companies": list(companies)})
    if len(set(supplied)) != len(supplied) or set(supplied) != allowlist:
        _refuse("the requested integration targets must exactly match the Site-side allowlist")
    for entry in out:
        if not frappe.db.exists("User", entry["user"]):
            _refuse(f"integration account {entry['user']} does not exist on this Site")
        for company in entry["companies"]:
            if not frappe.db.exists("Company", company):
                _refuse(f"Company {company} does not exist on this Site")
    return out


def _require_integration_target(user):
    target = str(user or "").strip()
    if not target or target in PROTECTED_USERS or target not in set(_integration_allowlist()):
        _refuse(f"{target or 'the requested user'} is not a Site-authorized integration account")
    if not frappe.db.exists("User", target):
        _refuse(f"integration account {target} does not exist on this Site")
    return target


def _company_rows(user):
    rows = frappe.get_all(
        "User Permission",
        filters={"user": user, "allow": "Company"},
        fields=list(PERMISSION_FIELDS),
        order_by="name asc",
    )
    return [dict(row) for row in rows]


def _user_state(user):
    permissions = _company_rows(user)
    return {
        "roles": sorted(str(row.role) for row in frappe.get_doc("User", user).roles),
        "company_permissions": permissions,
    }


def _expected_permissions(entry):
    return [
        {
            "user": entry["user"],
            "allow": "Company",
            "for_value": company,
            "apply_to_all_doctypes": 1,
            "applicable_for": None,
            "is_default": 0,
            "hide_descendants": 1,
        }
        for company in sorted(entry["companies"])
    ]


def _flag_is(value, expected):
    return isinstance(value, (int, bool)) and value in (0, 1) and value == expected


def _permission_issues(expected, actual):
    expected_values = [row["for_value"] for row in expected]
    actual_values = [str(row.get("for_value") or "") for row in actual]
    missing = sorted(set(expected_values) - set(actual_values))
    unexpected = sorted(set(actual_values) - set(expected_values))
    duplicates = sorted(value for value in set(actual_values) if actual_values.count(value) > 1)
    invalid = []
    for row in actual:
        value = str(row.get("for_value") or "")
        if value not in set(expected_values):
            continue
        if not _flag_is(row.get("apply_to_all_doctypes"), 1):
            invalid.append(f"{value}: not global")
        if row.get("applicable_for") not in (None, ""):
            invalid.append(f"{value}: scoped to {row.get('applicable_for')}")
        if not _flag_is(row.get("is_default"), 0):
            invalid.append(f"{value}: marked default")
        if not _flag_is(row.get("hide_descendants"), 1):
            invalid.append(f"{value}: descendants are not hidden")
    ok = not (missing or unexpected or duplicates or invalid) and len(actual) == len(expected)
    return {
        "ok": ok,
        "expected": expected,
        "actual": actual,
        "missing": missing,
        "unexpected": unexpected,
        "duplicates": duplicates,
        "invalid": sorted(invalid),
    }


def _converge_company_permissions(entry):
    """Converge only Company rows; unrelated User Permissions are left untouched."""
    expected = {company: None for company in entry["companies"]}
    rows = _company_rows(entry["user"])
    grouped = {}
    for row in rows:
        grouped.setdefault(str(row.get("for_value") or ""), []).append(row)

    for company in sorted(expected):
        existing = sorted(grouped.pop(company, []), key=lambda row: str(row.get("name") or ""))
        if existing:
            keeper = existing[0]
            doc = frappe.get_doc("User Permission", keeper["name"])
            doc.apply_to_all_doctypes = 1
            doc.applicable_for = None
            doc.is_default = 0
            doc.hide_descendants = 1
            if (
                not _flag_is(keeper.get("apply_to_all_doctypes"), 1)
                or keeper.get("applicable_for") not in (None, "")
                or not _flag_is(keeper.get("is_default"), 0)
                or not _flag_is(keeper.get("hide_descendants"), 1)
            ):
                doc.save(ignore_permissions=True)
            for duplicate in existing[1:]:
                frappe.delete_doc(
                    "User Permission", duplicate["name"], ignore_permissions=True, force=True
                )
        else:
            frappe.get_doc(
                {
                    "doctype": "User Permission",
                    "user": entry["user"],
                    "allow": "Company",
                    "for_value": company,
                    "apply_to_all_doctypes": 1,
                    "applicable_for": None,
                    "is_default": 0,
                    "hide_descendants": 1,
                }
            ).insert(ignore_permissions=True)

    for unexpected_rows in grouped.values():
        for row in unexpected_rows:
            frappe.delete_doc(
                "User Permission", row["name"], ignore_permissions=True, force=True
            )


@frappe.whitelist()
def version():
    """The installed package version, readable by any authenticated non-Guest user."""
    user = _session_user()
    if not user or user == "Guest":
        _refuse("this method is not available to an unauthenticated caller")
    from finance_platform_staging import __version__

    return {"app": "finance_platform_staging", "version": __version__}


@frappe.whitelist()
def user_roles(user=None):
    _require_authority()
    target = _require_integration_target(user)
    return sorted(str(row.role) for row in frappe.get_doc("User", target).roles)


@frappe.whitelist()
def company_permissions(users=None):
    _require_authority()
    return {
        entry["user"]: _company_rows(entry["user"])
        for entry in _integration_users(users)
    }


@frappe.whitelist()
def isolation(users=None):
    _require_authority()
    per_user = {}
    for entry in _integration_users(users):
        expected = _expected_permissions(entry)
        actual = _company_rows(entry["user"])
        per_user[entry["user"]] = _permission_issues(expected, actual)
    return {
        "isolated": bool(per_user) and all(item["ok"] for item in per_user.values()),
        "per_user": per_user,
    }


@frappe.whitelist()
def user_state(users=None):
    _require_authority()
    return {
        entry["user"]: _user_state(entry["user"])
        for entry in _integration_users(users)
    }


@frappe.whitelist(methods=["POST"])
def apply_permissions(users=None):
    _require_authority()
    entries = _integration_users(users)
    if any(not entry["roles"] for entry in entries):
        _refuse("every integration account must retain at least one assigned role")
    if any(not entry["companies"] for entry in entries):
        _refuse("every integration account must be assigned at least one Company")

    # Validate every baseline role set before the first mutation. The snapshot must be restorable
    # through this same narrow API; never remove a role this extension would later refuse to restore.
    baselines = {}
    for entry in entries:
        user_doc = frappe.get_doc("User", entry["user"])
        current = sorted(str(row.role) for row in user_doc.roles)
        outside = sorted(set(current) - ASSIGNABLE_ROLES)
        if outside:
            _refuse(
                f"{entry['user']} currently has roles outside the staging allowlist {outside}; "
                "no deployment changes were applied"
            )
        baselines[entry["user"]] = (user_doc, current)

    applied = []
    for entry in entries:
        roles = sorted(entry["roles"])
        user, current = baselines[entry["user"]]
        if current != roles:
            user.set("roles", [{"role": role} for role in roles])
            user.save(ignore_permissions=True)
        _converge_company_permissions(entry)
        applied.append(entry["user"])
    state = {
        entry["user"]: _user_state(entry["user"])
        for entry in entries
    }
    return {"applied": applied, "state": state}


@frappe.whitelist(methods=["POST"])
def restore_state(state=None):
    """Restore exact Company User Permission identities and access-relevant attributes."""
    _require_authority()
    parsed = _parse_json(state or "{}", "rollback state")
    if not isinstance(parsed, dict) or not parsed:
        _refuse("a non-empty snapshot of the previous state is required")
    allowlist = set(_integration_allowlist())
    if set(parsed) != allowlist:
        _refuse("the rollback targets must exactly match the Site-side integration-account allowlist")

    validated = {}
    permission_names = set()
    for user, snapshot in parsed.items():
        target = _require_integration_target(user)
        if not isinstance(snapshot, dict) or set(snapshot) != {"roles", "company_permissions"}:
            _refuse(f"the snapshot for {target} must contain exactly roles and company_permissions")
        roles = snapshot.get("roles")
        permissions = snapshot.get("company_permissions")
        if (
            not isinstance(roles, list)
            or not all(isinstance(role, str) and role.strip() for role in roles)
            or len(roles) != len(set(roles))
            or set(roles) - ASSIGNABLE_ROLES
        ):
            _refuse(f"the snapshot roles for {target} are incomplete, duplicated or invalid")
        for role in roles:
            if not frappe.db.exists("Role", role):
                _refuse(f"the snapshot for {target} references missing Role {role}")
        if not isinstance(permissions, list):
            _refuse(f"the snapshot for {target} lacks complete Company permission rows")
        for row in permissions:
            if not isinstance(row, dict) or set(row) != set(PERMISSION_FIELDS):
                _refuse(f"the snapshot for {target} contains an incomplete permission row")
            if row.get("user") != target or row.get("allow") != "Company":
                _refuse(f"the snapshot for {target} contains a foreign permission row")
            if (
                not isinstance(row.get("name"), str)
                or not row["name"]
                or not isinstance(row.get("for_value"), str)
                or not row["for_value"]
            ):
                _refuse(f"the snapshot for {target} contains a permission without identity")
            if row["name"] in permission_names:
                _refuse("the rollback snapshot contains duplicate permission identities")
            permission_names.add(row["name"])
            existing_identity = frappe.db.get_value(
                "User Permission", row["name"], ["user", "allow"], as_dict=True
            )
            if existing_identity and (
                existing_identity.user != target or existing_identity.allow != "Company"
            ):
                _refuse(
                    f"the snapshot permission identity {row['name']} belongs to another User Permission; "
                    "no rollback changes were applied"
                )
            if not frappe.db.exists("Company", row["for_value"]):
                _refuse(
                    f"the snapshot for {target} references missing Company {row['for_value']}; "
                    "no rollback changes were applied"
                )
            for field in ("apply_to_all_doctypes", "is_default", "hide_descendants"):
                value = row.get(field)
                if not (_flag_is(value, 0) or _flag_is(value, 1)):
                    _refuse(f"the snapshot for {target} contains an invalid {field} flag")
            if row.get("applicable_for") not in (None, "") and not isinstance(row.get("applicable_for"), str):
                _refuse(f"the snapshot for {target} contains invalid DocType applicability")
        validated[target] = {"roles": roles, "company_permissions": permissions}

    restored = {}
    for user, snapshot in validated.items():
        document = frappe.get_doc("User", user)
        wanted_roles = sorted(snapshot["roles"])
        if sorted(str(row.role) for row in document.roles) != wanted_roles:
            document.set("roles", [{"role": role} for role in wanted_roles])
            document.save(ignore_permissions=True)

        current = _company_rows(user)
        for row in current:
            frappe.delete_doc("User Permission", row["name"], ignore_permissions=True, force=True)

        for row in snapshot["company_permissions"]:
            values = {field: row[field] for field in PERMISSION_FIELDS}
            values["doctype"] = "User Permission"
            frappe.get_doc(values).insert(ignore_permissions=True, set_name=row["name"])

        restored[user] = _user_state(user)
    return {"restored": restored}
