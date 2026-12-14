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
: "${AGENCY_INTEGRATION_USER:?Set AGENCY_INTEGRATION_USER to the designated integration account}"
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

if [[ ! -f "$RUNTIME_VALIDATOR" || ! -f "$SCRIPT_DIR/extension_digest.py" ]]; then
  printf 'Agency runtime validator or extension digest tool is missing.\n' >&2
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
print(frappe["version"])
print(by_name["erpnext"]["sha"])
print(by_name["crm"]["sha"])
extension = by_name["finance_platform_staging"]
print(extension["name"])
print(extension["version"])
print(extension["sha256"])
print(extension["frappe_dependency"])
print(env["bench_runtime"]["python"]["version"])
print(env["bench_runtime"]["bench_cli"]["version"])
print(env["node"]["version"])
print(env["javascript_package_manager"]["version"])
print(env["services"]["database"]["version"])
print(env["services"]["cache"]["version"])
PY
)
if [[ "${#LOCK_VALUES[@]}" -ne 14 ]]; then
  printf 'Could not read all Agency lock values.\n' >&2
  exit 2
fi

EXPECTED_PYTHON="${LOCK_VALUES[8]}"
EXPECTED_BENCH="${LOCK_VALUES[9]}"
EXPECTED_NODE="${LOCK_VALUES[10]}"
EXPECTED_YARN="${LOCK_VALUES[11]}"
EXPECTED_MARIADB="${LOCK_VALUES[12]}"
export EXPECTED_MARIADB
EXPECTED_REDIS="${LOCK_VALUES[13]}"
EXTENSION_NAME="${LOCK_VALUES[4]}"
EXPECTED_EXTENSION_VERSION="${LOCK_VALUES[5]}"
EXPECTED_EXTENSION_SHA256="${LOCK_VALUES[6]}"
export AGENCY_EXTENSION_NAME="$EXTENSION_NAME" AGENCY_EXTENSION_VERSION="$EXPECTED_EXTENSION_VERSION"
export AGENCY_EXTENSION_SHA256="$EXPECTED_EXTENSION_SHA256"
export AGENCY_EXTENSION_FRAPPE_DEPENDENCY="${LOCK_VALUES[7]}"
export AGENCY_EXPECTED_FRAPPE_VERSION="${LOCK_VALUES[1]}"

# The extension is a locked Bench app; its presence is checked once its name is known from the lock.
if [[ ! -e "$AGENCY_BENCH_PATH/apps/$EXTENSION_NAME" ]]; then
  printf 'Agency Bench is incomplete; missing apps/%s.\n' "$EXTENSION_NAME" >&2
  exit 2
fi
# The installed extension content must be the locked artifact, not merely an importable module.
python3.14 "$SCRIPT_DIR/extension_digest.py" "$AGENCY_BENCH_PATH/apps/$EXTENSION_NAME" \
  --verify "$EXPECTED_EXTENSION_SHA256" || {
  printf 'The installed %s does not match the locked sha256 %s.\n' "$EXTENSION_NAME" "$EXPECTED_EXTENSION_SHA256" >&2
  exit 1
}
printf 'PASS %s content matches the locked artifact sha256.\n' "$EXTENSION_NAME"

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
verify_app erpnext "${LOCK_VALUES[2]}"
verify_app crm "${LOCK_VALUES[3]}"

APP_LIST="$(cd "$AGENCY_BENCH_PATH" && bench --site "$AGENCY_SITE" list-apps)"
for required_app in frappe erpnext crm "$EXTENSION_NAME"; do
  if ! grep -Eq "^$required_app([[:space:]]|$)" <<<"$APP_LIST"; then
    printf 'Agency Site is missing installed app: %s\n' "$required_app" >&2
    exit 1
  fi
  printf 'PASS Agency Site app: %s\n' "$required_app"
done

# The extension must also be registered with the Bench itself, not only importable: bench-level
# registration is what makes install-app, migrate and updates treat it as an app.
if ! grep -qx "$EXTENSION_NAME" "$AGENCY_BENCH_PATH/sites/apps.txt"; then
  printf '%s is not registered in the Bench sites/apps.txt; it is not a Bench app here.\n' "$EXTENSION_NAME" >&2
  exit 1
