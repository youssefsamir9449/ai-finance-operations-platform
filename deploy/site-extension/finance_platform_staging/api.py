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
import re
from collections.abc import Mapping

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
    """Require a Frappe Desk user separately from the Site-side deployment allowlist.

    `frappe.permissions.is_system_user` is the framework's own Desk-user test, and it is read
    from the installed Frappe rather than assumed: it exists at both the Frappe 15 and the
    Frappe 16 pins this app declares, unlike `validate_desk_user`, which exists in neither.
    A System User is an enabled Desk account by definition - a disabled account cannot hold
    the session this request already has - so no separate enabled check is made here.
    """
    from frappe.permissions import is_system_user

    if not is_system_user():
        _refuse("this method is available only to an authenticated Desk (System User) account")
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


@frappe.whitelist()
def non_company_permissions(users=None):
    """Read complete non-Company User Permission rows for the exact integration allowlist."""
    _require_authority()
    return {
        entry["user"]: [
            dict(row)
            for row in frappe.get_all(
                "User Permission",
                filters={"user": entry["user"], "allow": ["!=", "Company"]},
                fields=list(PERMISSION_FIELDS),
                order_by="name asc",
            )
        ]
        for entry in _integration_users(users)
    }


def _mariadb_session_isolation():
    """Discover the current MariaDB session isolation variable without hiding SQL failures."""
    db_type = getattr(frappe.db, "db_type", None)
    if db_type != "mariadb":
        _refuse(
            f"MariaDB transaction isolation is unavailable on database engine {db_type or 'unknown'}",
            frappe.ValidationError,
        )

    probes = (
        (
            "transaction_isolation",
            "SHOW SESSION VARIABLES LIKE 'transaction_isolation'",
        ),
        ("tx_isolation", "SHOW SESSION VARIABLES LIKE 'tx_isolation'"),
    )
    allowed = {"READ-UNCOMMITTED", "READ-COMMITTED", "REPEATABLE-READ", "SERIALIZABLE"}
    for variable, query in probes:
        try:
            rows = frappe.db.sql(query, as_dict=True)
        except Exception as exc:
            _refuse(
                "MariaDB session transaction isolation discovery failed "
                f"({type(exc).__name__}); no compatibility fallback was attempted",
                frappe.ValidationError,
            )
        if not isinstance(rows, (list, tuple)):
            _refuse(
                f"MariaDB session variable {variable} returned malformed discovery metadata",
                frappe.ValidationError,
            )
        if not rows:
            continue
        if len(rows) != 1 or not isinstance(rows[0], Mapping):
            _refuse(
                f"MariaDB session variable {variable} returned ambiguous discovery metadata",
                frappe.ValidationError,
            )

        normalized_keys = [str(key).casefold() for key in rows[0]]
        if (
            len(normalized_keys) != len(set(normalized_keys))
            or set(normalized_keys) != {"variable_name", "value"}
        ):
            _refuse(
                f"MariaDB session variable {variable} returned ambiguous or malformed fields",
                frappe.ValidationError,
            )
        values = {str(key).casefold(): value for key, value in rows[0].items()}
        returned_name = values.get("variable_name")
        raw_isolation = values.get("value")
        if (
            not isinstance(returned_name, str)
            or returned_name.casefold() != variable
            or not isinstance(raw_isolation, str)
            or not raw_isolation.strip()
        ):
            _refuse(
                f"MariaDB session variable {variable} returned missing or malformed metadata",
                frappe.ValidationError,
            )
        isolation = raw_isolation.strip().upper().replace("_", "-").replace(" ", "-")
        if isolation not in allowed:
            _refuse(
                f"MariaDB session variable {variable} returned unsupported isolation "
                f"{isolation or 'unknown'}",
                frappe.ValidationError,
            )
        return isolation

    _refuse(
        "MariaDB exposes neither transaction_isolation nor tx_isolation for the current session",
        frappe.ValidationError,
    )


