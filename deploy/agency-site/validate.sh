#!/usr/bin/env bash
# Read-only Agency Site validation. Start the Bench web server before running this script.
set -Eeuo pipefail
set +x

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
APP_LOCK="$SCRIPT_DIR/apps.lock.json"
ENV_LOCK="$SCRIPT_DIR/environment.lock.json"
RUNTIME_VALIDATOR="$SCRIPT_DIR/runtime_validation.py"

: "${AGENCY_BENCH_PATH:?Set AGENCY_BENCH_PATH to the provisioned Bench path}"
: "${AGENCY_SITE:?Set AGENCY_SITE to the provisioned Agency Site hostname}"
: "${AGENCY_ERPNext_COMPANY:?Set AGENCY_ERPNext_COMPANY to the configured Agency Company}"
: "${AGENCY_BASE_URL:?Set AGENCY_BASE_URL to the running Agency Site URL, e.g. http://127.0.0.1:8000}"

if [[ "$AGENCY_BENCH_PATH" != /* || "$AGENCY_BENCH_PATH" == "$REPO_ROOT"/* ]]; then
  printf 'AGENCY_BENCH_PATH must be absolute and outside the platform repository.\n' >&2
  exit 2
fi

for required_path in apps/frappe/.git apps/erpnext/.git apps/crm/.git sites config env/bin/python Procfile; do
  if [[ ! -e "$AGENCY_BENCH_PATH/$required_path" ]]; then
    printf 'Agency Bench is incomplete; missing %s.\n' "$AGENCY_BENCH_PATH/$required_path" >&2
    exit 2
  fi
done

if [[ ! -f "$RUNTIME_VALIDATOR" ]]; then
  printf 'Agency runtime validator is missing.\n' >&2
  exit 2
fi

for command_name in python3.14 bench git curl node yarn mariadb redis-server; do
  command -v "$command_name" >/dev/null 2>&1 || {
    printf 'Required validation command is missing: %s\n' "$command_name" >&2
    exit 2
  }
done

# Reject unsupported hosts before accepting any Agency validation result.
python3.14 "$RUNTIME_VALIDATOR" platform

mapfile -t LOCK_VALUES < <(python3.14 - "$APP_LOCK" "$ENV_LOCK" <<'PY'
import json
import sys

apps = json.load(open(sys.argv[1], encoding="utf-8"))
env = json.load(open(sys.argv[2], encoding="utf-8"))
frappe = apps["bench"]["frappe"]
by_name = {item["name"]: item for item in apps["apps"]}
print(frappe["sha"])
print(by_name["erpnext"]["sha"])
print(by_name["crm"]["sha"])
print(env["bench_runtime"]["python"]["version"])
print(env["bench_runtime"]["bench_cli"]["version"])
print(env["node"]["version"])
print(env["javascript_package_manager"]["version"])
print(env["services"]["database"]["version"])
print(env["services"]["cache"]["version"])
PY
)
if [[ "${#LOCK_VALUES[@]}" -ne 9 ]]; then
  printf 'Could not read all Agency lock values.\n' >&2
  exit 2
fi

EXPECTED_PYTHON="${LOCK_VALUES[3]}"
EXPECTED_BENCH="${LOCK_VALUES[4]}"
EXPECTED_NODE="${LOCK_VALUES[5]}"
EXPECTED_YARN="${LOCK_VALUES[6]}"
EXPECTED_MARIADB="${LOCK_VALUES[7]}"
export EXPECTED_MARIADB
EXPECTED_REDIS="${LOCK_VALUES[8]}"

assert_version() {
  local actual="$1" expected="$2" label="$3"
  if [[ "$actual" != "$expected" ]]; then
    printf '%s version mismatch: expected %s, found %s\n' "$label" "$expected" "$actual" >&2
    exit 1
  fi
}

assert_version "$(python3.14 --version | awk '{print $2}')" "$EXPECTED_PYTHON" "Host Python"
assert_version "$("$AGENCY_BENCH_PATH/env/bin/python" --version | awk '{print $2}')" "$EXPECTED_PYTHON" "Bench Python"
assert_version "$(bench --version | awk '{print $NF}')" "$EXPECTED_BENCH" "Frappe Bench"
assert_version "$(node --version | sed 's/^v//')" "$EXPECTED_NODE" "Node.js"
assert_version "$(yarn --version)" "$EXPECTED_YARN" "Yarn"
if ! mariadb --version | grep -Fq "$EXPECTED_MARIADB"; then
  printf 'MariaDB client version mismatch: expected %s.\n' "$EXPECTED_MARIADB" >&2
  exit 1
fi
python3.14 "$RUNTIME_VALIDATOR" redis --bench-path "$AGENCY_BENCH_PATH" \
  --environment-lock "$ENV_LOCK" --expected-version "$EXPECTED_REDIS" --site "$AGENCY_SITE"

verify_app() {
  local app="$1" expected="$2"
  local actual
  actual="$(git -C "$AGENCY_BENCH_PATH/apps/$app" rev-parse HEAD)"
  if [[ "$actual" != "$expected" ]]; then
    printf '%s commit mismatch: expected %s, found %s\n' "$app" "$expected" "$actual" >&2
    exit 1
  fi
  printf 'PASS app revision: %s %s\n' "$app" "$actual"
}

verify_app frappe "${LOCK_VALUES[0]}"
verify_app erpnext "${LOCK_VALUES[1]}"
verify_app crm "${LOCK_VALUES[2]}"

APP_LIST="$(cd "$AGENCY_BENCH_PATH" && bench --site "$AGENCY_SITE" list-apps)"
for required_app in frappe erpnext crm; do
  if ! grep -Eq "^$required_app([[:space:]]|$)" <<<"$APP_LIST"; then
    printf 'Agency Site is missing installed app: %s\n' "$required_app" >&2
    exit 1
  fi
  printf 'PASS Agency Site app: %s\n' "$required_app"
done

cd "$AGENCY_BENCH_PATH"
export AGENCY_ERPNext_COMPANY
bench --site "$AGENCY_SITE" console <<'PY'
import importlib
import os
import frappe

db_facts = frappe.db.sql(
    "SELECT VERSION(), @@character_set_server, @@collation_server, "
    "@@skip_character_set_client_handshake, @@innodb_snapshot_isolation",
    as_list=True,
)[0]
db_version, charset, collation, skip_handshake, snapshot_isolation = map(str, db_facts)
expected_db = os.environ["EXPECTED_MARIADB"]
if not db_version.startswith(expected_db + "-") and db_version != expected_db:
    raise RuntimeError(f"MariaDB server version mismatch: expected {expected_db}, found {db_version}")
if charset != "utf8mb4" or collation != "utf8mb4_unicode_ci":
    raise RuntimeError(f"MariaDB charset/collation mismatch: {charset}, {collation}")
if skip_handshake not in ("1", "ON") or snapshot_isolation.upper() != "OFF":
    raise RuntimeError(
        "MariaDB required settings mismatch: "
        f"skip_character_set_client_handshake={skip_handshake}, "
        f"innodb_snapshot_isolation={snapshot_isolation}"
    )

required = (
    "CRM Organization",
    "CRM Lead",
    "CRM Deal",
    "Contact",
    "CRM Lead Status",
    "CRM Deal Status",
    "ERPNext CRM Settings",
)
missing = [name for name in required if not frappe.db.exists("DocType", name)]
if missing:
    raise RuntimeError(f"Missing CRM DocTypes: {missing}")

for module in (
    "crm.hooks",
    "crm.api",
    "crm.fcrm.doctype.crm_lead.crm_lead",
    "crm.fcrm.doctype.crm_deal.crm_deal",
    "crm.fcrm.doctype.crm_organization.crm_organization",
    "crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings",
):
    importlib.import_module(module)

hooks = frappe.get_hooks("doc_events", {})
deal_hooks = hooks.get("CRM Deal", {})
deal_updates = deal_hooks.get("on_update", [])
if "crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings.create_customer_in_erpnext" not in deal_updates:
    raise RuntimeError("CRM Deal customer hook was not registered by the installed CRM app")

routes = frappe.get_hooks("website_route_rules")
if not any(
    isinstance(rule, dict)
    and rule.get("from_route") == "/crm/<path:app_path>"
    and rule.get("to_route") == "crm"
    for rule in routes
):
    raise RuntimeError("Frappe CRM /crm route rule is not registered")

settings = frappe.get_single("ERPNext CRM Settings")
expected_company = os.environ["AGENCY_ERPNext_COMPANY"]
actual = {
    "enabled": int(settings.enabled or 0),
    "create_customer_on_status_change": int(settings.create_customer_on_status_change or 0),
    "is_erpnext_in_different_site": int(settings.is_erpnext_in_different_site or 0),
    "erpnext_company": settings.erpnext_company,
}
expected = {
    "enabled": 1,
    "create_customer_on_status_change": 0,
    "is_erpnext_in_different_site": 0,
    "erpnext_company": expected_company,
}
if actual != expected:
    raise RuntimeError(f"Unexpected ERPNext CRM Settings: {actual!r}; expected {expected!r}")

print("PASS CRM DocTypes, Python imports, registered hooks, /crm route and ERPNext CRM Settings")
PY

HTTP_STATUS="$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' --max-time 15 --header "Host: $AGENCY_SITE" "${AGENCY_BASE_URL%/}/crm")"
case "$HTTP_STATUS" in
  200|301|302|303|307|308)
    printf 'PASS HTTP CRM route: %s (%s)\n' "$AGENCY_BASE_URL/crm" "$HTTP_STATUS"
    ;;
  *)
    printf 'CRM route returned unexpected HTTP status %s at %s/crm\n' "$HTTP_STATUS" "${AGENCY_BASE_URL%/}" >&2
    exit 1
    ;;
esac

printf 'Agency Site smoke validation passed. This run checked the real Bench/Site and HTTP route.\n'
