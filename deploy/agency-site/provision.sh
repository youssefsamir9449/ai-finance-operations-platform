#!/usr/bin/env bash
# Provision the one Agency Bench/Site from the repository's immutable app lock.
# This script never provisions or changes a customer Site.
set -Eeuo pipefail
set +x

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
APP_LOCK="$SCRIPT_DIR/apps.lock.json"
ENV_LOCK="$SCRIPT_DIR/environment.lock.json"
RUNTIME_VALIDATOR="$SCRIPT_DIR/runtime_validation.py"
EXTENSION_DIGEST_TOOL="$SCRIPT_DIR/extension_digest.py"
EXTENSION_APP_SOURCE="$REPO_ROOT/deploy/site-extension"

: "${AGENCY_BENCH_PATH:?Set AGENCY_BENCH_PATH to an absolute path outside this repository}"
: "${AGENCY_SITE:?Set AGENCY_SITE to the new Agency Site hostname}"

if [[ "$AGENCY_BENCH_PATH" != /* || "$AGENCY_BENCH_PATH" == "$REPO_ROOT"/* ]]; then
  printf 'AGENCY_BENCH_PATH must be absolute and outside the platform repository.\n' >&2
  exit 2
fi
if [[ ! "$AGENCY_SITE" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$ ]]; then
  printf 'AGENCY_SITE must be a valid hostname without a scheme or path.\n' >&2
  exit 2
fi
if [[ -n "${AGENCY_INTEGRATION_USER:-}" && "$AGENCY_INTEGRATION_USER" == *\'* ]]; then
  printf 'AGENCY_INTEGRATION_USER must not contain a single quote: it is configured as a Python literal through the supported set-config path.\n' >&2
  exit 2
fi
if [[ ! -f "$APP_LOCK" || ! -f "$ENV_LOCK" || ! -f "$RUNTIME_VALIDATOR" || ! -f "$EXTENSION_DIGEST_TOOL" ]]; then
  printf 'Agency lock files, the runtime validator or the extension digest tool are missing.\n' >&2
  exit 2
fi
if [[ ! -d "$EXTENSION_APP_SOURCE" ]]; then
  printf 'The locked Agency extension source %s is missing from this checkout.\n' "$EXTENSION_APP_SOURCE" >&2
  exit 2
fi

require_command() {
  command -v "$1" >/dev/null 2>&1 || {
    printf 'Required command is missing: %s\n' "$1" >&2
    exit 2
  }
}

for command_name in python3.14 bench git node yarn mariadb redis-server; do
  require_command "$command_name"
done

# Reject unsupported hosts before any Bench creation or host mutation.
python3.14 "$RUNTIME_VALIDATOR" platform

# Read every app ref and SHA from the committed lock; do not duplicate pins in this script.
mapfile -t LOCK_VALUES < <(python3.14 - "$APP_LOCK" "$ENV_LOCK" <<'PY'
import json
import sys

apps = json.load(open(sys.argv[1], encoding="utf-8"))
env = json.load(open(sys.argv[2], encoding="utf-8"))
frappe = apps["bench"]["frappe"]
by_name = {item["name"]: item for item in apps["apps"]}
print(frappe["ref"])
print(frappe["sha"])
print(by_name["erpnext"]["ref"])
print(by_name["erpnext"]["sha"])
print(by_name["crm"]["ref"])
print(by_name["crm"]["sha"])
extension = by_name["finance_platform_staging"]
print(extension["name"])
print(extension["version"])
print(extension["sha256"])
print(env["bench_runtime"]["python"]["version"])
print(env["bench_runtime"]["bench_cli"]["version"])
print(env["services"]["database"]["version"])
print(env["services"]["cache"]["version"])
print(env["node"]["version"])
print(env["javascript_package_manager"]["version"])
PY
)

if [[ "${#LOCK_VALUES[@]}" -ne 15 ]]; then
  printf 'Could not read the complete Agency application/environment lock.\n' >&2
  exit 2
fi
FRAPPE_REF="${LOCK_VALUES[0]}" FRAPPE_SHA="${LOCK_VALUES[1]}"
ERPNEXT_REF="${LOCK_VALUES[2]}" ERPNEXT_SHA="${LOCK_VALUES[3]}"
CRM_REF="${LOCK_VALUES[4]}" CRM_SHA="${LOCK_VALUES[5]}"
EXTENSION_NAME="${LOCK_VALUES[6]}" EXTENSION_VERSION="${LOCK_VALUES[7]}" EXTENSION_SHA256="${LOCK_VALUES[8]}"
PYTHON_VERSION="${LOCK_VALUES[9]}" BENCH_VERSION="${LOCK_VALUES[10]}"
MARIADB_VERSION="${LOCK_VALUES[11]}" REDIS_VERSION="${LOCK_VALUES[12]}"
NODE_VERSION="${LOCK_VALUES[13]}" YARN_VERSION="${LOCK_VALUES[14]}"

assert_version() {
  local actual="$1" expected="$2" label="$3"
  if [[ "$actual" != "$expected" ]]; then
    printf '%s version mismatch: expected %s, found %s\n' "$label" "$expected" "$actual" >&2
    exit 2
  fi
}

assert_version "$(python3.14 --version | awk '{print $2}')" "$PYTHON_VERSION" "Python"
assert_version "$(bench --version | awk '{print $NF}')" "$BENCH_VERSION" "Frappe Bench"
assert_version "$(node --version | sed 's/^v//')" "$NODE_VERSION" "Node.js"
assert_version "$(yarn --version)" "$YARN_VERSION" "Yarn"
if ! mariadb --version | grep -Fq "$MARIADB_VERSION"; then
  printf 'MariaDB client must report version %s.\n' "$MARIADB_VERSION" >&2
  exit 2
fi
: "${FRAPPE_DB_ROOT_PASSWORD:?Set FRAPPE_DB_ROOT_PASSWORD to validate the MariaDB server and create the Site}"
DB_HOST="${FRAPPE_DB_HOST:-127.0.0.1}"
DB_USER="${FRAPPE_DB_ROOT_USERNAME:-root}"
DB_FACTS="$(MYSQL_PWD="$FRAPPE_DB_ROOT_PASSWORD" mariadb --host="$DB_HOST" --user="$DB_USER" --batch --skip-column-names --execute='SELECT VERSION(), @@character_set_server, @@collation_server, @@skip_character_set_client_handshake, @@innodb_snapshot_isolation')"
IFS=$'\t' read -r DB_SERVER_VERSION DB_CHARSET DB_COLLATION DB_SKIP_HANDSHAKE DB_SNAPSHOT_ISOLATION <<<"$DB_FACTS"
MARIADB_VERSION_PATTERN="${MARIADB_VERSION//./\\.}"
if [[ ! "$DB_SERVER_VERSION" =~ ^${MARIADB_VERSION_PATTERN}([.-]|$) || "$DB_CHARSET" != "utf8mb4" || "$DB_COLLATION" != "utf8mb4_unicode_ci" || "$DB_SKIP_HANDSHAKE" != "1" || "$DB_SNAPSHOT_ISOLATION" != "OFF" ]]; then
  printf 'MariaDB server does not match the Agency lock (expected %s, utf8mb4, utf8mb4_unicode_ci, skip_character_set_client_handshake=ON, innodb_snapshot_isolation=OFF).\n' "$MARIADB_VERSION" >&2
  exit 2
fi

BENCH_PATH="$AGENCY_BENCH_PATH"
CREATED_BENCH=0
if [[ ! -e "$BENCH_PATH" ]]; then
  bench init --python python3.14 --frappe-branch "$FRAPPE_REF" "$BENCH_PATH"
  CREATED_BENCH=1
elif [[ ! -d "$BENCH_PATH/apps/frappe" || ! -d "$BENCH_PATH/sites" ]]; then
  printf 'Refusing to use an existing path that is not a complete Frappe Bench: %s\n' "$BENCH_PATH" >&2
  exit 2
fi

verify_app() {
  local app="$1" expected_sha="$2"
  local app_path="$BENCH_PATH/apps/$app"
  if [[ ! -d "$app_path/.git" ]]; then
    printf 'Required app checkout is missing: %s\n' "$app_path" >&2
    exit 2
  fi
  local actual_sha
  actual_sha="$(git -C "$app_path" rev-parse HEAD)"
  if [[ "$actual_sha" != "$expected_sha" ]]; then
    printf 'Refusing mismatched %s checkout: expected %s, found %s\n' "$app" "$expected_sha" "$actual_sha" >&2
    exit 2
  fi
}

# The installed copy must be the locked artifact: same content digest, same version, no silent drift.
verify_extension_app() {
  local app_path="$BENCH_PATH/apps/$EXTENSION_NAME"
  if [[ ! -d "$app_path" ]]; then
    printf 'The Agency extension %s is missing from the Bench apps directory.\n' "$EXTENSION_NAME" >&2
    exit 2
  fi
  python3.14 "$EXTENSION_DIGEST_TOOL" "$app_path" --verify "$EXTENSION_SHA256" || {
    printf 'Refusing the installed %s: its content does not match the locked sha256 %s.\n' "$EXTENSION_NAME" "$EXTENSION_SHA256" >&2
    exit 2
  }
  if ! python3.14 - "$app_path/pyproject.toml" "$EXTENSION_NAME" <<'PY'
import sys
import tomllib

package = tomllib.load(open(sys.argv[1], "rb"))
project = package.get("project", {})
if (
    project.get("name") != sys.argv[2]
    or "version" not in project.get("dynamic", [])
):
    raise SystemExit(
        f"the installed app package does not declare itself as {sys.argv[2]} with a dynamic version"
    )
PY
  then
    printf 'The installed app package under apps/%s is not the locked dynamic-version package.\n' "$EXTENSION_NAME" >&2
    exit 2
  fi
  local installed
  installed="$(python3.14 - "$app_path/$EXTENSION_NAME/__init__.py" <<'PY'
import ast
import sys

for node in ast.parse(open(sys.argv[1], encoding="utf-8").read()).body:
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "__version__" for t in node.targets):
        print(node.value.value)
        break
else:
    raise SystemExit("the installed app declares no __version__")
PY
)"
  if [[ "$installed" != "$EXTENSION_VERSION" ]]; then
    printf 'Refusing %s version mismatch: the lock pins %s, the installed app is %s.\n' "$EXTENSION_NAME" "$EXTENSION_VERSION" "$installed" >&2
    exit 2
  fi
  printf 'PASS %s content matches the locked artifact and its version is %s.\n' "$EXTENSION_NAME" "$installed"
}

# Stage the locked extension as a self-contained git repository so bench can install it.
stage_extension_app() {
  local staged_root="$EXTENSION_STAGE_ROOT"
  local staged_app="$staged_root/$EXTENSION_NAME"
  mkdir -p "$staged_app"
  cp -R "$EXTENSION_APP_SOURCE/." "$staged_app/"
  python3.14 "$EXTENSION_DIGEST_TOOL" "$staged_app" --verify "$EXTENSION_SHA256" || {
    rm -rf "$staged_root"
    printf 'The staged %s does not match the locked sha256 %s; the checkout is not the locked artifact.\n' "$EXTENSION_NAME" "$EXTENSION_SHA256" >&2
    exit 2
  }
  git -C "$staged_app" init --quiet
  git -C "$staged_app" -c user.name="Agency provisioning" -c user.email="agency-provisioning@localhost" \
    add -A
  git -C "$staged_app" -c user.name="Agency provisioning" -c user.email="agency-provisioning@localhost" \
    commit --quiet -m "$EXTENSION_NAME $EXTENSION_VERSION (sha256 $EXTENSION_SHA256) staged from the Agency lock"
  printf '%s\n' "$staged_app"
}

cd "$BENCH_PATH"
if [[ "$CREATED_BENCH" -eq 1 ]]; then
  git -C apps/frappe checkout --detach "$FRAPPE_SHA"
fi
if [[ ! -d apps/erpnext ]]; then
  if [[ "$CREATED_BENCH" -ne 1 ]]; then
    printf 'ERPNext is missing from the existing Bench; refusing to modify it. Create a fresh Agency Bench.\n' >&2
    exit 2
  fi
  bench get-app --branch "$ERPNEXT_REF" https://github.com/frappe/erpnext.git
  git -C apps/erpnext checkout --detach "$ERPNEXT_SHA"
fi
if [[ ! -d apps/crm ]]; then
  if [[ "$CREATED_BENCH" -ne 1 ]]; then
    printf 'CRM is missing from the existing Bench; refusing to modify it. Create a fresh Agency Bench.\n' >&2
    exit 2
  fi
  bench get-app --branch "$CRM_REF" https://github.com/frappe/crm.git
  git -C apps/crm checkout --detach "$CRM_SHA"
fi

# The locked extension is staged outside this repository and outside the Bench, verified against
# the lock's sha256, and only then registered through the supported bench get-app mechanism: a
# self-contained single-commit git repository is the artifact shape bench 5.31.1's get-app can
# clone. An existing Bench is never given the app implicitly - a Bench that does not already hold
# it is refused instead, exactly like ERPNext and CRM.
if [[ ! -d "apps/$EXTENSION_NAME" ]]; then
  if [[ "$CREATED_BENCH" -ne 1 ]]; then
    printf 'The Agency extension %s %s is missing from the existing Bench; refusing to modify the Bench. Create a fresh Agency Bench, or stage and install the locked app by hand with deploy/agency-site/extension_digest.py verified content and rerun.\n' "$EXTENSION_NAME" "$EXTENSION_VERSION" >&2
    exit 2
  fi
  EXTENSION_STAGE_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/agency-extension.XXXXXXXX")"
  STAGED_APP="$(stage_extension_app)"
  bench get-app --skip-assets "$STAGED_APP"
  rm -rf "$EXTENSION_STAGE_ROOT"
fi

verify_app frappe "$FRAPPE_SHA"
verify_app erpnext "$ERPNEXT_SHA"
verify_app crm "$CRM_SHA"
verify_extension_app

# Bench init writes Redis configuration but does not start the Redis processes.
REDIS_SITE_ARGS=()
if [[ -f "$BENCH_PATH/sites/$AGENCY_SITE/site_config.json" ]]; then
  REDIS_SITE_ARGS+=(--site "$AGENCY_SITE")
fi
if ! python3.14 "$RUNTIME_VALIDATOR" redis --bench-path "$BENCH_PATH" \
  --environment-lock "$ENV_LOCK" --expected-version "$REDIS_VERSION" "${REDIS_SITE_ARGS[@]}"; then
  if [[ "$CREATED_BENCH" -eq 1 ]]; then
    printf 'The new Bench is initialized, but its Redis processes are not healthy yet. Start the configured redis_cache and redis_queue services, then rerun with AGENCY_RESUME_BENCH=1.\n' >&2
  else
    printf 'Agency provisioning stopped because the existing Bench Redis runtime did not pass validation. No Site changes were made.\n' >&2
  fi
  exit 3
fi

configure_crm_settings() {
  if [[ "${AGENCY_APPLY_CRM_SETTINGS:-0}" != "1" ]]; then
    printf 'CRM settings were not changed. After completing ERPNext setup, explicitly set AGENCY_APPLY_CRM_SETTINGS=1.\n' >&2
    return 3
  fi
  if [[ -z "${AGENCY_ERPNext_COMPANY:-}" ]]; then
    printf 'The Bench and Site are provisioned, but CRM integration is pending. Complete ERPNext setup, then set AGENCY_APPLY_CRM_SETTINGS=1 and AGENCY_ERPNext_COMPANY.\\n' >&2
    return 3
  fi
  export AGENCY_ERPNext_COMPANY
  bench --site "$AGENCY_SITE" console <<'PY'
import os
import frappe

# Phase A: close ERPNext's native CRM Customer-creation gate, and commit it on its own.
#
# Every native CRM path funnels into erpnext.crm.frappe_crm_api.create_customer, whose first
# statement is validate_frappe_crm_sync(): it throws while CRM Settings
# .enable_frappe_crm_data_synchronization is clear (pinned erpnext@316a03a, before the same-site
# shortcut). The gate must therefore be closed, committed and re-read as exactly zero BEFORE the
# CRM integration below is enabled and committed: on a Site where the gate was enabled, enabling
# the CRM integration first would leave an interval in which the Sales Order hook can create a
# native Customer - the duplicate this deployment exists to prevent.

if not frappe.db.exists("DocType", "CRM Settings"):
    raise RuntimeError(
        "ERPNext's CRM Settings DocType does not exist on this Site; the native "
        "Customer-creation gate cannot be closed. Refusing to enable the CRM integration."
    )
if not frappe.get_meta("CRM Settings").has_field("enable_frappe_crm_data_synchronization"):
    raise RuntimeError(
        "ERPNext's CRM Settings has no enable_frappe_crm_data_synchronization field; the "
        "pinned ERPNext defines it, and a Site without it is refused rather than assumed safe. "
        "Refusing to enable the CRM integration."
    )

erpnext_sync = frappe.get_single("CRM Settings")
erpnext_sync.enable_frappe_crm_data_synchronization = 0
erpnext_sync.save(ignore_permissions=True)
frappe.db.commit()

# Re-read the persisted value from the Site - not the document already held in memory - so the
# verification is the database's answer about what was committed. The persisted value must be
# exactly zero: a value that is missing, unreadable or still enabled aborts the run before the
# CRM integration is touched.
persisted_gate = frappe.db.get_value(
    "CRM Settings", "CRM Settings", "enable_frappe_crm_data_synchronization"
)
if persisted_gate is None or int(persisted_gate) != 0:
    raise RuntimeError(
        "ERPNext's CRM Settings.enable_frappe_crm_data_synchronization is not exactly zero "
        f"(read {persisted_gate!r}) after being written and committed; it is the gate that "
        "stops the CRM's native Sales Order and Quotation paths from creating an ERPNext "
        "Customer of their own. The CRM integration is not enabled on this Site."
    )

# Phase B: only now, with the native gate confirmed closed, enable the CRM integration.

company = os.environ["AGENCY_ERPNext_COMPANY"]
if not frappe.db.exists("Company", company):
    raise RuntimeError(
        f"Agency Company does not exist: {company}. Complete ERPNext's setup wizard first."
    )

settings = frappe.get_single("ERPNext CRM Settings")
settings.erpnext_company = company
settings.enabled = 1
settings.create_customer_on_status_change = 0
settings.is_erpnext_in_different_site = 0
settings.save(ignore_permissions=True)
frappe.db.commit()

# Re-read the persisted settings and abort unless every one of them took.
persisted_settings = frappe.db.get_value(
    "ERPNext CRM Settings",
    "ERPNext CRM Settings",
    ("enabled", "create_customer_on_status_change", "is_erpnext_in_different_site", "erpnext_company"),
    as_dict=True,
)
refused = []
if int(persisted_settings.get("enabled") or 0) != 1:
    refused.append("enabled")
if int(persisted_settings.get("create_customer_on_status_change") or 0) != 0:
    refused.append("create_customer_on_status_change")
if int(persisted_settings.get("is_erpnext_in_different_site") or 0) != 0:
    refused.append("is_erpnext_in_different_site")
if str(persisted_settings.get("erpnext_company") or "") != company:
    refused.append("erpnext_company")
if refused:
    raise RuntimeError(
        "The Site did not keep the CRM integration settings after they were written and "
        f"committed: {', '.join(refused)}. The native gate stays closed; reconcile the ERPNext "
        "CRM Settings by hand before retrying."
    )
PY
}

# The Site-side integration-account allowlist the 0.5.0 claim endpoint authorizes against. The
# account itself is an operator-created record with its own credentials and permissions; this
# step never creates a user, it only registers an existing one and verifies the write took.
configure_integration_allowlist() {
  if [[ -z "${AGENCY_INTEGRATION_USER:-}" ]]; then
    printf 'The Site-side integration-account allowlist was not configured. Create the dedicated integration account on the Site (with CRM Deal read and Customer write permission), then rerun with AGENCY_INTEGRATION_USER set to its username.\n' >&2
    return 3
  fi
  export AGENCY_INTEGRATION_USER
  bench --site "$AGENCY_SITE" console <<'PY'
import os

import frappe

user = os.environ["AGENCY_INTEGRATION_USER"]
if not frappe.db.exists("User", user):
    raise RuntimeError(
        f"the integration account {user} does not exist on this Site. Create it with its own "
        "credentials and grant it CRM Deal read and Customer write permission by hand first; "
        "provisioning never creates or modifies user accounts."
    )
PY
  bench --site "$AGENCY_SITE" set-config finance_platform_staging_integration_users \
    "['$AGENCY_INTEGRATION_USER']" --parse
  bench --site "$AGENCY_SITE" console <<'PY'
import os

import frappe

user = os.environ["AGENCY_INTEGRATION_USER"]
allowlist = frappe.conf.get("finance_platform_staging_integration_users")
if allowlist != [user]:
    raise RuntimeError(
        "the Site-side integration-account allowlist was not persisted as exactly the "
        f"configured account: {allowlist!r}. The origin-claim endpoint refuses callers outside "
        "this allowlist, so it would refuse the integration account itself."
    )
if not frappe.has_permission("Customer", "write", user=user):
    raise RuntimeError(
        f"the integration account {user} cannot write Customer; the origin claim checks the "
        "framework permission against the locked document and would refuse every claim. Grant "
        "the permission by hand and rerun."
    )
if not frappe.has_permission("CRM Deal", "read", user=user):
    raise RuntimeError(
        f"the integration account {user} cannot read CRM Deal; the origin claim verifies the "
        "named Deal exists and is readable by the caller, and would refuse every claim. Grant "
        "the permission by hand and rerun."
    )
print(f"PASS integration allowlist configured and verified for {user}")
PY
}

SITE_CONFIG="$BENCH_PATH/sites/$AGENCY_SITE/site_config.json"
if [[ -e "$SITE_CONFIG" ]]; then
  printf 'Agency Site already exists. No app installation or migration will be attempted on this path.\n'
  APP_LIST="$(bench --site "$AGENCY_SITE" list-apps)"
  for required_app in frappe erpnext crm "$EXTENSION_NAME"; do
    if ! grep -Eq "^$required_app([[:space:]]|$)" <<<"$APP_LIST"; then
      printf 'Existing Agency Site is missing required app %s; refusing to mutate it. Install the locked app release by hand (deploy/agency-site/apps.lock.json pins its version and sha256) or reprovision a fresh Agency Site.\n' "$required_app" >&2
      exit 2
    fi
  done
  if [[ "${AGENCY_APPLY_CRM_SETTINGS:-0}" == "1" ]]; then
    configure_crm_settings
    printf 'CRM settings applied to the existing Agency Site by explicit request.\n'
  else
    printf 'Apps are present, but CRM settings are not yet confirmed. Set AGENCY_APPLY_CRM_SETTINGS=1 and AGENCY_ERPNext_COMPANY after completing ERPNext setup.\n' >&2
    exit 3
  fi
  if [[ -n "${AGENCY_INTEGRATION_USER:-}" ]]; then
    configure_integration_allowlist
    printf 'Site-side integration-account allowlist applied to the existing Agency Site by explicit request.\n'
  else
    printf 'The integration-account allowlist remains pending: create the integration account, then rerun with AGENCY_INTEGRATION_USER set.\n' >&2
  fi
  exit 0
fi

if [[ -e "$BENCH_PATH/sites/$AGENCY_SITE" ]]; then
  printf 'A partial Site directory exists without site_config.json. Refusing to overwrite or repair it automatically.\n' >&2
  exit 2
fi
if [[ "$CREATED_BENCH" -ne 1 && "${AGENCY_RESUME_BENCH:-0}" != "1" ]]; then
  printf 'Refusing to modify an existing Bench. Set AGENCY_RESUME_BENCH=1 only after reviewing its state and starting its configured Redis services.\n' >&2
  exit 2
fi
: "${FRAPPE_ADMIN_PASSWORD:?Set FRAPPE_ADMIN_PASSWORD for first-time Site creation}"

# Dependencies are resolved only after all the immutable locked apps have been verified, the
# extension included.
bench setup requirements
for app in frappe erpnext crm; do
  (cd "apps/$app" && yarn install --frozen-lockfile)
done
bench build

# The credentials are supplied through the caller's environment and are never written to this repo.
bench set-config -g db_host "$DB_HOST"
bench new-site "$AGENCY_SITE" \
  --db-root-username "$DB_USER" \
  --db-root-password "$FRAPPE_DB_ROOT_PASSWORD" \
  --admin-password "$FRAPPE_ADMIN_PASSWORD"
# Install order: ERPNext and CRM first, the extension after both, one migration at the end.
bench --site "$AGENCY_SITE" install-app erpnext
bench --site "$AGENCY_SITE" install-app crm
bench --site "$AGENCY_SITE" install-app "$EXTENSION_NAME"
bench --site "$AGENCY_SITE" migrate

# The Site must hold the locked extension before any CRM settings are applied: the platform refuses
# to establish a Customer origin without this endpoint, so a Site that lost it is not an Agency Site
# the platform can provision customers on. Read-only checks; the endpoint is never called here.
export AGENCY_EXTENSION_NAME="$EXTENSION_NAME" AGENCY_EXTENSION_VERSION="$EXTENSION_VERSION"
bench --site "$AGENCY_SITE" console <<'PY'
import importlib
import importlib.metadata
import os

import frappe

app = os.environ["AGENCY_EXTENSION_NAME"]
expected_version = os.environ["AGENCY_EXTENSION_VERSION"]
if app not in frappe.get_installed_apps():
    raise RuntimeError(f"{app} is not an installed app on this Site")
importlib.import_module(app)
importlib.import_module(f"{app}.customer_origin")
importlib.import_module(f"{app}.company_update")
importlib.import_module(f"{app}.agency_reads")
importlib.import_module(f"{app}.api")
if frappe.get_attr(f"{app}.__version__") != expected_version:
    raise RuntimeError(
        f"the installed {app} is {frappe.get_attr(f'{app}.__version__')}, not the locked "
        f"version {expected_version}"
    )
try:
    distribution = importlib.metadata.version(app)
except importlib.metadata.PackageNotFoundError as exc:
    raise RuntimeError(
        f"{app} is not installed into this Site's Python environment; the endpoint cannot exist "
        f"there: {exc}"
    )
if distribution != expected_version:
    raise RuntimeError(
        f"the installed {app} distribution is {distribution}, not the locked version "
        f"{expected_version}"
    )
claim = frappe.get_attr(f"{app}.customer_origin.claim_origin")
if not callable(claim):
    raise RuntimeError(f"{app}.customer_origin.claim_origin is not callable on this Site")
print(f"PASS {app} {expected_version} installed with the origin-claim endpoint present")
PY

# ERPNext's setup wizard must create the real Agency Company before CRM integration is enabled.
# The script never invents or creates a Company. CRM settings remain pending until explicit opt-in.
if [[ "${AGENCY_APPLY_CRM_SETTINGS:-0}" == "1" ]]; then
  configure_crm_settings
  printf 'CRM integration settings applied to the new Agency Site by explicit request.\n'
else
  printf 'Agency Site and apps were provisioned. CRM integration settings remain pending until ERPNext setup creates the Company and AGENCY_APPLY_CRM_SETTINGS=1 is explicitly set.\n'
fi

# The Site-side integration-account allowlist can only be configured once the account exists: a
# brand-new Site has no integration account yet, so this step is expected to be completed on the
# follow-up run (the existing-Site path above) after the operator creates the account.
if [[ -n "${AGENCY_INTEGRATION_USER:-}" ]]; then
  configure_integration_allowlist
  printf 'Site-side integration-account allowlist applied to the new Agency Site by explicit request.\n'
else
  printf 'The integration-account allowlist remains pending: create the integration account with its CRM Deal read and Customer write permissions, then rerun with AGENCY_INTEGRATION_USER set to configure the Site-side allowlist.\n'
fi

printf 'Agency Bench and Site provisioning commands completed. Run validate.sh against this Site before accepting it.\n'