fi
printf 'PASS Bench app registry: %s\n' "$EXTENSION_NAME"

cd "$AGENCY_BENCH_PATH"
export AGENCY_ERPNext_COMPANY
export AGENCY_INTEGRATION_USER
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

# The Sales Order fallback hook is present too, and create_customer_on_status_change=0 does not
# disable it (pinned crm@b625726a): its create is closed by ERPNext's own CRM Settings gate below,
# and a Site where that hook is missing is a Site the expectation was not checked on.
so_hooks = hooks.get("Sales Order", {})
so_validators = so_hooks.get("before_validate", [])
if "crm.fcrm.doctype.erpnext_crm_settings.erpnext_crm_settings.create_customer_on_sales_order" not in so_validators:
    raise RuntimeError("Sales Order customer hook was not registered by the installed CRM app")

routes = frappe.get_hooks("website_route_rules")
if not any(
    isinstance(rule, dict)
    and rule.get("from_route") == "/crm/<path:app_path>"
    and rule.get("to_route") == "crm"
    for rule in routes
):
    raise RuntimeError("Frappe CRM /crm route rule is not registered")

# The staging extension's origin claim must be installed as a real runtime dependency: a Bench app,
# an installed Site app, the locked version in both the module and the distribution, and a callable
# endpoint. Its presence is checked without calling it, so the validation mutates nothing. A present
# endpoint is also NOT a concurrency claim: only the self-hosted MariaDB race test can close that.
extension_name = os.environ["AGENCY_EXTENSION_NAME"]
expected_extension_version = os.environ["AGENCY_EXTENSION_VERSION"]
if extension_name not in frappe.get_installed_apps():
    raise RuntimeError(f"{extension_name} is not an installed app on this Agency Site")
importlib.import_module(extension_name)
for module in (
    f"{extension_name}.customer_origin",
    f"{extension_name}.company_update",
    f"{extension_name}.agency_reads",
    f"{extension_name}.api",
    f"{extension_name}.connection_facts",
    f"{extension_name}.hooks",
):
    importlib.import_module(module)
declared = str(frappe.get_attr(f"{extension_name}.__version__") or "")
if declared != expected_extension_version:
    raise RuntimeError(
        f"the installed {extension_name} is {declared!r}, not the locked version "
        f"{expected_extension_version!r}"
    )
import importlib.metadata

distribution = importlib.metadata.version(extension_name)
if distribution != expected_extension_version:
    raise RuntimeError(
        f"the {extension_name} distribution in this Site's environment is {distribution!r}, not "
        f"the locked version {expected_extension_version!r}"
    )

# The running Frappe must both match the Agency lock exactly and satisfy the extension's declared
# compatibility range: a newer Frappe outside the contract is refused even if it happens to import.
running_frappe = str(frappe.__version__ or "")
expected_frappe = os.environ["AGENCY_EXPECTED_FRAPPE_VERSION"]
if running_frappe != expected_frappe:
    raise RuntimeError(
        f"the running Frappe is {running_frappe!r}, not the locked {expected_frappe!r}"
    )
dependency = os.environ["AGENCY_EXTENSION_FRAPPE_DEPENDENCY"]
for clause in dependency.split(","):
    clause = clause.strip()
    if clause.startswith(">="):
        floor = tuple(int(part) for part in clause[2:].split("."))
        if tuple(int(part) for part in running_frappe.split(".")) < floor:
            raise RuntimeError(
                f"the running Frappe {running_frappe} is below the {extension_name} contract {clause}"
            )
    elif clause.startswith("<"):
        ceiling = tuple(int(part) for part in clause[1:].split("."))
        if tuple(int(part) for part in running_frappe.split(".")) >= ceiling:
            raise RuntimeError(
                f"the running Frappe {running_frappe} is outside the {extension_name} contract {clause}"
            )

try:
    claim = frappe.get_attr(f"{extension_name}.customer_origin.claim_origin")
