"""Preflight: what the Site is, before anything is changed.

Every check here is a read. Nothing is installed, created or modified, and a check that cannot be taken
is a failure rather than a pass: the point of a preflight is to find out before deploying, not to report
a green line for a Site it never reached.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Mapping

from finance_platform.staging.config import (
    EXTENSION_API_CONTRACT,
    FORBIDDEN_ROLES,
    StagingConfig,
    extension_api_method,
)

#: The extension methods a preflight may call, and the arguments each one actually accepts. A probe
#: parameter that the method does not take is not a probe: it is a failed call that a looser reader
#: would report as "the method is missing". The deploy methods (`apply_permissions`, `restore_state`)
#: change the Site, so a preflight never calls them - it records that they are declared and leaves
#: calling them to `deploy`.
READ_ONLY_METHODS: tuple[str, ...] = tuple(
    name for name, endpoint in EXTENSION_API_CONTRACT.items() if not endpoint.mutating
)
from finance_platform.staging.site import (
    SecretUnavailable,
    SecretReader,
    SiteOperator,
    SiteUnavailable,
    credential_for,
)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if not check.ok)


def run_preflight(
    config: StagingConfig,
    *,
    operator: SiteOperator | None,
    environ: Mapping[str, str] | None = None,
    openbao: SecretReader | None = None,
) -> PreflightReport:
    """Inspect the environment and the Site. Reads only; never changes anything."""
    checks: list[Check] = []

    # 1. The credentials the configuration references have to be present in this run.
    for user in config.users:
        try:
            credential_for(user.secret_ref, environ=environ, openbao=openbao)
        except SecretUnavailable as exc:
            checks.append(Check(f"credential:{user.name}", False, str(exc)))
        else:
            checks.append(Check(f"credential:{user.name}", True, "the reference resolves in this run"))

    # 2. No integration user may hold a role the platform refuses to grant.
    for user in config.users:
        forbidden = sorted(set(user.roles) & FORBIDDEN_ROLES)
        checks.append(
            Check(
                f"roles:{user.name}",
                not forbidden,
                "no privileged role" if not forbidden else f"asks for {', '.join(forbidden)}",
            )
        )

    if operator is None:
        checks.append(
            Check(
                "site:reachable",
                False,
                "no Site operator was configured, so nothing was probed and nothing is claimed",
            )
        )
        return PreflightReport(tuple(checks))

    # 3. The Site answers, and it is the version the kit was written for.
    try:
        facts = operator.probe()
    except SiteUnavailable as exc:
        checks.append(Check("site:reachable", False, str(exc)))
        return PreflightReport(tuple(checks))
    checks.append(Check("site:reachable", True, f"{facts.site} answered as Frappe {facts.frappe_version}"))
    checks.append(
        Check(
            "site:frappe_major",
            facts.major == config.frappe_major,
            f"Frappe {facts.frappe_version} against the pinned major {config.frappe_major}",
        )
    )

    # 4. The extension the gates call: present, at the declared version, with its methods.
    installed = facts.app_versions.get(config.extension.name)
    checks.append(
        Check(
            "extension:installed",
            installed is not None,
            f"{config.extension.name} {installed or 'is not installed'}",
        )
    )
    checks.append(
        Check(
            "extension:version",
            installed == config.extension.version,
            f"installed {installed or 'nothing'}, expected {config.extension.version}",
        )
    )
    for method in config.extension.methods:
        name = method.rsplit(".", 1)[-1]
        if name not in READ_ONLY_METHODS:
            checks.append(
                Check(
                    f"method:{method}",
                    True,
                    "declared; it changes the Site, so only deploy calls it",
                )
            )
            continue
        checks.append(_probe_method(operator, config, method))

    # 5. The extension's own version, which is the one the kit compares against its configuration.
    checks.append(_extension_reported_version(operator, config))

    # 6. The Companies and the integration users the configuration names exist on the Site.
    checks.append(_check_companies(operator, config))
    checks.extend(_check_users(operator, config))
    return PreflightReport(tuple(checks))


def _users_argument(config: StagingConfig) -> str:
    """Use the deployment module's one structured integration-user contract."""
    import json

    from finance_platform.staging.deploy import users_argument

    return json.dumps(users_argument(config), sort_keys=True)


