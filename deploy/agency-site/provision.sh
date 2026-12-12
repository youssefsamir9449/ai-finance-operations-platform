#!/usr/bin/env bash
# Provision the one Agency Bench/Site from the repository's immutable app lock.
# This script never provisions or changes a customer Site.
set -Eeuo pipefail
set +x

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd -P)"
APP_LOCK="$SCRIPT_DIR/apps.lock.json"
ENV_LOCK="$SCRIPT_DIR/environment.lock.json"

: "${AGENCY_BENCH_PATH:?Set AGENCY_BENCH_PATH to an absolute path outside this repository}"
: "${AGENCY_SITE:?Set AGENCY_SITE to the new Agency Site hostname}"
: "${AGENCY_ERPNext_COMPANY:?Set AGENCY_ERPNext_COMPANY to an existing Company on the Agency Site}"

if [[ "$AGENCY_BENCH_PATH" != /* || "$AGENCY_BENCH_PATH" == "$REPO_ROOT"/* ]]; then
  printf 'AGENCY_BENCH_PATH must be absolute and outside the platform repository.\n' >&2
  exit 2
fi
if [[ ! "$AGENCY_SITE" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$ ]]; then
  printf 'AGENCY_SITE must be a valid hostname without a scheme or path.\n' >&2
  exit 2
fi
if [[ ! -f "$APP_LOCK" || ! -f "$ENV_LOCK" ]]; then
  printf 'Agency lock files are missing.\n' >&2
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
print(env["bench_runtime"]["python"]["version"])
print(env["bench_runtime"]["bench_cli"]["version"])
print(env["services"]["database"]["version"])
print(env["cache"]["version"] if "cache" in env else env["services"]["cache"]["version"])
print(env["node"]["version"])
print(env["javascript_package_manager"]["version"])
PY
)

if [[ "${#LOCK_VALUES[@]}" -ne 12 ]]; then
  printf 'Could not read the complete Agency application/environment lock.\n' >&2
  exit 2
fi
FRAPPE_REF="${LOCK_VALUES[0]}" FRAPPE_SHA="${LOCK_VALUES[1]}"
ERPNEXT_REF="${LOCK_VALUES[2]}" ERPNEXT_SHA="${LOCK_VALUES[3]}"
CRM_REF="${LOCK_VALUES[4]}" CRM_SHA="${LOCK_VALUES[5]}"
PYTHON_VERSION="${LOCK_VALUES[6]}" BENCH_VERSION="${LOCK_VALUES[7]}"
MARIADB_VERSION="${LOCK_VALUES[8]}" REDIS_VERSION="${LOCK_VALUES[9]}"
NODE_VERSION="${LOCK_VALUES[10]}" YARN_VERSION="${LOCK_VALUES[11]}"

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
if ! redis-server --version | grep -Fq "v=$REDIS_VERSION"; then
  printf 'Redis server must report version %s.\n' "$REDIS_VERSION" >&2
  exit 2
fi

: "${FRAPPE_DB_ROOT_PASSWORD:?Set FRAPPE_DB_ROOT_PASSWORD to validate the MariaDB server and create the Site}"
DB_HOST="${FRAPPE_DB_HOST:-127.0.0.1}"
DB_USER="${FRAPPE_DB_ROOT_USERNAME:-root}"
DB_FACTS="$(MYSQL_PWD="$FRAPPE_DB_ROOT_PASSWORD" mariadb --host="$DB_HOST" --user="$DB_USER" --batch --skip-column-names --execute='SELECT VERSION(), @@character_set_server, @@collation_server, @@innodb_snapshot_isolation')"
IFS=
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

verify_app frappe "$FRAPPE_SHA"
verify_app erpnext "$ERPNEXT_SHA"
verify_app crm "$CRM_SHA"

SITE_CONFIG="$BENCH_PATH/sites/$AGENCY_SITE/site_config.json"
if [[ -e "$SITE_CONFIG" ]]; then
  printf 'Agency Site already exists. This run will validate it read-only; it will not install apps, migrate, or rewrite settings.\n'
  APP_LIST="$(bench --site "$AGENCY_SITE" list-apps)"
  for required_app in frappe erpnext crm; do
    if ! grep -Eq "^$required_app([[:space:]]|$)" <<<"$APP_LIST"; then
      printf 'Existing Agency Site is missing required app %s; refusing to mutate it.\n' "$required_app" >&2
      exit 2
    fi
  done
  printf 'Existing Agency Site apps are present. Run the separate smoke validation after starting the Bench.\n'
  exit 0
fi

if [[ -e "$BENCH_PATH/sites/$AGENCY_SITE" ]]; then
  printf 'A partial Site directory exists without site_config.json. Refusing to overwrite or repair it automatically.\n' >&2
  exit 2
fi
: "${FRAPPE_ADMIN_PASSWORD:?Set FRAPPE_ADMIN_PASSWORD for first-time Site creation}"

# Dependencies are resolved only after all three immutable app commits have been verified.
bench setup requirements
for app in frappe erpnext crm; do
  (cd "apps/$app" && yarn install --frozen-lockfile)
done
bench build

# The credentials are supplied through the caller's environment and are never written to this repo.
bench new-site "$AGENCY_SITE" \
  --db-root-username "$DB_USER" \
  --db-root-password "$FRAPPE_DB_ROOT_PASSWORD" \
  --admin-password "$FRAPPE_ADMIN_PASSWORD"
bench --site "$AGENCY_SITE" install-app erpnext
bench --site "$AGENCY_SITE" install-app crm
bench --site "$AGENCY_SITE" migrate

# These are the upstream ERPNext CRM Settings fields at the pinned CRM commit. Saving the
# Single DocType runs CRM's own validation/setup hooks; no upstream source or hooks are changed.
export AGENCY_ERPNext_COMPANY
bench --site "$AGENCY_SITE" console <<'PY'
import os
import frappe

company = os.environ["AGENCY_ERPNext_COMPANY"]
if not frappe.db.exists("Company", company):
    raise RuntimeError(f"Agency Company does not exist: {company}")

settings = frappe.get_single("ERPNext CRM Settings")
settings.erpnext_company = company
settings.enabled = 1
settings.create_customer_on_status_change = 0
settings.is_erpnext_in_different_site = 0
settings.save(ignore_permissions=True)
frappe.db.commit()
PY

printf 'Agency Bench and Site provisioning commands completed. Run validate.sh against this Site before accepting it.\n'
\t' read -r DB_SERVER_VERSION DB_CHARSET DB_COLLATION DB_SNAPSHOT_ISOLATION <<<"$DB_FACTS"
if [[ "$DB_SERVER_VERSION" != "$MARIADB_VERSION"* || "$DB_CHARSET" != "utf8mb4" || "$DB_COLLATION" != "utf8mb4_unicode_ci" || "$DB_SNAPSHOT_ISOLATION" != "OFF" ]]; then
  printf 'MariaDB server does not match the Agency lock (expected %s, utf8mb4, utf8mb4_unicode_ci, innodb_snapshot_isolation=OFF).\n' "$MARIADB_VERSION" >&2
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

cd "$BENCH_PATH"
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

verify_app frappe "$FRAPPE_SHA"
verify_app erpnext "$ERPNEXT_SHA"
verify_app crm "$CRM_SHA"

SITE_CONFIG="$BENCH_PATH/sites/$AGENCY_SITE/site_config.json"
if [[ -e "$SITE_CONFIG" ]]; then
  printf 'Agency Site already exists. This run will validate it read-only; it will not install apps, migrate, or rewrite settings.\n'
  APP_LIST="$(bench --site "$AGENCY_SITE" list-apps)"
  for required_app in frappe erpnext crm; do
    if ! grep -Eq "^$required_app([[:space:]]|$)" <<<"$APP_LIST"; then
      printf 'Existing Agency Site is missing required app %s; refusing to mutate it.\n' "$required_app" >&2
      exit 2
    fi
  done
  printf 'Existing Agency Site apps are present. Run the separate smoke validation after starting the Bench.\n'
  exit 0
fi

if [[ -e "$BENCH_PATH/sites/$AGENCY_SITE" ]]; then
  printf 'A partial Site directory exists without site_config.json. Refusing to overwrite or repair it automatically.\n' >&2
  exit 2
fi
: "${FRAPPE_DB_ROOT_PASSWORD:?Set FRAPPE_DB_ROOT_PASSWORD for first-time Site creation}"
: "${FRAPPE_ADMIN_PASSWORD:?Set FRAPPE_ADMIN_PASSWORD for first-time Site creation}"

# Dependencies are resolved only after all three immutable app commits have been verified.
bench setup requirements
for app in frappe erpnext crm; do
  (cd "apps/$app" && yarn install --frozen-lockfile)
done
bench build

# The credentials are supplied through the caller's environment and are never written to this repo.
bench new-site "$AGENCY_SITE" \
  --db-root-username "${FRAPPE_DB_ROOT_USERNAME:-root}" \
  --db-root-password "$FRAPPE_DB_ROOT_PASSWORD" \
  --admin-password "$FRAPPE_ADMIN_PASSWORD"
bench --site "$AGENCY_SITE" install-app erpnext
bench --site "$AGENCY_SITE" install-app crm
bench --site "$AGENCY_SITE" migrate

# These are the upstream ERPNext CRM Settings fields at the pinned CRM commit. Saving the
# Single DocType runs CRM's own validation/setup hooks; no upstream source or hooks are changed.
export AGENCY_ERPNext_COMPANY
bench --site "$AGENCY_SITE" console <<'PY'
import os
import frappe

company = os.environ["AGENCY_ERPNext_COMPANY"]
if not frappe.db.exists("Company", company):
    raise RuntimeError(f"Agency Company does not exist: {company}")

settings = frappe.get_single("ERPNext CRM Settings")
settings.erpnext_company = company
settings.enabled = 1
settings.create_customer_on_status_change = 0
settings.is_erpnext_in_different_site = 0
settings.save(ignore_permissions=True)
frappe.db.commit()
PY

printf 'Agency Bench and Site provisioning commands completed. Run validate.sh against this Site before accepting it.\n'