@frappe.whitelist()
def mariadb_runtime():
    """Return only the fixed MariaDB facts used by restore_state's locking path."""
    _require_authority()
    db_type = getattr(frappe.db, "db_type", None)
    isolation = _mariadb_session_isolation()
    try:
        runtime_rows = frappe.db.sql(
            "SELECT VERSION() AS server_version",
            as_dict=True,
        )
        engine_rows = frappe.db.sql(
            "SELECT TABLE_NAME AS table_name, ENGINE AS engine "
            "FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME IN ('tabUser', 'tabHas Role', 'tabUser Permission')",
            as_dict=True,
        )
    except Exception as exc:
        _refuse(
            "MariaDB locking diagnostics could not read the required runtime metadata "
            f"({type(exc).__name__})",
            frappe.ValidationError,
        )
    if (
        not isinstance(runtime_rows, (list, tuple))
        or len(runtime_rows) != 1
        or not isinstance(runtime_rows[0], Mapping)
    ):
        _refuse("MariaDB runtime metadata is missing or malformed", frappe.ValidationError)
    server_version = runtime_rows[0].get("server_version")
    if not isinstance(server_version, str) or not server_version.strip():
        _refuse("MariaDB server version metadata is missing", frappe.ValidationError)
    if not isinstance(engine_rows, (list, tuple)) or not all(
        isinstance(row, Mapping) for row in engine_rows
    ):
        _refuse("MariaDB locking table metadata is missing or malformed", frappe.ValidationError)
    required_tables = ("tabUser", "tabHas Role", "tabUser Permission")
    engines = {table: None for table in required_tables}
    for row in engine_rows:
        table = row.get("table_name")
        engine = row.get("engine")
        if table in engines:
            engines[table] = str(engine).strip().upper() if isinstance(engine, str) and engine.strip() else None

    # Use the exact metadata validation and deterministic selection used immediately before the
    # MariaDB FORCE INDEX locking reads in restore_state. The returned facts are diagnostic only;
    # a successful restore_state call is still required to prove that those reads execute.
    index = _discover_user_permission_user_index(include_metadata=True)
    return {
        "db_type": db_type,
        "server_version": server_version.strip(),
        "transaction_isolation": isolation.strip(),
        "table_engines": engines,
        "user_permission_index": index,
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


class RollbackConflictError(frappe.ValidationError):
    """A compare-and-swap precondition failed; no rollback mutation was made."""

    http_status_code = 409


def _raise_rollback_conflict(message):
    """Preserve conflict detail in Frappe's v1 _server_messages and retain HTTP 409."""
    frappe.throw(message, exc=RollbackConflictError)


def _validated_restore_state(raw, label, allowlist):
    parsed = _parse_json(raw, label)
    if not isinstance(parsed, dict) or set(parsed) != allowlist:
        _refuse(
            f"{label} must contain exactly the Site-side integration-account allowlist",
            frappe.ValidationError,
        )

    validated = {}
    permission_names = set()
    for user in sorted(allowlist):
        target = _require_integration_target(user)
        snapshot = parsed[target]
        if not isinstance(snapshot, dict) or set(snapshot) != {"roles", "company_permissions"}:
            _refuse(
                f"{label} for {target} must contain exactly roles and company_permissions",
                frappe.ValidationError,
            )

        roles = snapshot.get("roles")
        permissions = snapshot.get("company_permissions")
        if (
            not isinstance(roles, list)
            or not all(isinstance(role, str) and role.strip() for role in roles)
            or len(roles) != len(set(roles))
            or set(roles) - ASSIGNABLE_ROLES
        ):
            _refuse(f"{label} roles for {target} are incomplete, duplicated or invalid", frappe.ValidationError)
        for role in roles:
            if not frappe.db.exists("Role", role):
                _refuse(f"{label} for {target} references missing Role {role}", frappe.ValidationError)

        if not isinstance(permissions, list):
            _refuse(f"{label} for {target} lacks complete Company permission rows", frappe.ValidationError)
        copied_permissions = []
        for row in permissions:
            if not isinstance(row, dict) or set(row) != set(PERMISSION_FIELDS):
                _refuse(f"{label} for {target} contains an incomplete permission row", frappe.ValidationError)
            if row.get("user") != target or row.get("allow") != "Company":
                _refuse(f"{label} for {target} contains a foreign User Permission row", frappe.ValidationError)
            if (
                not isinstance(row.get("name"), str)
                or not row["name"]
                or not isinstance(row.get("for_value"), str)
                or not row["for_value"]
            ):
                _refuse(f"{label} for {target} contains a permission without identity", frappe.ValidationError)
            if row["name"] in permission_names:
                _refuse(f"{label} contains duplicate User Permission identities", frappe.ValidationError)
            permission_names.add(row["name"])
            for field in ("apply_to_all_doctypes", "is_default", "hide_descendants"):
                value = row.get(field)
                if not (_flag_is(value, 0) or _flag_is(value, 1)):
                    _refuse(f"{label} for {target} contains an invalid {field} flag", frappe.ValidationError)
            if row.get("applicable_for") not in (None, "") and not isinstance(row.get("applicable_for"), str):
                _refuse(f"{label} for {target} contains invalid DocType applicability", frappe.ValidationError)
            if not frappe.db.exists("Company", row["for_value"]):
                _refuse(
                    f"{label} for {target} references missing Company {row['for_value']}",
                    frappe.ValidationError,
                )
            copied_permissions.append(dict(row))

        validated[target] = {
            "roles": sorted(roles),
            "company_permissions": sorted(copied_permissions, key=lambda row: row["name"]),
        }
    return validated




def _discover_user_permission_user_index(*, include_metadata=False):
    """Find a verified BTREE index whose leading column is user in this Site's schema."""
    try:
        rows = frappe.db.sql(
            "SELECT DATABASE() AS current_schema, TABLE_SCHEMA AS table_schema, "
            "TABLE_NAME AS table_name, INDEX_NAME AS index_name, "
            "SEQ_IN_INDEX AS seq_in_index, COLUMN_NAME AS column_name, "
            "INDEX_TYPE AS index_type "
            "FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tabUser Permission' "
            "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
            as_dict=True,
        )
    except Exception as exc:
        _refuse(
            "conflict-safe rollback could not inspect MariaDB User Permission index metadata "
            f"({type(exc).__name__}); no Site state was modified",
            frappe.ValidationError,
        )

    if not isinstance(rows, (list, tuple)) or not rows:
        _refuse(
            "conflict-safe rollback requires a usable tabUser Permission index whose leading "
            "column is user; index metadata is empty",
            frappe.ValidationError,
        )

    indexes = {}
    index_types = {}
    for row in rows:
        if not isinstance(row, Mapping):
            _refuse(
                "MariaDB User Permission index metadata is malformed; no Site state was modified",
                frappe.ValidationError,
            )
        current_schema = row.get("current_schema")
        table_schema = row.get("table_schema")
        table_name = row.get("table_name")
        index_name = row.get("index_name")
        sequence = row.get("seq_in_index")
        column_name = row.get("column_name")
        index_type = row.get("index_type")
        if (
            not isinstance(current_schema, str)
            or not current_schema.strip()
            or table_schema != current_schema
            or table_name != "tabUser Permission"
            or not isinstance(index_name, str)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", index_name)
            or isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or sequence < 1
            or not isinstance(column_name, str)
            or not column_name
            or not isinstance(index_type, str)
            or not index_type.strip()
        ):
            _refuse(
                "MariaDB User Permission index metadata is malformed or contains an unsafe "
                "index identifier; no Site state was modified",
                frappe.ValidationError,
            )
        normalized_type = index_type.upper()
        if index_name in index_types and index_types[index_name] != normalized_type:
            _refuse(
                "MariaDB User Permission index metadata is ambiguous; no Site state was modified",
                frappe.ValidationError,
            )
        index_types[index_name] = normalized_type
        columns = indexes.setdefault(index_name, {})
        if sequence in columns:
            _refuse(
                "MariaDB User Permission index metadata is ambiguous; no Site state was modified",
                frappe.ValidationError,
            )
        columns[sequence] = column_name

    candidates = []
    for index_name, columns in indexes.items():
        if sorted(columns) != list(range(1, len(columns) + 1)):
            _refuse(
                "MariaDB User Permission index metadata has an incomplete column sequence; "
                "no Site state was modified",
                frappe.ValidationError,
            )
        if columns.get(1) == "user" and index_types[index_name] == "BTREE":
            candidates.append(index_name)

    if not candidates:
        _refuse(
            "conflict-safe rollback requires a usable BTREE index on tabUser Permission "
            "whose leading column is user; none was found",
            frappe.ValidationError,
        )
    if len({name.casefold() for name in candidates}) != len(candidates):
        _refuse(
            "MariaDB User Permission index metadata contains ambiguous index names; "
            "no Site state was modified",
            frappe.ValidationError,
        )
    selected = sorted(candidates, key=lambda name: (name.casefold(), name))[0]
    if include_metadata:
        return {
            "index_name": selected,
            "index_type": index_types[selected],
            "columns": [indexes[selected][sequence] for sequence in sorted(indexes[selected])],
        }
    return selected


def _read_locked_restore_state(users, *, user_permission_index=None):
    """Read latest roles/permission rows using locking reads, not a stale RR snapshot."""
    placeholders = ", ".join(["%s"] * len(users))
    if frappe.db.db_type == "mariadb":
        if (
            not isinstance(user_permission_index, str)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", user_permission_index)
        ):
            _refuse(
                "conflict-safe rollback has no safely validated User Permission user index",
                frappe.ValidationError,
            )
        role_rows = frappe.db.sql(
            "SELECT `parent`, `role` FROM `tabHas Role` "
            f"WHERE `parent` IN ({placeholders}) "
            "AND `parenttype` = 'User' AND `parentfield` = 'roles' "
            "ORDER BY `parent`, `idx` FOR UPDATE",
            tuple(users),
            as_dict=True,
        )
        permission_rows = frappe.db.sql(
            "SELECT `name`, `user`, `allow`, `for_value`, "
            "`apply_to_all_doctypes`, `applicable_for`, `is_default`, `hide_descendants` "
            f"FROM `tabUser Permission` FORCE INDEX (`{user_permission_index}`) "
            f"WHERE `user` IN ({placeholders}) AND `allow` = 'Company' "
            "ORDER BY `user`, `name` FOR UPDATE",
            tuple(users),
            as_dict=True,
        )
    elif frappe.db.db_type == "postgres":
        role_rows = frappe.db.sql(
            'SELECT "parent", "role" FROM "tabHas Role" '
            f'WHERE "parent" IN ({placeholders}) '
            'AND "parenttype" = \'User\' AND "parentfield" = \'roles\' '
            'ORDER BY "parent", "idx" FOR UPDATE',
            tuple(users),
            as_dict=True,
        )
        permission_rows = frappe.db.sql(
            'SELECT "name", "user", "allow", "for_value", "apply_to_all_doctypes", '
            '"applicable_for", "is_default", "hide_descendants" '
            'FROM "tabUser Permission" '
            f'WHERE "user" IN ({placeholders}) AND "allow" = \'Company\' '
            'ORDER BY "user", "name" FOR UPDATE',
            tuple(users),
            as_dict=True,
        )
    else:
        _refuse(
            f"conflict-safe rollback is unsupported on database engine {getattr(frappe.db, 'db_type', 'unknown')}",
            frappe.ValidationError,
        )

    state = {user: {"roles": [], "company_permissions": []} for user in users}
    for row in role_rows:
        user = str(row.get("parent") or "")
        role = row.get("role")
        if user not in state or not isinstance(role, str) or not role:
            _raise_rollback_conflict(
                "rollback conflict: malformed current Has Role rows; no Site state was modified"
            )
        state[user]["roles"].append(role)
    for user in users:
        state[user]["roles"].sort()

    for row in permission_rows:
        user = str(row.get("user") or "")
        if user not in state:
            _raise_rollback_conflict(
                "rollback conflict: a Company permission is attributed to an unexpected user"
            )
        state[user]["company_permissions"].append(
            {field: row.get(field) for field in PERMISSION_FIELDS}
        )
    for user in users:
        state[user]["company_permissions"].sort(key=lambda row: str(row.get("name") or ""))
    return state


def _lock_restore_targets(users, permission_names):
    """Lock every row and insertion gap that can affect target roles or Company permissions.

    MariaDB requires InnoDB REPEATABLE READ. The User Permission.user index range is locked using
    next-key locking, and the Has Role rows are read with FOR UPDATE. The parent User rows are locked
    as the common serialization point for the normal User document save path.

    PostgreSQL requires READ COMMITTED. SHARE ROW EXCLUSIVE locks on User, Has Role and User Permission
    block concurrent DML; subsequent locking reads get a fresh statement snapshot. Other engines or
    transaction isolation modes fail closed.
    """
    db_type = getattr(frappe.db, "db_type", None)
    placeholders = ", ".join(["%s"] * len(users))
    if db_type == "mariadb":
        isolation = _mariadb_session_isolation()
        if isolation != "REPEATABLE-READ":
            _refuse(
                "conflict-safe rollback requires MariaDB InnoDB REPEATABLE READ; "
                f"the current isolation is {isolation or 'unknown'}",
                frappe.ValidationError,
            )

        engine_rows = frappe.db.sql(
            "SELECT TABLE_NAME AS table_name, ENGINE AS engine "
            "FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME IN ('tabUser', 'tabHas Role', 'tabUser Permission')",
            as_dict=True,
        )
        engines = {
            str(row.get("table_name") or ""): str(row.get("engine") or "").upper()
            for row in engine_rows
        }
        if any(engines.get(table) != "INNODB" for table in (
            "tabUser", "tabHas Role", "tabUser Permission"
        )):
            _refuse(
                "conflict-safe rollback requires tabUser, tabHas Role and tabUser Permission to use InnoDB",
                frappe.ValidationError,
            )

        permission_index = _discover_user_permission_user_index()
        locked_users = frappe.db.sql(
            f"SELECT `name` FROM `tabUser` WHERE `name` IN ({placeholders}) FOR UPDATE",
            tuple(users),
            as_dict=True,
        )
        if {str(row.get("name") or "") for row in locked_users} != set(users):
            _raise_rollback_conflict(
                "rollback conflict: one or more integration User records changed or disappeared; "
                "no Site state was modified"
            )
        if permission_names:
            name_placeholders = ", ".join(["%s"] * len(permission_names))
            frappe.db.sql(
                "SELECT `name` FROM `tabUser Permission` "
                f"WHERE `name` IN ({name_placeholders}) FOR UPDATE",
                tuple(permission_names),
                as_dict=True,
            )
        return permission_index

    if db_type == "postgres":
        isolation_rows = frappe.db.sql("SHOW transaction_isolation", as_dict=True)
        isolation = (
            str(next(iter(isolation_rows[0].values())) or "").lower()
            if isolation_rows
            else ""
        )
        if isolation != "read committed":
            _refuse(
                "conflict-safe rollback requires PostgreSQL READ COMMITTED; "
                f"the current isolation is {isolation or 'unknown'}",
                frappe.ValidationError,
            )
        for table in ('"tabUser"', '"tabHas Role"', '"tabUser Permission"'):
            frappe.db.sql(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        locked_users = frappe.db.sql(
            f'SELECT "name" FROM "tabUser" WHERE "name" IN ({placeholders}) FOR UPDATE',
            tuple(users),
            as_dict=True,
        )
        if {str(row.get("name") or "") for row in locked_users} != set(users):
            _raise_rollback_conflict(
                "rollback conflict: one or more integration User records changed or disappeared; "
                "no Site state was modified"
            )
        return None

    _refuse(
        f"conflict-safe rollback is unsupported on database engine {db_type or 'unknown'}; "
        "no Site state was modified",
        frappe.ValidationError,
    )

def _rollback_conflicts(actual, expected):
    conflicts = []
    for user in sorted(expected):
        expected_state = expected[user]
        actual_state = actual[user]
        details = []
        if actual_state["roles"] != expected_state["roles"]:
            details.append("roles changed")
        expected_rows = {row["name"]: row for row in expected_state["company_permissions"]}
        actual_rows = {row["name"]: row for row in actual_state["company_permissions"]}
        added = sorted(set(actual_rows) - set(expected_rows))
        removed = sorted(set(expected_rows) - set(actual_rows))
        changed = sorted(
            name for name in set(expected_rows) & set(actual_rows)
            if expected_rows[name] != actual_rows[name]
        )
        if added or removed or changed:
            details.append(
                "Company User Permissions changed "
                f"(added={added}, removed={removed}, changed={changed})"
            )
        if details:
            conflicts.append(f"{user}: " + "; ".join(details))
    return conflicts


@frappe.whitelist(methods=["POST"])
def restore_state(state=None, expected_current=None):
    """Compare and restore atomically; a newer Site change is a conflict, never overwritten."""
    _require_authority()
    allowlist = set(_integration_allowlist())
    desired = _validated_restore_state(state, "rollback snapshot", allowlist)
    expected = _validated_restore_state(expected_current, "expected current state", allowlist)

    users = sorted(allowlist)
    permission_names = sorted(
        {
            row["name"]
            for state_by_user in desired.values()
            for row in state_by_user["company_permissions"]
        }
    )
    permission_index = _lock_restore_targets(users, permission_names)

    # Read permission-name collisions with a locking/current read after taking the engine locks.
    if permission_names:
        name_placeholders = ", ".join(["%s"] * len(permission_names))
        identity_rows = frappe.db.sql(
            "SELECT `name`, `user`, `allow` FROM `tabUser Permission` "
            f"WHERE `name` IN ({name_placeholders}) FOR UPDATE",
            tuple(permission_names),
            as_dict=True,
        )
        expected_owners = {
            row["name"]: (user, "Company")
            for user, snapshot in desired.items()
            for row in snapshot["company_permissions"]
        }
        for row in identity_rows:
            expected_owner = expected_owners.get(row.get("name"))
            if expected_owner != (row.get("user"), row.get("allow")):
                _raise_rollback_conflict(
                    f"rollback conflict: permission identity {row.get('name')} is owned by "
                    "another User Permission; no Site state was modified"
                )

    # This read and every mutation below run in this same Frappe request transaction while the
    # engine-specific locks remain held. Frappe commits only after the request succeeds and rolls
    # back the transaction when this method raises.
    actual = _read_locked_restore_state(users, user_permission_index=permission_index)
    conflicts = _rollback_conflicts(actual, expected)
    if conflicts:
        _raise_rollback_conflict(
            "rollback conflict; no Site state was modified: " + " | ".join(conflicts)
        )

    # An already-restored state is a no-op. Avoid deleting/recreating identical permission records.
    if actual == desired:
        return {"restored": actual}

    for user in users:
        current = actual[user]
        snapshot = desired[user]
        if current["roles"] != snapshot["roles"]:
            document = frappe.get_doc("User", user)
            document.set("roles", [{"role": role} for role in snapshot["roles"]])
            document.save(ignore_permissions=True)

        if current["company_permissions"] != snapshot["company_permissions"]:
            for row in current["company_permissions"]:
                frappe.delete_doc(
                    "User Permission", row["name"], ignore_permissions=True, force=True
                )
            for row in snapshot["company_permissions"]:
                values = {field: row[field] for field in PERMISSION_FIELDS}
                values["doctype"] = "User Permission"
                frappe.get_doc(values).insert(ignore_permissions=True, set_name=row["name"])

    restored = _read_locked_restore_state(users, user_permission_index=permission_index)
    return {"restored": restored}