def _method_arguments(config: StagingConfig, name: str) -> dict[str, object]:
    """The arguments each read-only extension method actually accepts."""
    if name == "version":
        return {}
    if name in {"user_roles"}:
        return {"user": config.users[0].name}
    if name == "mariadb_runtime":
        return {}
    return {"users": _users_argument(config)}


def _answer_is_usable(name: str, answer: object, config: StagingConfig) -> tuple[bool, str]:
    """Validate endpoint envelopes and exact target sets, never only their truthiness."""
    from finance_platform.staging.verify import _flag_is, _permission_contract

    expected_users = {user.name for user in config.users}
    expected_companies = {company.name for company in config.companies}
    if name == "version":
        if not isinstance(answer, Mapping) or set(answer) != {"app", "version"}:
            return False, "the version method answered without the exact app/version object"
        version = answer.get("version")
        if not isinstance(version, str) or not version.strip():
            return False, "the version method answered without a version"
        if answer.get("app") != config.extension.name:
            return False, "the version method reported an unexpected app name"
        return True, f"reported {answer['app']} {version}"
    if name == "company_permissions":
        if not isinstance(answer, Mapping) or set(answer) != expected_users:
            return False, "company_permissions omitted or added integration users"
        details = []
        for user in config.users:
            ok, detail = _permission_contract(
                user.name, expected_companies, answer[user.name]
            )
            if not ok:
                details.append(f"{user.name}: {detail}")
        return not details, "; ".join(details) if details else "complete permission rows for every user"
    if name == "non_company_permissions":
        if not isinstance(answer, Mapping) or set(answer) != expected_users:
            return False, "non_company_permissions omitted or added integration users"
        fields = {
            "name", "user", "allow", "for_value", "apply_to_all_doctypes",
            "applicable_for", "is_default", "hide_descendants",
        }
        details = []
        total_rows = 0
        seen_names = set()
        for user in config.users:
            rows = answer[user.name]
            if not isinstance(rows, list):
                details.append(f"{user.name}: non-Company permission rows are not a list")
                continue
            names = []
            for row in rows:
                if not isinstance(row, Mapping) or set(row) != fields:
                    details.append(f"{user.name}: a non-Company permission row is incomplete")
                    continue
                row_name = row.get("name")
                if (
                    not isinstance(row_name, str) or not row_name
                    or row.get("user") != user.name
                    or not isinstance(row.get("allow"), str)
                    or not row["allow"] or row["allow"] == "Company"
                    or not isinstance(row.get("for_value"), str)
                    or not isinstance(row.get("apply_to_all_doctypes"), (int, bool))
                    or row["apply_to_all_doctypes"] not in (0, 1)
                    or not isinstance(row.get("is_default"), (int, bool))
                    or row["is_default"] not in (0, 1)
                    or not isinstance(row.get("hide_descendants"), (int, bool))
                    or row["hide_descendants"] not in (0, 1)
                    or row.get("applicable_for") not in (None, "")
                       and not isinstance(row.get("applicable_for"), str)
                ):
                    details.append(f"{user.name}: a non-Company permission row is malformed")
                    continue
                if row_name in seen_names:
                    details.append("non-Company permission row identities are not unique")
                seen_names.add(row_name)
                names.append(row_name)
                total_rows += 1
            if names != sorted(names):
                details.append(f"{user.name}: non-Company permission rows are not canonically ordered")
        return (
            not details,
            "; ".join(details)
            if details
            else f"complete non-Company permission rows for every user ({total_rows} row(s))",
        )
    if name == "mariadb_runtime":
        required = {
            "db_type", "server_version", "transaction_isolation",
            "table_engines", "user_permission_index",
        }
        if not isinstance(answer, Mapping) or set(answer) != required:
            return False, "mariadb_runtime did not return the exact runtime metadata object"
        if answer.get("db_type") != "mariadb":
            return False, "the Site database is not MariaDB"
        version = answer.get("server_version")
        if not isinstance(version, str) or not version.strip():
            return False, "MariaDB server version is missing"
        isolation = answer.get("transaction_isolation")
        if (
            not isinstance(isolation, str)
            or isolation.upper().replace("_", "-") != "REPEATABLE-READ"
        ):
            return False, f"MariaDB session isolation is not REPEATABLE-READ: {isolation!r}"
        engines = answer.get("table_engines")
        expected_tables = {"tabUser", "tabHas Role", "tabUser Permission"}
        if (
            not isinstance(engines, Mapping)
            or set(engines) != expected_tables
            or any(value != "INNODB" for value in engines.values())
        ):
            return False, "the required User, Has Role and User Permission tables are not all InnoDB"
        index = answer.get("user_permission_index")
        if (
            not isinstance(index, Mapping)
            or set(index) != {"index_name", "index_type", "columns"}
            or not isinstance(index.get("index_name"), str)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", index["index_name"])
            or index.get("index_type") != "BTREE"
            or not isinstance(index.get("columns"), list)
            or not index["columns"]
            or not all(isinstance(column, str) and column for column in index["columns"])
            or index["columns"][0] != "user"
        ):
            return False, "the selected User Permission index is not a safe BTREE index led by user"
        return True, (
            f"MariaDB {version.strip()}, REPEATABLE-READ, required tables InnoDB, "
            f"selected index {index['index_name']}({', '.join(index['columns'])})"
        )
    if name == "user_state":
        if not isinstance(answer, Mapping) or set(answer) != expected_users:
            return False, "user_state omitted or added integration users"
        details = []
        for user in config.users:
            state = answer[user.name]
            if not isinstance(state, Mapping) or set(state) != {"roles", "company_permissions"}:
                details.append(f"{user.name}: state has an invalid response schema")
                continue
            roles = state.get("roles")
            if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
                details.append(f"{user.name}: roles are malformed")
            elif set(roles) != set(user.roles) or len(roles) != len(user.roles):
                details.append(f"{user.name}: roles do not match configuration")
            ok, detail = _permission_contract(
                user.name, expected_companies, state.get("company_permissions")
            )
            if not ok:
                details.append(f"{user.name}: {detail}")
        return not details, "; ".join(details) if details else "complete roles and permissions for every user"
    if name == "isolation":
        if (
            not isinstance(answer, Mapping)
            or set(answer) != {"isolated", "per_user"}
            or not isinstance(answer.get("isolated"), bool)
        ):
            return False, "isolation did not return the exact boolean/per-user object"
        per_user = answer.get("per_user")
        if not isinstance(per_user, Mapping) or set(per_user) != expected_users:
            return False, "isolation omitted or added per-user results"
        details = []
        expected_fields = {
            "user", "allow", "for_value", "apply_to_all_doctypes",
            "applicable_for", "is_default", "hide_descendants",
        }
        required = {"ok", "expected", "actual", "missing", "unexpected", "duplicates", "invalid"}
        for user in config.users:
            item = per_user[user.name]
            if not isinstance(item, Mapping) or set(item) != required:
                details.append(f"{user.name}: isolation response is incomplete")
                continue
            list_fields = ("expected", "actual", "missing", "unexpected", "duplicates", "invalid")
            if not isinstance(item.get("ok"), bool) or any(
                not isinstance(item.get(field), list) for field in list_fields
            ) or any(
                not all(isinstance(value, str) for value in item[field])
                for field in ("missing", "unexpected", "duplicates", "invalid")
            ):
                details.append(f"{user.name}: isolation response has invalid field types")
                continue
            expected_rows = item["expected"]
            if not all(isinstance(row, Mapping) and set(row) == expected_fields for row in expected_rows):
                details.append(f"{user.name}: expected permission rows are malformed")
                continue
            expected_values = {str(row.get("for_value") or "") for row in expected_rows}
            if expected_values != expected_companies or len(expected_rows) != len(expected_companies):
                details.append(f"{user.name}: expected permission rows do not match configured Companies")
            if any(
                row.get("user") != user.name
                or row.get("allow") != "Company"
                or not _flag_is(row.get("apply_to_all_doctypes"), 1)
                or row.get("applicable_for") not in (None, "")
                or not _flag_is(row.get("is_default"), 0)
                or not _flag_is(row.get("hide_descendants"), 1)
                for row in expected_rows
            ):
                details.append(f"{user.name}: expected permission rows have non-global behavior")
            try:
                actual_ok, actual_detail = _permission_contract(
                    user.name, expected_companies, item["actual"]
                )
            except SiteUnavailable as exc:
                details.append(f"{user.name}: {exc}")
                continue
            calculated_ok = (
                actual_ok
                and not any(item[field] for field in ("missing", "unexpected", "duplicates", "invalid"))
                and expected_values == expected_companies
                and len(expected_rows) == len(expected_companies)
            )
            if item["ok"] is not calculated_ok:
                details.append(f"{user.name}: isolation ok contradicts the returned permission rows")
            if not item["ok"]:
                details.append(
                    f"{user.name}: {actual_detail}; missing {item['missing']}, "
                    f"unexpected {item['unexpected']}, duplicates {item['duplicates']}, "
                    f"invalid {item['invalid']}"
                )
        summary_matches = answer["isolated"] == all(
            isinstance(per_user[user.name], Mapping)
            and per_user[user.name].get("ok") is True
            for user in config.users
        )
        if not summary_matches:
            details.append("the isolation summary contradicts its per-user results")
        return not details, "; ".join(details) if details else "all configured users are isolated"
    return False, f"{name} has no response contract this preflight knows"


