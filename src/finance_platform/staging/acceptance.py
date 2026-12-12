"""Fail-closed runner for manually dispatched Frappe 15 live acceptance."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .config import ASSIGNABLE_ROLES

ROOT = Path(__file__).resolve().parents[3]
TEST_FILE = Path("tests/integration/test_frappe_site_contract.py")
EXTENSION_VERSION = "0.3.0"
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


def parse_users(raw: str) -> list[dict]:
    try:
        users = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise AcceptanceError("FINPLAT_STAGING_USERS must be valid JSON.") from exc
    if not isinstance(users, list) or not users:
        raise AcceptanceError("FINPLAT_STAGING_USERS must be a non-empty JSON list.")
    names, normalized = set(), []
    for index, entry in enumerate(users):
        if not isinstance(entry, dict) or set(entry) != {"user", "roles", "companies"}:
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} must contain exactly user, roles and companies.")
        user, roles, companies = entry["user"], entry["roles"], entry["companies"]
        if not isinstance(user, str) or not user.strip() or user in names or user in {"Administrator", "Guest", "frappe"}:
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} has an invalid or duplicate user.")
        names.add(user)
        if (not isinstance(roles, list) or not roles or len(roles) != len(set(roles))
                or any(not isinstance(role, str) or role not in ASSIGNABLE_ROLES for role in roles)):
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} has invalid roles.")
        if (not isinstance(companies, list) or not companies or len(companies) != len(set(companies))
                or any(not isinstance(company, str) or not company.strip() for company in companies)):
            raise AcceptanceError(f"FINPLAT_STAGING_USERS entry {index + 1} has invalid Companies.")
        normalized.append({"user": user, "roles": list(roles), "companies": list(companies)})
    return normalized


def build_mutating_user_targets(users: Sequence[Mapping]) -> list[dict]:
    if not isinstance(users, (list, tuple)) or len(users) < 2:
        raise AcceptanceError("Mutating acceptance requires at least two dedicated integration users.")
    role_pool = set()
    for entry in users:
        roles, companies = entry.get("roles"), entry.get("companies")
        if (not isinstance(roles, list) or not roles or
                any(not isinstance(role, str) or role not in ASSIGNABLE_ROLES for role in roles) or
                len(roles) != len(set(roles)) or not isinstance(companies, list) or not companies):
            raise AcceptanceError("Mutating acceptance requires non-empty allowed roles and Companies.")
        role_pool.update(roles)
    pool = sorted(role_pool)
    if len(pool) < 2:
        raise AcceptanceError("Mutating acceptance requires two distinct roles already assigned within the integration-user set.")
    current_a, current_b = sorted(users[0]["roles"]), sorted(users[1]["roles"])
    pair = next(((a, b) for a in pool for b in pool
                 if a != b and ([a] != current_a or [b] != current_b)), None)
    if pair is None:
        raise AcceptanceError("No existing-role target pair can create a real state transition.")
    targets = [{"user": item["user"], "roles": list(item["roles"]), "companies": list(item["companies"])}
               for item in users]
    targets[0]["roles"], targets[1]["roles"] = [pair[0]], [pair[1]]
    return targets


def validate_environment(mode: str, env: Mapping[str, str]) -> list[dict]:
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
        raise AcceptanceError("This runner requires FINPLAT_STAGING_EXTENSION_VERSION=0.3.0.")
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
    selected, not_run = list(CORE_READ_ONLY), []
    for name, required in OPTIONAL:
        missing = [key for key in required if not str(env.get(key, "")).strip()]
        if missing:
            not_run.append((name, "not configured: " + ", ".join(missing)))
        else:
            selected.append(name)
    for name in NEGATIVE_PROBES:
        not_run.append((name, "excluded: this probe calls apply_permissions and/or restore_state"))
    return selected, not_run


def parse_junit(xml_text: str) -> list[Outcome]:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise AcceptanceError("Pytest did not produce a valid JUnit report.") from exc
    results = []
    for case in root.iter("testcase"):
        skip, failure, error = case.find("skipped"), case.find("failure"), case.find("error")
        if skip is not None:
            item, status = skip, "SKIP"
        elif failure is not None:
            item, status = failure, "FAIL"
        elif error is not None:
            item, status = error, "ERROR"
        else:
            results.append(Outcome(case.attrib.get("name", ""), "PASS"))
            continue
        reason = item.attrib.get("message") or "".join(item.itertext()).strip()
        results.append(Outcome(case.attrib.get("name", ""), status,
                               reason.splitlines()[0] if reason else "no reason supplied"))
    return results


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
    for user in users if isinstance(users, list) else []:
        if isinstance(user, dict):
            for key in ("user", "roles", "companies"):
                value = user.get(key)
                secrets += [value] if isinstance(value, str) else value if isinstance(value, list) else []
    safe = reason
    for value in sorted((x for x in secrets if isinstance(x, str) and x), key=len, reverse=True):
        safe = safe.replace(value, "<redacted>")
    safe = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "<redacted-email>", safe)
    return safe[:500]


def count(value: object) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else "unavailable"


def safe(value: object, pattern: str = r"[A-Za-z0-9_.:+-]{1,160}") -> str:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else "<unavailable>"


def evidence_summary(data: Mapping, sha: str = "") -> str:
    lines = ["LIVE ACCEPTANCE EVIDENCE", "Commit: " + (safe(sha, r"[0-9a-f]{40}") if sha else "local run")]
    identity, runtime = data.get("site_identity"), data.get("mariadb_runtime")
    if isinstance(identity, dict):
        lines.append(f"Site: Frappe {safe(identity.get('frappe_version'))}; extension {safe(identity.get('extension_version'))}")
    users = data.get("integration_user_state")
    if isinstance(users, dict):
        lines.append(f"Integration users: {count(users.get('integration_user_count'))}; roles: {count(users.get('role_count'))}; Company permissions: {count(users.get('company_permission_count'))}")
    if isinstance(runtime, dict):
        lines.append(f"MariaDB: {safe(runtime.get('server_version'))}; session isolation: {safe(runtime.get('transaction_isolation'))}")
        engines = runtime.get("table_engines", {})
        if isinstance(engines, dict):
            lines.append("Engines: " + ", ".join(f"{k}={safe(engines.get(k))}" for k in ("tabUser", "tabHas Role", "tabUser Permission")))
        index = runtime.get("user_permission_index", {})
        if isinstance(index, dict):
            cols = index.get("columns", [])
            cols = [safe(c, r"[A-Za-z0-9_$-]{1,100}") for c in cols] if isinstance(cols, list) else []
            lines.append("Selected index: " + safe(index.get("index_name"), r"[A-Za-z0-9_$-]{1,100}") + "; " + safe(index.get("index_type")) + f"; columns={cols}")
    for key, label, field in (("company_read", "Company rows", "matching_records"),
                              ("non_company_permissions", "Non-Company permission rows", "row_count")):
        item = data.get(key)
        if isinstance(item, dict):
            lines.append(f"{label}: {count(item.get(field))}")
    for key, label in (("gl_precision", "GL precision"),):
        item = data.get(key)
        if isinstance(item, dict):
            lines.append(f"{label}: debit={count(item.get('debit_precision'))}; credit={count(item.get('credit_precision'))}")
    item = data.get("voucher_gl")
    if isinstance(item, dict):
        lines.append(f"Submitted voucher/GL: submitted={bool(item.get('submitted'))}; rows={count(item.get('gl_entry_count'))}; stable={bool(item.get('count_stable'))}; Company-attributed={bool(item.get('company_attributed'))}")
    for key, label in (("apply_restore", "Apply/CAS"), ("non_company_preservation", "Non-Company preservation")):
        item = data.get(key)
        if isinstance(item, dict):
            lines.append(f"{label}: {item}")
    item = data.get("concurrent_restore")
    if isinstance(item, dict):
        lines.append(f"Concurrent restore: winner={safe(item.get('winner'))}; loser={safe(item.get('loser'))}; HTTP={count(item.get('loser_http_status'))}; readback={bool(item.get('winner_readback_verified'))}")
    item = data.get("client_rollback")
    if isinstance(item, dict):
        lines.append(f"Client rollback: {item}")
    cleanup = data.get("cleanup")
    if isinstance(cleanup, list):
        lines.append("Cleanup: " + ", ".join(safe(x.get("outcome")) for x in cleanup if isinstance(x, dict)))
    return "\n".join(lines)


def run_suite(label: str, names: Sequence[str], env: Mapping[str, str], evidence_path: Path) -> bool:
    report = evidence_path.with_name(label.lower().replace(" ", "-") + ".junit.xml")
    command = [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-rs", "--tb=short",
               f"--junitxml={report}", *(f"{TEST_FILE.as_posix()}::{name}" for name in names)]
    try:
        result = subprocess.run(command, cwd=ROOT, env=dict(env), capture_output=True, text=True, check=False)
    except OSError as exc:
        print(f"{label}: pytest could not start ({type(exc).__name__}).")
        return False
    if not report.is_file():
        print(f"{label}: no JUnit report; pytest exit={result.returncode}.")
        return False
    try:
        parsed = parse_junit(report.read_text(encoding="utf-8"))
    except (OSError, AcceptanceError):
        print(f"{label}: invalid JUnit report.")
        return False
    by_name: dict[str, list[Outcome]] = {}
    for item in parsed:
        by_name.setdefault(item.name, []).append(item)
    ok = result.returncode == 0
    for name in names:
        matches = by_name.get(name, [])
        if len(matches) != 1:
            print(f"[NOT EXECUTED] {name}: expected one result, found {len(matches)}.")
            ok = False
        elif matches[0].status == "PASS":
            print(f"[PASS] {name}")
        else:
            item = matches[0]
            print(f"[{item.status}] {name}: {sanitize(item.reason, env)}")
            ok = False
    for extra in sorted(set(by_name) - set(names)):
        print(f"[UNEXPECTED RESULT] {extra}")
        ok = False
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
        if not run_suite(label, readonly_names, readonly_env, path):
            print("No mutation started because read-only preconditions failed.")
            return 1
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            evidence = {}
        missing = sorted({EVIDENCE_KEYS[name] for name in readonly_names} - set(evidence))
        if missing:
            print("Required read-only evidence missing: " + ", ".join(missing))
            print(evidence_summary(evidence, str(env.get("GITHUB_SHA", ""))))
            return 1
        if mode != "mutating":
            for name, reason in not_run:
                print(f"[NOT RUN] {name}: {reason}")
            print(evidence_summary(evidence, str(env.get("GITHUB_SHA", ""))))
            print("READ-ONLY ACCEPTANCE: PASS for selected checks; unconfigured evidence remains unverified.")
            return 0

        mutation_env = dict(configured)
        mutation_env["FINPLAT_LIVE_ACCEPTANCE_EVIDENCE_PATH"] = str(path)
        mutation_env[MUTATION[0]] = mutation_env[MUTATION[1]] = "1"
        if not run_suite("Mutating acceptance", MUTATING_TESTS, mutation_env, path):
            try:
                print(evidence_summary(json.loads(path.read_text(encoding="utf-8")), str(env.get("GITHUB_SHA", ""))))
            except (OSError, json.JSONDecodeError):
                pass
            print("MUTATING LIVE ACCEPTANCE: FAILED/INCOMPLETE.")
            return 1
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            evidence = {}
        missing = sorted({EVIDENCE_KEYS[name] for name in MUTATING_TESTS} - set(evidence))
        cleanup = evidence.get("cleanup")
        clean = (isinstance(cleanup, list) and len(cleanup) == 4 and
                 all(isinstance(x, dict) and x.get("non_company_baseline_verified") is True and
                     x.get("outcome") in {"original-state-noop", "restored-and-independently-verified"} for x in cleanup))
        if not clean:
            missing.append("four independently verified cleanup outcomes")
        if missing:
            print("Mutating evidence missing: " + ", ".join(missing))
            print(evidence_summary(evidence, str(env.get("GITHUB_SHA", ""))))
            return 1
        for name, reason in not_run:
            print(f"[NOT RUN] {name}: {reason}")
        print(evidence_summary(evidence, str(env.get("GITHUB_SHA", ""))))
        print("MUTATING LIVE ACCEPTANCE: PASS; four tests and four safe cleanup outcomes verified.")
        print("Gate changes require a separate evidence review.")
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("preflight", "read-only", "mutating"), required=True)
    return run_acceptance(parser.parse_args(argv).mode)


if __name__ == "__main__":
    raise SystemExit(main())