except Exception as exc:
    raise RuntimeError(
        "the staging extension's customer-origin endpoint "
        f"({extension_name}.customer_origin.claim_origin) is not installed on this Site: "
        f"{exc}. Install the finance_platform_staging app before accepting provisioning."
    )
if not callable(claim):
    raise RuntimeError(
        f"{extension_name}.customer_origin.claim_origin is not callable; the staging "
        "extension on this Site does not provide the origin claim."
    )

# The extension's read-only connection-facts endpoint must be callable too - checked without
# calling it, exactly like the claim: it is the endpoint the platform's Agency connection
# verification reads for its own permission answers, and a Site whose extension predates it is
# not the locked extension.
try:
    facts = frappe.get_attr(f"{extension_name}.connection_facts.connection_facts")
except Exception as exc:
    raise RuntimeError(
        "the staging extension's connection-facts endpoint "
        f"({extension_name}.connection_facts.connection_facts) is not installed on this Site: "
        f"{exc}. The locked extension version provides it; install the locked artifact."
    )
if not callable(facts):
    raise RuntimeError(
        f"{extension_name}.connection_facts.connection_facts is not callable; the platform's "
        "Agency connection verification cannot read its permission answers from this Site."
    )

# The endpoint's documented database prerequisites, verified against the live MariaDB runtime this
# validation itself runs on: MariaDB, the Customer table on InnoDB, and - inside this read-only
# request's own Frappe transaction - autocommit disabled with an active transaction, which is the
# state the endpoint's row lock requires. This proves the prerequisites exist, not that a race was
# run against them.
if str(getattr(frappe.db, "db_type", "")) != "mariadb":
    raise RuntimeError("the Agency Site must run on MariaDB for the origin claim's row locks")
engine_rows = frappe.db.sql(
    "select engine from information_schema.tables "
    "where table_schema = database() and table_name = 'tabCustomer'",
    as_dict=True,
)
engine = str((engine_rows[0] or {}).get("engine") or "") if engine_rows else ""
if engine.lower() != "innodb":
    raise RuntimeError(
        f"tabCustomer is stored with {engine or 'an unknown engine'}; the origin claim's "
        "FOR UPDATE row lock would not hold"
    )
autocommit_rows = frappe.db.sql("SELECT @@session.autocommit AS autocommit", as_dict=True)
transaction_rows = frappe.db.sql("SHOW SESSION STATUS LIKE 'In_transaction'", as_dict=True)
if (
    not autocommit_rows
    or str(autocommit_rows[0].get("autocommit")).strip() not in {"0", "0.0"}
):
    raise RuntimeError("this request's MariaDB session has autocommit enabled; a row lock could not be held")
if (
    not transaction_rows
    or str(transaction_rows[0].get("value") or "").strip().upper() not in {"1", "ON"}
):
    raise RuntimeError("this request has no active MariaDB transaction for the origin claim to lock in")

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

# The designated integration account: an existing, enabled Desk account whose Customer-write and
# CRM Deal-read permissions the origin claim needs, and whose username the Site-side
# integration-account allowlist carries (the claim endpoint refuses every other caller). Its API
# credential must already exist: the account's persisted API key is what the platform's Agency
# connection authenticates with. Read-only checks; the account is provisioned by the activation
# stages, never by validation.
integration_user = os.environ["AGENCY_INTEGRATION_USER"]
if not frappe.db.exists("User", integration_user):
    raise RuntimeError(
        f"the designated integration account {integration_user} does not exist on this Site"
    )
user_row = frappe.db.get_value(
    "User",
    integration_user,
    ("enabled", "user_type"),
    as_dict=True,
)
if not user_row or int(user_row.enabled or 0) != 1 or user_row.user_type != "System User":
    raise RuntimeError(
        f"the designated integration account {integration_user} is not an enabled System User; "
        "the origin claim is available only to an authenticated Desk account"
    )
allowlist = frappe.conf.get("finance_platform_staging_integration_users")
if allowlist != [integration_user]:
    raise RuntimeError(
        "the Site-side finance_platform_staging_integration_users allowlist is "
        f"{allowlist!r}, not exactly [{integration_user!r}]; the origin-claim endpoint "
        "refuses callers outside this allowlist"
    )