def _probe_method(operator: SiteOperator, config: StagingConfig, method: str) -> Check:
    """Call the method with its exact arguments and validate the full response."""
    name = method.rsplit(".", 1)[-1]
    if name == "user_roles":
        for user in config.users:
            try:
                answer = operator.call(method, params={"user": user.name})
            except SiteUnavailable as exc:
                return Check(f"method:{method}", False, str(exc))
            if not isinstance(answer, list) or not all(
                isinstance(role, str) and role for role in answer
            ):
                return Check(f"method:{method}", False, f"user_roles for {user.name} returned a malformed role list")
            if set(answer) != set(user.roles) or len(answer) != len(user.roles):
                return Check(
                    f"method:{method}",
                    False,
                    f"roles for {user.name} differ: expected {sorted(user.roles)}, found {sorted(answer)}",
                )
            if set(answer) & {"System Manager", "Administrator"}:
                return Check(f"method:{method}", False, f"{user.name} has a prohibited privileged role")
        return Check(f"method:{method}", True, "exact roles verified for every integration user")
    try:
        answer = operator.call(method, params=_method_arguments(config, name))
    except SiteUnavailable as exc:
        return Check(f"method:{method}", False, str(exc))
    try:
        usable, detail = _answer_is_usable(name, answer, config)
    except SiteUnavailable as exc:
        return Check(f"method:{method}", False, str(exc))
    return Check(f"method:{method}", usable, detail)


