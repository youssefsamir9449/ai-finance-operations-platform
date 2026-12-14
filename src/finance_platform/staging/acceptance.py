"""Fail-closed runner for manually dispatched Frappe 15 live acceptance."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from typing import Any, Mapping, Sequence, cast

from .config import ASSIGNABLE_ROLES

ROOT = Path(__file__).resolve().parents[3]
TEST_FILE = Path("tests/integration/test_frappe_site_contract.py")
EXTENSION_VERSION = "0.6.0"
REQUIRED = ("FINPLAT_FRAPPE_SITE_URL", "FINPLAT_FRAPPE_API_KEY",
            "FINPLAT_FRAPPE_API_SECRET", "FINPLAT_STAGING_USERS")
MUTATION = ("FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS",
            "FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED")
CORE_READ_ONLY = (
    "test_the_site_is_frappe_15_and_reports_the_installed_extension",
    "test_installed_extension_exposes_exact_authorized_user_state",
    "test_live_mariadb_runtime_reports_the_facts_used_by_restore_state",
    "test_live_non_company_user_permissions_are_readable_for_the_exact_allowlist",
)
MUTATING_TESTS = (
    "test_real_apply_and_restore_round_trip_complete_frappe_permission_state",
    "test_live_apply_and_restore_preserves_non_company_user_permissions",
    "test_live_mariadb_concurrent_restore_requests_are_compare_and_swap_serialized",
    "test_live_client_rollback_uses_confirmed_journal_state_and_reads_back_site",
)
OPTIONAL = (
    ("test_company_uses_the_typed_count_and_read_contract", ("FINPLAT_FRAPPE_COMPANY",)),
    ("test_both_gl_amount_fields_match_the_documented_precision_contract",
     ("FINPLAT_FRAPPE_COMPANY", "FINPLAT_FRAPPE_CURRENCY")),
    ("test_submitted_voucher_and_nonempty_gl_set_are_complete_and_company_attributed",
     ("FINPLAT_FRAPPE_COMPANY", "FINPLAT_FRAPPE_VOUCHER")),
)
NEGATIVE_PROBES = (
    "test_authorized_deployment_principal_cannot_target_an_unregistered_user",
    "test_an_ordinary_authenticated_user_cannot_call_deployment_readbacks",
)
EVIDENCE_KEYS = {
    "test_the_site_is_frappe_15_and_reports_the_installed_extension": "site_identity",
    "test_installed_extension_exposes_exact_authorized_user_state": "integration_user_state",
    "test_live_mariadb_runtime_reports_the_facts_used_by_restore_state": "mariadb_runtime",
    "test_live_non_company_user_permissions_are_readable_for_the_exact_allowlist": "non_company_permissions",
    "test_company_uses_the_typed_count_and_read_contract": "company_read",
    "test_both_gl_amount_fields_match_the_documented_precision_contract": "gl_precision",
    "test_submitted_voucher_and_nonempty_gl_set_are_complete_and_company_attributed": "voucher_gl",
    "test_real_apply_and_restore_round_trip_complete_frappe_permission_state": "apply_restore",
    "test_live_apply_and_restore_preserves_non_company_user_permissions": "non_company_preservation",
    "test_live_mariadb_concurrent_restore_requests_are_compare_and_swap_serialized": "concurrent_restore",
    "test_live_client_rollback_uses_confirmed_journal_state_and_reads_back_site": "client_rollback",
}


class AcceptanceError(ValueError):
    pass


@dataclass(frozen=True)
class Outcome:
    name: str
    status: str
    reason: str = ""


def parse_pytest_result(name: str, return_code: int, output: str) -> Outcome:
    """Interpret one isolated pytest invocation without writing its output to disk."""
    skip_line = next(
        (line.strip() for line in output.splitlines() if line.strip().startswith("SKIPPED [")),
        None,
    )
    if skip_line is not None:
        match = re.search(r":\d+:\s*(.*)$", skip_line)
        reason = match.group(1) if match else skip_line
        return Outcome(name, "SKIP", reason or "pytest skipped this test without a reason")
    if return_code == 0:
        return Outcome(name, "PASS")
    failure_line = next(
        (line.strip() for line in output.splitlines()
         if line.strip().startswith(("FAILED ", "ERROR "))),
        None,
    )
    if failure_line is not None:
        reason = failure_line.rsplit(" - ", 1)[-1] if " - " in failure_line else failure_line
        return Outcome(name, "FAIL", reason)
    return Outcome(name, "FAIL", f"pytest exited with status {return_code}")


def parse_users(raw: str) -> list[dict[str, Any]]:
    try:
        users = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise AcceptanceError("FINPLAT_STAGING_USERS must be valid JSON.") from exc
    if not isinstance(users, list) or not users:
        raise AcceptanceError("FINPLAT_STAGING_USERS must be a non-empty JSON list.")
    names: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(cast("list[object]", users)):
        if not isinstance(entry, dict) or set(cast("Mapping[str, Any]", entry)) != {
            "user",
            "roles",
            "companies",
        }:
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} must contain exactly user, roles and companies.")
        entry_object = cast("Mapping[str, Any]", entry)
        user, roles, companies = (
            entry_object["user"],
            entry_object["roles"],
            entry_object["companies"],
        )
        if not isinstance(user, str) or not user.strip() or user in names or user in {"Administrator", "Guest", "frappe"}:
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} has an invalid or duplicate user.")
        names.add(user)
        role_names = cast("list[object]", roles) if isinstance(roles, list) else None
        if (role_names is None or not role_names or len(role_names) != len(set(role_names))
                or any(not isinstance(role, str) or role not in ASSIGNABLE_ROLES for role in role_names)):
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} has invalid roles.")
        company_names = cast("list[object]", companies) if isinstance(companies, list) else None
        if (company_names is None or not company_names or len(company_names) != len(set(company_names))
                or any(not isinstance(company, str) or not company.strip() for company in company_names)):
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} has invalid Companies.")
        normalized.append(
            {"user": user, "roles": list(role_names), "companies": list(company_names)}
        )
    return normalized


def build_mutating_user_targets(users: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(users, (list, tuple)) or len(users) < 2:
        raise AcceptanceError("Mutating acceptance requires at least two dedicated integration users.")
    role_pool: set[str] = set()
    for entry in users:
        roles, companies = entry.get("roles"), entry.get("companies")
        role_names = cast("list[object]", roles) if isinstance(roles, list) else None
        if (role_names is None or not role_names or
                any(not isinstance(role, str) or role not in ASSIGNABLE_ROLES for role in role_names) or
                len(role_names) != len(set(role_names)) or not isinstance(companies, list) or not companies):
            raise AcceptanceError("Mutating acceptance requires non-empty allowed roles and Companies.")
        role_pool.update(cast("list[str]", role_names))
    pool = sorted(role_pool)
    if len(pool) < 2:
        raise AcceptanceError("Mutating acceptance requires two distinct roles already assigned within the integration-user set.")
    current_a, current_b = sorted(users[0]["roles"]), sorted(users[1]["roles"])
    pair = next(((a, b) for a in pool for b in pool
                 if a != b and ([a] != current_a or [b] != current_b)), None)
    if pair is None:
        raise AcceptanceError("No existing-role target pair can create a real state transition.")
    targets: list[dict[str, Any]] = [
        {
            "user": item["user"],
            "roles": list(item["roles"]),
            "companies": list(item["companies"]),
        }
        for item in users
    ]
    targets[0]["roles"], targets[1]["roles"] = [pair[0]], [pair[1]]
    return targets


def validate_environment(mode: str, env: Mapping[str, str]) -> list[dict[str, Any]]:
    if mode not in {"preflight", "read-only", "mutating"}:
        raise AcceptanceError("Unknown acceptance mode.")
    missing = [name for name in REQUIRED if not str(env.get(name, "")).strip()]
    if missing:
        raise AcceptanceError("Missing required environment variables: " + ", ".join(missing))
    url = urllib.parse.urlsplit(str(env["FINPLAT_FRAPPE_SITE_URL"]).strip())
    if not url.hostname or url.scheme not in {"http", "https"} or url.username or url.password or url.query or url.fragment:
        raise AcceptanceError("FINPLAT_FRAPPE_SITE_URL must be an HTTP(S) root URL without embedded credentials, query or fragment.")
    if url.scheme != "https" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise AcceptanceError("FINPLAT_FRAPPE_SITE_URL must use HTTPS except on loopback.")
    if str(env.get("FINPLAT_STAGING_EXTENSION_VERSION", EXTENSION_VERSION)) != EXTENSION_VERSION:
        raise AcceptanceError(
            f"This runner requires FINPLAT_STAGING_EXTENSION_VERSION={EXTENSION_VERSION}."
        )
    users = parse_users(str(env["FINPLAT_STAGING_USERS"]))
    flags = [str(env.get(name, "")).strip() for name in MUTATION]
    if mode == "mutating":
        if flags != ["1", "1"]:
            raise AcceptanceError("Mutating acceptance requires both FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1 and FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1.")
        build_mutating_user_targets(users)
    elif any(flags):
        raise AcceptanceError("Read-only acceptance refuses mutation authorization; both mutation variables must be absent.")
    return users


def build_read_only_test_plan(env: Mapping[str, str]) -> tuple[list[str], list[tuple[str, str]]]:
    selected: list[str] = list(CORE_READ_ONLY)
    not_run: list[tuple[str, str]] = []
    for name, required in OPTIONAL:
        missing = [key for key in required if not str(env.get(key, "")).strip()]
        if missing:
            not_run.append((name, "not configured: " + ", ".join(missing)))
        else:
            selected.append(name)
    for name in NEGATIVE_PROBES:
        not_run.append((name, "excluded: this probe calls apply_permissions and/or restore_state"))
    return selected, not_run


def sanitize(reason: str, env: Mapping[str, str]) -> str:
    secret_names = (*REQUIRED, "FINPLAT_FRAPPE_COMPANY", "FINPLAT_FRAPPE_CURRENCY",
                    "FINPLAT_FRAPPE_VOUCHER_TYPE", "FINPLAT_FRAPPE_VOUCHER")
    secrets = [str(env[name]).strip() for name in secret_names if str(env.get(name, "")).strip()]
    url = urllib.parse.urlsplit(str(env.get("FINPLAT_FRAPPE_SITE_URL", "")))
    secrets += [part for part in (url.hostname, url.path) if part and part != "/"]
    try:
        users = json.loads(str(env.get("FINPLAT_STAGING_USERS", "[]")))
    except (TypeError, json.JSONDecodeError):
        users = []
    for user in cast("list[object]", users) if isinstance(users, list) else []:
        if isinstance(user, dict):
            user = cast("Mapping[str, Any]", user)
            for key in ("user", "roles", "companies"):
                value = user.get(key)
                secrets += [value] if isinstance(value, str) else value if isinstance(value, list) else []
    safe = reason
    for value in sorted(
        (x for x in secrets if isinstance(cast("object", x), str) and x), key=len, reverse=True
    ):
        safe = safe.replace(value, "<redacted>")
    safe = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "<redacted-email>", safe)
    return safe[:500]


def count(value: object) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else "unavailable"


def safe(value: object, pattern: str = r"[A-Za-z0-9_.:+-]{1,160}") -> str:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else "<unavailable>"


def evidence_summary(data: Mapping[str, Any], sha: str = "") -> str:
    lines = ["LIVE ACCEPTANCE EVIDENCE", "Commit: " + (safe(sha, r"[0-9a-f]{40}") if sha else "local run")]
    identity, runtime = data.get("site_identity"), data.get("mariadb_runtime")
    if isinstance(identity, dict):
        identity = cast("Mapping[str, Any]", identity)
        lines.append(f"Site: Frappe {safe(identity.get('frappe_version'))}; extension {safe(identity.get('extension_version'))}")
    users = data.get("integration_user_state")
    if isinstance(users, dict):
        users = cast("Mapping[str, Any]", users)
        lines.append(f"Integration users: {count(users.get('integration_user_count'))}; roles: {count(users.get('role_count'))}; Company permissions: {count(users.get('company_permission_count'))}")
    if isinstance(runtime, dict):
        runtime = cast("Mapping[str, Any]", runtime)
        lines.append(f"MariaDB: {safe(runtime.get('server_version'))}; session isolation: {safe(runtime.get('transaction_isolation'))}")
        engines = runtime.get("table_engines", {})
        if isinstance(engines, dict):
            engines = cast("Mapping[str, Any]", engines)
            lines.append("Engines: " + ", ".join(f"{k}={safe(engines.get(k))}" for k in ("tabUser", "tabHas Role", "tabUser Permission")))
        index = runtime.get("user_permission_index", {})
        if isinstance(index, dict):
            index = cast("Mapping[str, Any]", index)
            reported_cols = index.get("columns")
            cols = (
                [safe(column, r"[A-Za-z0-9_$-]{1,100}") for column in cast("list[object]", reported_cols)]
                if isinstance(reported_cols, list)
                else []
            )
            lines.append("Selected index: " + safe(index.get("index_name"), r"[A-Za-z0-9_$-]{1,100}") + "; " + safe(index.get("index_type")) + f"; columns={cols}")
    for key, label, field in (("company_read", "Company rows", "matching_records"),
                              ("non_company_permissions", "Non-Company permission rows", "row_count")):
        item = data.get(key)
        if isinstance(item, dict):
            item = cast("Mapping[str, Any]", item)
            lines.append(f"{label}: {count(item.get(field))}")
    for key, label in (("gl_precision", "GL precision"),):
        item = data.get(key)
        if isinstance(item, dict):
            item = cast("Mapping[str, Any]", item)
            lines.append(f"{label}: debit={count(item.get('debit_precision'))}; credit={count(item.get('credit_precision'))}")
    item = data.get("voucher_gl")
    if isinstance(item, dict):
        item = cast("Mapping[str, Any]", item)
        lines.append(f"Submitted voucher/GL: submitted={bool(item.get('submitted'))}; rows={count(item.get('gl_entry_count'))}; stable={bool(item.get('count_stable'))}; Company-attributed={bool(item.get('company_attributed'))}")
    for key, label in (("apply_restore", "Apply/CAS"), ("non_company_preservation", "Non-Company preservation")):
        item = data.get(key)
        if isinstance(item, dict):
            item = cast("Mapping[str, Any]", item)
            lines.append(f"{label}: {item}")
    item = data.get("concurrent_restore")
    if isinstance(item, dict):
        item = cast("Mapping[str, Any]", item)
        lines.append(f"Concurrent restore: winner={safe(item.get('winner'))}; loser={safe(item.get('loser'))}; HTTP={count(item.get('loser_http_status'))}; readback={bool(item.get('winner_readback_verified'))}")
    item = data.get("client_rollback")
    if isinstance(item, dict):
        item = cast("Mapping[str, Any]", item)
        lines.append(f"Client rollback: {item}")
    cleanup = data.get("cleanup")
    if isinstance(cleanup, list):
        lines.append(
            "Cleanup: "
            + ", ".join(
                safe(cast("Mapping[str, Any]", entry).get("outcome"))
                for entry in cast("list[object]", cleanup)
                if isinstance(entry, dict)
            )
        )
    return "\n".join(lines)


def validate_mutating_evidence(evidence: object) -> list[str]:
    """Validate the exact facts and per-test cleanup records required for mutating acceptance."""
    if not isinstance(evidence, Mapping):
        return ["evidence root must be an object"]
    evidence = cast("Mapping[str, Any]", evidence)

    errors: list[str] = []
    allowed_keys = set(EVIDENCE_KEYS.values()) | {"cleanup"}
    if set(evidence) - allowed_keys:
        errors.append("unexpected top-level evidence keys")

    apply_restore = evidence.get("apply_restore")
    if not isinstance(apply_restore, Mapping) or set(
        cast("Mapping[str, Any]", apply_restore)
    ) != {"state_transition", "stale_cas_conflict_http_status"}:
        errors.append("apply_restore evidence is missing, malformed, or has unexpected fields")
    else:
        apply_restore = cast("Mapping[str, Any]", apply_restore)
        if apply_restore.get("state_transition") is not True:
            errors.append("apply_restore.state_transition must be true")
        status = apply_restore.get("stale_cas_conflict_http_status")
        if not isinstance(status, int) or isinstance(status, bool) or status != 409:
            errors.append("apply_restore.stale_cas_conflict_http_status must be 409")

    preservation = evidence.get("non_company_preservation")
    if not isinstance(preservation, Mapping) or set(
        cast("Mapping[str, Any]", preservation)
    ) != {"state_transition", "restoration_verified", "preserved"}:
        errors.append("non_company_preservation evidence is missing, malformed, or has unexpected fields")
    else:
        preservation = cast("Mapping[str, Any]", preservation)
        for field in ("state_transition", "restoration_verified", "preserved"):
            if preservation.get(field) is not True:
                errors.append(f"non_company_preservation.{field} must be true")

    concurrent = evidence.get("concurrent_restore")
    if not isinstance(concurrent, Mapping) or set(
        cast("Mapping[str, Any]", concurrent)
    ) != {"winner", "loser", "loser_http_status", "winner_readback_verified"}:
        errors.append("concurrent_restore evidence is missing, malformed, or has unexpected fields")
    else:
        concurrent = cast("Mapping[str, Any]", concurrent)
        winner, loser = concurrent.get("winner"), concurrent.get("loser")
        if winner not in ("target_a", "target_b"):
            errors.append("concurrent_restore.winner must be target_a or target_b")
        expected_loser = "target_b" if winner == "target_a" else "target_a" if winner == "target_b" else None
        if expected_loser is None or loser != expected_loser:
            errors.append("concurrent_restore.loser must be the other target")
        status = concurrent.get("loser_http_status")
        if not isinstance(status, int) or isinstance(status, bool) or status != 409:
            errors.append("concurrent_restore.loser_http_status must be 409")
        if concurrent.get("winner_readback_verified") is not True:
            errors.append("concurrent_restore.winner_readback_verified must be true")

    rollback = evidence.get("client_rollback")
    rollback_fields = {
        "confirmed_journal_restored", "stale_journal_refused",
        "unconfirmed_journals_refused", "independent_readback_verified",
    }
    if not isinstance(rollback, Mapping) or set(
        cast("Mapping[str, Any]", rollback)
    ) != rollback_fields:
        errors.append("client_rollback evidence is missing, malformed, or has unexpected fields")
    else:
        rollback = cast("Mapping[str, Any]", rollback)
        for field in sorted(rollback_fields):
            if rollback.get(field) is not True:
                errors.append(f"client_rollback.{field} must be true")

    cleanup = evidence.get("cleanup")
    if not isinstance(cleanup, list):
        errors.append("cleanup evidence must be a list of exactly four per-test records")
    else:
        if len(cast("list[object]", cleanup)) != len(MUTATING_TESTS):
            errors.append("cleanup evidence must contain exactly four records")
        seen_tests: set[str] = set()
        allowed_outcomes = (
            "original-state-noop",
            "restored-and-independently-verified",
        )
        for index, raw_item in enumerate(cast("list[object]", cleanup), start=1):
            if not isinstance(raw_item, Mapping) or set(
                cast("Mapping[str, Any]", raw_item)
            ) != {"test", "outcome", "non_company_baseline_verified"}:
                errors.append(f"cleanup record {index} is malformed or has unexpected fields")
                continue
            item = cast("Mapping[str, Any]", raw_item)
            test_name = item.get("test")
            if not isinstance(test_name, str) or test_name not in MUTATING_TESTS:
                errors.append(f"cleanup record {index} has an unexpected test identity")
            elif test_name in seen_tests:
                errors.append(f"cleanup contains a duplicate record for {test_name}")
            else:
                seen_tests.add(test_name)
            if item.get("non_company_baseline_verified") is not True:
                errors.append(f"cleanup record {index} did not verify the Non-Company baseline")
            if item.get("outcome") not in allowed_outcomes:
                errors.append(f"cleanup record {index} has an unexpected outcome")
        if set(MUTATING_TESTS) - seen_tests:
            errors.append("cleanup is missing one or more mutating-test outcomes")

    return list(dict.fromkeys(errors))


def run_suite(
    label: str, names: Sequence[str], env: Mapping[str, str], *, fail_fast: bool = False
) -> bool:
    ok = True
    for name in names:
        command = [
            sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-rs", "--tb=no",
            f"{(ROOT / TEST_FILE).as_posix()}::{name}",
        ]
        try:
            result = subprocess.run(
                command, cwd=ROOT, env=dict(env), capture_output=True, text=True, check=False
            )
        except OSError as exc:
            print(f"[ERROR] {name}: pytest could not start ({type(exc).__name__}).")
            ok = False
            if fail_fast:
                break
            continue

        # Captured test output exists only in memory and is never printed or saved.
        outcome = parse_pytest_result(name, result.returncode, result.stdout + "\n" + result.stderr)
        if outcome.status == "PASS":
            print(f"[PASS] {name}")
        elif outcome.status == "SKIP":
            print(f"[SKIP] {name}: {sanitize(outcome.reason, env)}")
            ok = False
        else:
            print(f"[FAIL] {name}: {sanitize(outcome.reason, env)}")
            ok = False

        if fail_fast and outcome.status in {"FAIL", "SKIP"}:
            break

    print(f"{label}: " + ("PASS" if ok else "INCOMPLETE/FAILED; skips are not passes"))
    return ok


def run_acceptance(mode: str, environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    try:
        validate_environment(mode, env)
    except AcceptanceError as exc:
        print("ACCEPTANCE REFUSED: " + str(exc))
        return 2
    configured = dict(env)
    configured["FINPLAT_STAGING_EXTENSION_VERSION"] = EXTENSION_VERSION
    configured.setdefault("FINPLAT_FRAPPE_VOUCHER_TYPE", "Sales Invoice")
    readonly_names, not_run = build_read_only_test_plan(configured)
    with tempfile.TemporaryDirectory(prefix="finplat-live-acceptance-") as temp:
        path = Path(temp) / "evidence.json"
        readonly_env = dict(configured)
        readonly_env.pop(MUTATION[0], None)
        readonly_env.pop(MUTATION[1], None)
        readonly_env["FINPLAT_LIVE_ACCEPTANCE_EVIDENCE_PATH"] = str(path)
        label = "Read-only acceptance" if mode == "read-only" else "Read-only preflight"
        if not run_suite(label, readonly_names, readonly_env):
            print("No mutation started because read-only preconditions failed.")
            return 1
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            evidence = {}
        if not isinstance(evidence, Mapping):
            evidence = {}
        evidence_map = cast("Mapping[str, Any]", evidence)
        missing = sorted({EVIDENCE_KEYS[name] for name in readonly_names} - set(evidence_map))
        if missing:
            print("Required read-only evidence missing: " + ", ".join(missing))
            print(evidence_summary(cast("Mapping[str, Any]", evidence), str(env.get("GITHUB_SHA", ""))))
            return 1
        if mode != "mutating":
            for name, reason in not_run:
                print(f"[NOT RUN] {name}: {reason}")
            print(evidence_summary(cast("Mapping[str, Any]", evidence), str(env.get("GITHUB_SHA", ""))))
            print("READ-ONLY ACCEPTANCE: PASS for selected checks; unconfigured evidence remains unverified.")
            return 0

        mutation_env = dict(configured)
        mutation_env["FINPLAT_LIVE_ACCEPTANCE_EVIDENCE_PATH"] = str(path)
        mutation_env[MUTATION[0]] = mutation_env[MUTATION[1]] = "1"
        if not run_suite("Mutating acceptance", MUTATING_TESTS, mutation_env, fail_fast=True):
            try:
                print(evidence_summary(cast("Mapping[str, Any]", json.loads(path.read_text(encoding="utf-8"))), str(env.get("GITHUB_SHA", ""))))
            except (OSError, json.JSONDecodeError):
                pass
            print("MUTATING LIVE ACCEPTANCE: FAILED/INCOMPLETE.")
            return 1
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            evidence = {}
        evidence_errors = validate_mutating_evidence(cast("Mapping[str, Any]", evidence))
        if evidence_errors:
            print("Mutating evidence invalid: " + "; ".join(evidence_errors))
            print(evidence_summary(cast("Mapping[str, Any]", evidence), str(env.get("GITHUB_SHA", ""))))
            return 1
        for name, reason in not_run:
            print(f"[NOT RUN] {name}: {reason}")
        print(evidence_summary(cast("Mapping[str, Any]", evidence), str(env.get("GITHUB_SHA", ""))))
        print("MUTATING LIVE ACCEPTANCE: PASS; four tests and four safe cleanup outcomes verified.")
        print("Gate changes require a separate evidence review.")
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("preflight", "read-only", "mutating"), required=True)
    return run_acceptance(parser.parse_args(argv).mode)


if __name__ == "__main__":
    raise SystemExit(main())