if not frappe.has_permission("Customer", "write", user=integration_user):
    raise RuntimeError(
        f"the integration account {integration_user} cannot write Customer; the origin claim "
        "checks the framework permission against the locked document and would refuse it"
    )
if not frappe.has_permission("CRM Deal", "read", user=integration_user):
    raise RuntimeError(
        f"the integration account {integration_user} cannot read CRM Deal; the origin claim "
        "verifies the named Deal is readable by the caller and would refuse every claim"
    )
if not frappe.db.get_value("User", integration_user, "api_key"):
    raise RuntimeError(
        f"the integration account {integration_user} holds no API key, so its credentials were "
        "never generated: the platform's Agency connection cannot authenticate as it. Run the "
        "activation's credential stage and hand off the pair before validating"
    )
print(
    f"PASS integration account {integration_user} exists, is allowlisted, holds the permissions "
    "the origin claim checks, and carries a generated API key"
)

# ERPNext's own CRM Settings is the gate that closes the Sales Order and Quotation paths the CRM
# checkbox cannot: erpnext.crm.frappe_crm_api.create_customer runs validate_frappe_crm_sync()
# first, which throws while enable_frappe_crm_data_synchronization is clear. A Site with the gate
# open fails validation here instead of provisioning silently-unsafe native Customer creation.
if not frappe.db.exists("DocType", "CRM Settings"):
    raise RuntimeError("ERPNext CRM Settings DocType is missing; ERPNext is not fully installed")
erpnext_sync = frappe.get_single("CRM Settings")
if int(erpnext_sync.enable_frappe_crm_data_synchronization or 0) != 0:
    raise RuntimeError(
        "ERPNext's CRM Settings.enable_frappe_crm_data_synchronization is enabled, so the CRM's "
        "native Sales Order and Quotation paths can create an ERPNext Customer of their own; "
        "clear it so the platform is the only creation authority"
    )


def require_custom_field(doctype, fieldname, *, unique=False):
    rows = frappe.get_all(
        "Custom Field",
        filters={"dt": doctype, "fieldname": fieldname},
        fields=["fieldtype", "unique"],
        limit=2,
    )
    if not rows:
        raise RuntimeError(
            f"Required custom field {doctype}.{fieldname} is missing; see "
            "docs/integrations/frappe-crm.md and docs/integrations/erpnext.md for the definitions "
            "the platform depends on"
        )
    if len(rows) > 1:
        raise RuntimeError(f"More than one {doctype}.{fieldname} custom field exists")
    row = rows[0]
    if row.fieldtype != "Data":
        raise RuntimeError(
            f"{doctype}.{fieldname} must be a Data field, not {row.fieldtype!r}: the CRM's own "
            "crm_deal and erpnext_customer links are Data fields, and the platform's identity "
            "fields match them"
        )
    if unique and not int(row.unique or 0):
        raise RuntimeError(
            f"{doctype}.{fieldname} must be unique: it is a legal-identity field, and the unique "
            "index is the control that makes two Customers for one identity impossible"
        )


# The platform's Deal identity and reconciliation fields on the CRM side.
require_custom_field("CRM Deal", "platform_opportunity_id", unique=True)
require_custom_field("CRM Deal", "platform_operation_key")
# The link fields the CRM app creates when its ERPNext integration is enabled, and which the
# platform's reciprocal-verification reads and writes.
require_custom_field("CRM Deal", "erpnext_customer")
require_custom_field("Customer", "crm_deal")
require_custom_field("Quotation", "crm_deal")
# The platform's legal-identity and reconciliation fields on the ERPNext side.
require_custom_field("Customer", "platform_crm_organization", unique=True)
require_custom_field("Customer", "platform_crm_contact", unique=True)
require_custom_field("Customer", "platform_operation_key", unique=True)

print("PASS CRM DocTypes, Python imports, registered hooks, /crm route, ERPNext CRM Settings, the native Customer-creation gate, the custom fields the platform depends on, and the designated integration account's allowlist and permissions")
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