def _extension_reported_version(operator: SiteOperator, config: StagingConfig) -> Check:
    """What the app itself says its version is, beside what the Bench reports for it."""
    try:
        answer = operator.call(extension_api_method(config.extension.name, "version"), params={})
    except SiteUnavailable as exc:
        return Check("extension:reported_version", False, str(exc))
    if (
        not isinstance(answer, Mapping)
        or set(answer) != {"app", "version"}
        or answer.get("app") != config.extension.name
        or not isinstance(answer.get("version"), str)
        or not answer["version"].strip()
    ):
        return Check(
            "extension:reported_version",
            False,
            "the extension version endpoint returned an unexpected or malformed response",
        )
    reported = answer["version"]
    return Check(
        "extension:reported_version",
        reported == config.extension.version,
        f"the app reports {reported}, expected {config.extension.version}",
    )


def _check_companies(operator: SiteOperator, config: StagingConfig) -> Check:
    try:
        rows = operator.read("Company", filters=[], fields=["name"])
    except SiteUnavailable as exc:
        return Check("companies", False, str(exc))
    present = {str(row.get("name")) for row in rows}
    missing = sorted(company.name for company in config.companies if company.name not in present)
    return Check(
        "companies",
        not missing,
        "every configured Company exists" if not missing else f"missing {', '.join(missing)}",
    )


def _check_users(operator: SiteOperator, config: StagingConfig) -> list[Check]:
    checks: list[Check] = []
    for user in config.users:
        try:
            rows = operator.read("User", filters=[["name", "=", user.name]], fields=["name", "enabled"])
        except SiteUnavailable as exc:
            checks.append(Check(f"user:{user.name}", False, str(exc)))
            continue
        if not rows:
            checks.append(Check(f"user:{user.name}", False, "the user does not exist on the Site"))
            continue
        enabled = rows[0].get("enabled")
        checks.append(
            Check(
                f"user:{user.name}",
                bool(enabled) if enabled is not None else True,
                "exists" if enabled in (None, 1, True) else "exists but is disabled",
            )
        )
    return checks
