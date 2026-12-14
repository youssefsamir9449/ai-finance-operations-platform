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

# Stage 2+3 of activation: ERPNext's initial setup completed and the Agency Company verified.
#
# The supported ERPNext 16 setup path, traced from the pinned sources, is the framework's own Setup
# Wizard completion - `frappe.desk.page.setup_wizard.setup_wizard.setup_complete`, the same
# function the browser wizard submits to. ERPNext registers its wizard stages (the Company, the
# fiscal year, the fixtures) through its `setup_wizard_stages` hook, and the completion marker the
# framework itself trusts is `frappe.is_setup_complete()`, read from the Installed Application
# records. Nothing here writes an ERPNext table directly: the wizard's own stage functions create
# the Company and the fiscal year through the document lifecycle.
#
# Every business value comes from explicit operator input through the environment - company name,
# abbreviation, country, currency, chart of accounts, fiscal year start and end, timezone and
# language. None is invented, defaulted or guessed. The stage is a no-op-with-verification on a
# Site whose setup is already complete and whose Company matches; it refuses (rather than
# "repairing") a Site whose setup is incomplete while a Company already exists, because running
# the wizard there could create a second Company, and it refuses a completed Site whose Company
# disagrees with the explicit configuration, because an existing Company's accounting settings are
# never overwritten by activation.
complete_agency_setup() {
  if [[ -z "${AGENCY_ERPNext_COMPANY:-}" ]]; then
    printf 'STAGE 2 ERPNext initial setup is pending: the Site is created with its apps, but the ERPNext setup wizard has not been completed. Set AGENCY_ERPNext_COMPANY and the approved Company configuration (AGENCY_COMPANY_ABBR, AGENCY_COMPANY_COUNTRY, AGENCY_COMPANY_CURRENCY, AGENCY_CHART_OF_ACCOUNTS, AGENCY_FY_START_DATE, AGENCY_FY_END_DATE, AGENCY_TIMEZONE, AGENCY_LANGUAGE), or complete the wizard by hand and rerun with AGENCY_ERPNext_COMPANY alone to verify it.\n' >&2
    return 3
  fi
  export AGENCY_ERPNext_COMPANY AGENCY_COMPANY_ABBR AGENCY_COMPANY_COUNTRY \
    AGENCY_COMPANY_CURRENCY AGENCY_CHART_OF_ACCOUNTS AGENCY_FY_START_DATE \
    AGENCY_FY_END_DATE AGENCY_TIMEZONE AGENCY_LANGUAGE
  bench --site "$AGENCY_SITE" console <<'PY'
import os
import re
import sys
from datetime import date

import frappe

company = os.environ["AGENCY_ERPNext_COMPANY"].strip()
if not company:
    raise RuntimeError("the Agency Company name is required")

def _optional(name):
    value = os.environ.get(name, "").strip()
    return value or None

abbr = _optional("AGENCY_COMPANY_ABBR")
country = _optional("AGENCY_COMPANY_COUNTRY")
currency = _optional("AGENCY_COMPANY_CURRENCY")
chart = _optional("AGENCY_CHART_OF_ACCOUNTS")
fy_start = _optional("AGENCY_FY_START_DATE")
fy_end = _optional("AGENCY_FY_END_DATE")
timezone = _optional("AGENCY_TIMEZONE")
language = _optional("AGENCY_LANGUAGE")

# Validate every explicitly supplied value against the same records/options the pinned Setup Wizard
# exposes. Its language lookup returns None for an unknown name, but update_system_settings then
# persists "en"; reject that fallback before the wizard can run.
if country and not frappe.db.exists("Country", country):
    raise RuntimeError(f"the requested country {country!r} is not a persisted Country record")
if currency and not frappe.db.exists("Currency", currency):
    raise RuntimeError(f"the requested currency {currency!r} is not a persisted Currency record")
if timezone:
    supported_timezones = frappe.get_attr(
        "frappe.utils.momentjs.get_all_timezones"
    )()
    if timezone not in supported_timezones:
        raise RuntimeError(
            f"the requested timezone {timezone!r} is not in the pinned Frappe Setup Wizard options"
        )
if chart:
    chart_resolver = frappe.get_attr(
        "erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts.get_chart"
    )
    resolved_chart = chart_resolver(chart)
    if not isinstance(resolved_chart, dict) or not resolved_chart:
        raise RuntimeError(
            f"the requested chart template {chart!r} cannot be resolved by the pinned ERPNext "
            "chart resolver; the Setup Wizard will not be invoked"
        )
expected_language_code = None
if language:
    language_row = frappe.db.get_value(
        "Language",
        {"language_name": language, "enabled": 1},
        ["language_code", "enabled"],
        as_dict=True,
    )
    if (
        not isinstance(language_row, dict)
        or int(language_row.get("enabled") or 0) != 1
        or not str(language_row.get("language_code") or "").strip()
    ):
        raise RuntimeError(
            f"the requested language {language!r} is not an enabled, code-mapped Language record; "
            "the Setup Wizard's English fallback is refused"
        )
    expected_language_code = str(language_row["language_code"])

for label, value in (("fy_start_date", fy_start), ("fy_end_date", fy_end)):
    if value is not None:
        try:
            parsed_date = date.fromisoformat(value)
        except ValueError:
            raise RuntimeError(
                f"{label} must be a real calendar date in YYYY-MM-DD format"
            ) from None
        if parsed_date.isoformat() != value:
            raise RuntimeError(f"{label} must be an explicit YYYY-MM-DD date, not {value!r}")

setup_complete = bool(frappe.is_setup_complete())
companies = [str(row.get("name")) for row in frappe.get_all("Company", fields=["name"])]
if companies and len(companies) > 1:
    raise RuntimeError(
        f"this Site already holds more than one Company ({companies}); an activation never "
        "chooses between them. Reconcile the Site by hand before rerunning."
    )

def _verify_setup(expect_setup_complete):
    # What could not be checked, because the operator supplied no expected value for it: the
    # PASS answer names it instead of claiming a verification that was never made.
    unverified = []
    if company not in companies:
        raise RuntimeError(
            f"the configured Agency Company {company!r} does not exist on this Site"
            + (f" (found {companies})" if companies else "")
        )
    row = frappe.db.get_value(
        "Company",
        company,
        ("abbr", "default_currency", "country", "chart_of_accounts"),
        as_dict=True,
    ) or {}
    mismatched = []
    if abbr and str(row.get("abbr") or "") != abbr:
        mismatched.append("abbr")
    if currency and str(row.get("default_currency") or "") != currency:
        mismatched.append("default_currency")
    if country and str(row.get("country") or "") != country:
        mismatched.append("country")
    if chart and str(row.get("chart_of_accounts") or "") != chart:
        mismatched.append("chart_of_accounts")
    if mismatched:
        raise RuntimeError(
            f"the existing Agency Company {company!r} disagrees with the explicit "
            f"configuration on {', '.join(mismatched)}; activation never overwrites an "
            "existing Company's accounting settings. Reconcile the Company or the "
            "configuration and rerun."
        )
    if not abbr:
        unverified.append("company abbreviation")
    if not country:
        unverified.append("country")
    if not currency:
        unverified.append("company currency")
    if not chart:
        unverified.append("chart of accounts")

    # The fiscal year: the wizard's own company stage creates it with exactly the requested
    # start and end dates (erpnext@316a03a install_company), so the verification insists on
    # exactly those dates on an enabled record. A fiscal year that merely covers the requested
    # start date proves nothing about the accounting period the Site actually runs, and a
    # conflicting or ambiguous set of fiscal years is reconciled by the operator, not chosen
    # between by activation.
    fy_filters = {"is_disabled": 0}
    if fy_start:
        fy_filters["year_start_date"] = fy_start
    if fy_end:
        fy_filters["year_end_date"] = fy_end
    fiscal_years = frappe.get_all("Fiscal Year", filters=fy_filters, fields=["name"])
    if len(fiscal_years) > 1 and fy_start and fy_end:
        raise RuntimeError(
            f"more than one enabled Fiscal Year matches the configured period "
            f"({fy_start} to {fy_end}): {sorted(str(r.get('name')) for r in fiscal_years)}. "
            "An ambiguous accounting period is reconciled by hand, never chosen between."
        )
    if not fiscal_years:
        if fy_start or fy_end:
            raise RuntimeError(
                f"no enabled Fiscal Year on this Site holds the exact configured period "
                f"({fy_start or '...'} to {fy_end or '...'}), so the Site's accounting period is "
                "not the configured one. A fiscal year that merely covers the start date is not "
                "the configured accounting period."
            )
        raise RuntimeError(
            "the Site has no enabled fiscal year, so ERPNext's setup cannot be complete"
        )
    if not (fy_start and fy_end):
        unverified.append("fiscal year dates")

    # Reconstruct the exact selected template using the pinned ERPNext read-only get_chart()
    # resolver. The Company controller uses this same tree in create_charts(); only its insert
    # side-effects are omitted here. identify_is_group() and add_suffix_if_duplicate() are also
    # the framework's own helpers, so account groups and duplicate names follow ERPNext semantics.
    selected_chart = str(row.get("chart_of_accounts") or "")
    if not selected_chart:
        raise RuntimeError(
            "the Company has no persisted chart_of_accounts template; its Account hierarchy "
            "cannot be verified against an accounting template"
        )
    chart_module = "erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts"
    get_chart = frappe.get_attr(chart_module + ".get_chart")
    identify_is_group = frappe.get_attr(chart_module + ".identify_is_group")
    get_chart_metadata_fields = frappe.get_attr(chart_module + ".get_chart_metadata_fields")
    add_suffix_if_duplicate = frappe.get_attr(chart_module + ".add_suffix_if_duplicate")
    template_tree = get_chart(selected_chart)
    if not isinstance(template_tree, dict) or not template_tree:
        raise RuntimeError(
            f"the persisted chart template {selected_chart!r} cannot be resolved by the pinned "
            "ERPNext chart resolver; no fallback chart is assumed"
        )
    metadata_fields = set(get_chart_metadata_fields())
    company_currency = str(row.get("default_currency") or "")
    if not company_currency:
        raise RuntimeError("the Company has no persisted default currency for its generated Accounts")
    expected_accounts = {}
    used_template_names = []

    def _normal_text(value):
        if value in (None, ""):
            return None
        return str(value).strip() or None

    def _account_key(account_number, account_name):
        return (_normal_text(account_number), str(account_name).strip())

    def _collect_template_accounts(children, parent_key=None, inherited_root_type=None, root=False):
        for template_name, child in children.items():
            if template_name in metadata_fields:
                continue
            if not isinstance(child, dict):
                raise RuntimeError(
                    f"the persisted ERPNext chart template {selected_chart!r} contains a malformed "
                    "account node"
                )
            root_type = child.get("root_type") if root else inherited_root_type
            if not root_type:
                raise RuntimeError(
                    f"the persisted ERPNext chart template {selected_chart!r} has an account "
                    "without an inherited root type"
                )
            account_number = str(child.get("account_number") or "").strip()
            expected_name, normalized_name = add_suffix_if_duplicate(
                template_name, account_number, used_template_names
            )
            used_template_names.append(normalized_name)
            key = _account_key(account_number, expected_name)
            if key in expected_accounts:
                raise RuntimeError(
                    f"the persisted ERPNext chart template {selected_chart!r} resolves to "
                    "duplicate normalized Account identities"
                )
            expected_accounts[key] = {
                "parent": parent_key,
                "root_type": str(root_type),
                "report_type": (
                    "Balance Sheet"
                    if root_type in ("Asset", "Liability", "Equity")
                    else "Profit and Loss"
                ),
                "account_type": _normal_text(child.get("account_type")),
                "account_category": _normal_text(child.get("account_category")),
                "is_group": int(bool(identify_is_group(child))),
                "account_number": _normal_text(account_number),
                "tax_rate": _normal_text(child.get("tax_rate")),
                # create_charts() uses the Company's default currency for non-custom templates.
                "account_currency": company_currency,
            }
            _collect_template_accounts(child, key, root_type)

    _collect_template_accounts(template_tree, root=True)
    account_fields = [
        "name",
        "account_name",
        "parent_account",
        "root_type",
        "report_type",
        "account_type",
        "account_category",
        "is_group",
        "account_number",
        "tax_rate",
        "account_currency",
    ]
    persisted_accounts = frappe.get_all(
        "Account", filters={"company": company}, fields=account_fields
    )
    persisted_by_link_name = {}
    for account in persisted_accounts:
        link_name = str(account.get("name") or "")
        account_key = _account_key(account.get("account_number"), account.get("account_name"))
        if not link_name or link_name in persisted_by_link_name:
            raise RuntimeError("the persisted Account records contain a missing or duplicate link name")
        persisted_by_link_name[link_name] = (account_key, account)

    actual_accounts = {}
    for link_name, (account_key, account) in persisted_by_link_name.items():
        if account_key in actual_accounts:
            raise RuntimeError(
                "the persisted Account records contain duplicate account-number/name identities"
            )
        parent_link = _normal_text(account.get("parent_account"))
        if parent_link:
            parent_record = persisted_by_link_name.get(parent_link)
            parent_key = parent_record[0] if parent_record else ("<missing-parent>", parent_link)
        else:
            parent_key = None
        actual_accounts[account_key] = {
            "parent": parent_key,
            "root_type": _normal_text(account.get("root_type")),
            "report_type": _normal_text(account.get("report_type")),
            "account_type": _normal_text(account.get("account_type")),
            "account_category": _normal_text(account.get("account_category")),
            "is_group": int(account.get("is_group") or 0),
            "account_number": _normal_text(account.get("account_number")),
            "tax_rate": _normal_text(account.get("tax_rate")),
            "account_currency": _normal_text(account.get("account_currency")),
        }

    missing_accounts = sorted(set(expected_accounts) - set(actual_accounts))
    unexpected_accounts = sorted(set(actual_accounts) - set(expected_accounts))
    changed_accounts = []
    for account_key in sorted(set(expected_accounts) & set(actual_accounts)):
        expected_facts = expected_accounts[account_key]
        actual_facts = actual_accounts[account_key]
        different = sorted(
            field for field in expected_facts
            if expected_facts[field] != actual_facts[field]
        )
        if different:
            changed_accounts.append(
                f"{account_key[1]} ({', '.join(different)})"
            )
    if missing_accounts or unexpected_accounts or changed_accounts:
        def _names(keys):
            return [f"{number + ' - ' if number else ''}{name}" for number, name in keys[:8]]

        raise RuntimeError(
            f"the Company's persisted Account tree does not match the exact ERPNext template "
            f"{selected_chart!r}; missing accounts: {_names(missing_accounts) or 'none'}; "
            f"unexpected accounts: {_names(unexpected_accounts) or 'none'}; accounts with "
            f"incorrect hierarchy or attributes: {changed_accounts[:8] or 'none'}. The check is "
            "read-only; reconcile the Account tree by hand rather than regenerating it."
        )

    # The timezone and language the wizard was asked to carry are persisted by the wizard's own
    # region stage into the System Settings (frappe@314dec4 update_system_settings), so the
    # comparison is against those persisted values - frappe.is_setup_complete() says the wizard
    # ran, never which values it left behind.
    if timezone:
        persisted_timezone = frappe.db.get_single_value("System Settings", "time_zone")
        if str(persisted_timezone or "") != timezone:
            raise RuntimeError(
                f"the Site's persisted system time zone is {persisted_timezone!r}, not the "
                f"configured {timezone!r}; activation never overwrites the Site's system "
                "settings. Reconcile the Site or the configuration and rerun."
            )
    else:
        unverified.append("timezone")
    if language:
        persisted_language = frappe.db.get_single_value("System Settings", "language")
        if str(persisted_language or "") != expected_language_code:
            raise RuntimeError(
                f"the Site's persisted system language is {persisted_language!r}, not the "
                f"configured {language!r} ({expected_language_code!r}); activation never "
                "overwrites the Site's system settings. Reconcile the Site or configuration."
            )
    else:
        unverified.append("language")

    if expect_setup_complete and not frappe.is_setup_complete():
        raise RuntimeError("the Site reports its setup as incomplete after the wizard ran")
    return unverified

if setup_complete:
    unverified = _verify_setup(True)
    if unverified:
        print(
            f"PARTIAL ERPNext setup prerequisites exist and the Agency Company {company!r} "
            "was inspected, but full configuration verification is incomplete. Unverified "
            f"expected values: {', '.join(sorted(set(unverified)))}. Supply all matching "
            "Company, Chart of Accounts, Fiscal Year, timezone and language values before "
            "downstream activation stages can run."
        )
        raise SystemExit(3)
    else:
        print(
            f"PASS ERPNext initial setup is complete and the Agency Company {company!r} is "
            "verified with the complete wizard configuration: Company fields, fiscal year "
            "period, chart of accounts structure, system time zone and system language."
        )
elif companies:
    raise RuntimeError(
        f"ERPNext's setup wizard is incomplete while the Company {companies[0]!r} already "
        "exists. Activation refuses to run the wizard now because its company stage does not "
        "check for an existing Company and could create a second one. Complete the wizard by "
        "hand through the desk, or reconcile the Site, then rerun to verify the Company."
    )
else:
    required = {
        "AGENCY_COMPANY_ABBR": abbr,
        "AGENCY_COMPANY_COUNTRY": country,
        "AGENCY_COMPANY_CURRENCY": currency,
        "AGENCY_CHART_OF_ACCOUNTS": chart,
        "AGENCY_FY_START_DATE": fy_start,
        "AGENCY_FY_END_DATE": fy_end,
        "AGENCY_TIMEZONE": timezone,
        "AGENCY_LANGUAGE": language,
    }
    missing = sorted(name for name, value in required.items() if value is None)
    if missing:
        raise RuntimeError(
            "completing ERPNext's setup wizard requires explicit operator input for every "
            f"business value; missing: {', '.join(missing)}. No default is invented."
        )
    complete_wizard = frappe.get_attr(
        "frappe.desk.page.setup_wizard.setup_wizard.setup_complete"
    )
    result = complete_wizard(
        {
            "language": language,
            "country": country,
            "timezone": timezone,
            "currency": currency,
            "company_name": company,
            "company_abbr": abbr,
            "chart_of_accounts": chart,
            "fy_start_date": fy_start,
            "fy_end_date": fy_end,
        }
    )
    frappe.db.commit()
    if not isinstance(result, dict) or result.get("status") != "ok":
        raise RuntimeError(
            f"ERPNext's setup wizard did not report success: {result!r}"
        )
    companies = [str(row.get("name")) for row in frappe.get_all("Company", fields=["name"])]
    unverified = _verify_setup(True)
    if unverified:
        raise RuntimeError(
            "the wizard reported success but left values the verification cannot re-read: "
            f"{', '.join(sorted(set(unverified)))}. The activation is not reported as verified."
        )
    print(
        f"PASS ERPNext's setup wizard completed through the framework's own completion API and "
        f"the Agency Company {company!r} is verified with the complete wizard configuration: "
        "Company fields, fiscal year period, chart of accounts structure, system time zone and "
        "system language."
    )
PY
}

# Stage 6 of activation: the dedicated integration account, created once with narrow permissions.
#
# The account is an enabled Frappe Desk/System User the platform authenticates as. It is never
# Administrator, Guest or a human administrator, never a deployment principal, and never an
# upstream broad role: it holds one dedicated custom role whose DocType permissions are exactly
# the ones the Agency workflow needs. The permissions are added through the framework's own
# `frappe.permissions.add_permission`, which writes a Custom DocPerm for that role alone and never
# alters any upstream standard role.
#
# An existing account is never silently taken over: adoption requires the explicit
# AGENCY_ADOPT_INTEGRATION_USER=1, and only a role-free account may be adopted. Effective roles
# contributed by assignments or Role Profiles are checked before adoption; unrelated or privileged
# identities are refused untouched rather than having their access silently stripped.
configure_integration_user() {
  if [[ -z "${AGENCY_INTEGRATION_USER:-}" ]]; then
    printf 'STAGE 6 the dedicated integration account is pending: set AGENCY_INTEGRATION_USER (its email) and AGENCY_INTEGRATION_USER_FIRST_NAME, then rerun.\n' >&2
    return 3
  fi
  export AGENCY_INTEGRATION_USER AGENCY_INTEGRATION_USER_FIRST_NAME AGENCY_ADOPT_INTEGRATION_USER
  bench --site "$AGENCY_SITE" console <<'PY'
import os

import frappe

user = os.environ["AGENCY_INTEGRATION_USER"].strip()
first_name = (os.environ.get("AGENCY_INTEGRATION_USER_FIRST_NAME") or "").strip()
adopt_requested = os.environ.get("AGENCY_ADOPT_INTEGRATION_USER", "0") == "1"
ROLE = "Agency Platform Integration"

PROTECTED = {"Administrator", "Guest", "frappe"}
if user in PROTECTED:
    raise RuntimeError(
        f"{user} is a protected system identity and must never be the integration account"
    )
deployment_principals = frappe.conf.get("finance_platform_staging_deployment_users") or ()
if user in deployment_principals:
    raise RuntimeError(
        f"{user} is a configured deployment principal on this Site; deployment authority and "
        "integration accounts must stay disjoint"
    )

# Exactly the permissions the Agency workflow needs, and nothing else. Customer write is what the
# origin claim checks against the locked document; Customer read is what the platform's adoption
# reads need; CRM Deal read is what the claim's Deal verification needs. Company, ERPNext CRM
# Settings and ERPNext's own CRM Settings are read-only, and exist for exactly one reason: the
# platform's Agency connection verification must confirm the configured Company exists, the
# persisted CRM integration settings, and the closed native Customer-creation gate. No other
# DocType is granted, and no broad role is assigned.
REQUIRED_PERMISSIONS = (
    ("Customer", "read"),
    ("Customer", "write"),
    ("CRM Deal", "read"),
    ("Company", "read"),
    ("ERPNext CRM Settings", "read"),
    ("CRM Settings", "read"),
)

if not frappe.db.exists("Role", ROLE):
    frappe.get_doc(
        {
            "doctype": "Role",
            "role_name": ROLE,
            "desk_access": 1,
            "role_description": (
                "The finance platform's dedicated Agency integration account: Customer write, "
                "CRM Deal read, and the read-only facts the platform's connection verification "
                "checks"
            ),
        }
    ).insert()
    frappe.db.commit()

# The pinned frappe.permissions.add_permission (frappe@314dec4) creates a Custom DocPerm only
# when none exists yet for the same (doctype, role, permlevel, if_owner=0) combination; when one
# exists it returns without setting the requested permission type. Calling it for Customer.read
# and then Customer.write therefore leaves write unset on every Site that already holds the read
# record. The upsert below uses the framework's own two APIs for the two cases instead:
# add_permission creates the missing record, and update_permission_property - which updates an
# existing record but never creates one - repairs an existing partial record. No permission record
# is ever written directly.
from frappe.permissions import add_permission, update_permission_property


def _ensure_permission(doctype, role, ptype):
    if not frappe.db.exists(
        "Custom DocPerm", {"parent": doctype, "role": role, "permlevel": 0, "if_owner": 0}
    ):
        add_permission(doctype, role, ptype=ptype)
    else:
        update_permission_property(doctype, role, 0, ptype, value=1)


for doctype, permission_type in REQUIRED_PERMISSIONS:
    _ensure_permission(doctype, ROLE, permission_type)
# A record the framework's own API creates carries the Custom DocPerm doctype's defaults (read
# and export). read is part of this role's contract on every DocType above; export is not part
# of it, so the framework's default is explicitly cleared and the role keeps exactly the
# required flags.
for doctype in sorted({want for want, _ in REQUIRED_PERMISSIONS}):
    update_permission_property(doctype, ROLE, 0, "export", value=0)
frappe.db.commit()
frappe.clear_cache()

if not frappe.db.exists("User", user):
    if not first_name:
        raise RuntimeError(
            f"creating the integration account {user} requires its explicit "
            "AGENCY_INTEGRATION_USER_FIRST_NAME; no account profile value is invented"
        )
    frappe.flags.mute_emails = True
    # The inserted document is assigned, never left as a bare expression: a console would echo
    # a document repr, and a User repr carries the account's api_key once it holds one.
    created_account = frappe.get_doc(
        {
            "doctype": "User",
            "email": user,
            "first_name": first_name,
            "user_type": "System User",
            "enabled": 1,
            "roles": [{"role": ROLE}],
        }
    ).insert()
    frappe.db.commit()
    state = "created"
else:
    account = frappe.get_doc("User", user)
    if int(account.get("enabled") or 0) != 1 or account.get("user_type") != "System User":
        raise RuntimeError(
            f"the existing account {user} is not an enabled System User; it is refused as the "
            "integration identity rather than modified"
        )
    held_roles = {str(row.role) for row in account.get("roles") or []}
    # Ask the permission API for the target user directly, not frappe.get_roles() (which depends
    # on the current console session). with_standard=False removes Frappe's automatic All, Guest,
    # System User and Administrator roles while retaining every effective assigned role.
    # Role permissions are unioned, so checking only this integration role's Custom DocPerm rows
    # is not a least-privilege proof.
    from frappe.permissions import get_roles

    effective_roles = {str(role) for role in get_roles(user, with_standard=False)}
    privileged = sorted(effective_roles & {"System Manager"})
    if privileged:
        raise RuntimeError(
            f"the existing account {user} holds {privileged}, which grants unrestricted Site "
            "access; an account like that must not be adopted as the integration identity. "
            "Report the conflict and use a dedicated account instead."
        )
    unrelated_roles = sorted(effective_roles - {ROLE, "All"})
    if unrelated_roles:
        raise RuntimeError(
            f"the existing account {user} has effective roles beyond the dedicated integration "
            f"role: {unrelated_roles}. Frappe unions permissions across all effective roles, so "
            "verifying only the Agency role's Custom DocPerm records would not establish least "
            "privilege. Do not adopt this account; use a dedicated role-free System User."
        )
    if ROLE not in held_roles:
        if not adopt_requested:
            raise RuntimeError(
                f"the account {user} already exists and does not hold {ROLE!r}. Set "
                "AGENCY_ADOPT_INTEGRATION_USER=1 to adopt it explicitly. Adoption only adds "
                "the dedicated role to a role-free account; an account with any other effective "
                "role must not be reused. Nothing was changed."
            )
        account.append("roles", {"role": ROLE})
        saved_account = account.save()
        frappe.db.commit()
        state = "adopted"
    else:
        state = "verified"
    if adopt_requested and state == "verified":
        state = "adopted (already held the integration role)"

frappe.clear_cache()
account = frappe.get_doc("User", user)
held_roles = sorted(str(row.role) for row in account.get("roles") or [])

# Re-read every persisted permission record for this role using the Custom DocPerm's own pinned
# metadata. Do not filter out nonzero permission levels or ownership rows: they are grants too.
# The Fake Frappe in the contract tests deliberately returns only these requested fields.
permission_meta = frappe.get_meta("Custom DocPerm")
permission_flags = sorted(
    {
        str(field.fieldname)
        for field in permission_meta.fields
        if field.fieldtype == "Check" and field.fieldname != "if_owner"
    }
)
if not permission_flags:
    raise RuntimeError("the pinned Custom DocPerm metadata exposed no permission flags")
identity_fields = ["parent", "role", "permlevel", "if_owner"]
persisted_fields = identity_fields + permission_flags
records = frappe.get_all(
    "Custom DocPerm",
    filters={"role": ROLE},
    fields=persisted_fields,
)
required_by_doctype = {}
for doctype, ptype in REQUIRED_PERMISSIONS:
    required_by_doctype.setdefault(doctype, set()).add(ptype)
extra_doctypes = set()
by_doctype = {}
seen_records = set()
missing_records = []
unintended = []
for row in records:
    missing_facts = [field for field in persisted_fields if not hasattr(row, field)]
    if missing_facts:
        raise RuntimeError(
            "the Custom DocPerm query did not return complete persisted permission facts: "
            + ", ".join(missing_facts)
        )
    doctype = str(row.parent or "").strip()
    if not doctype or str(row.role or "") != ROLE:
        raise RuntimeError("the Custom DocPerm query returned a malformed role/DocType identity")
    try:
        permlevel = int(row.permlevel)
        if_owner = int(row.if_owner)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"the integration role has a malformed permission level or ownership flag on {doctype}"
        ) from None
    if permlevel != 0 or if_owner != 0:
        raise RuntimeError(
            f"the integration role {ROLE!r} has an unexpected permission record on {doctype} "
            f"(permlevel={permlevel}, if_owner={if_owner}); reconcile it by hand"
        )
    identity = (doctype, permlevel, if_owner)
    if identity in seen_records:
        raise RuntimeError(
            f"the integration role {ROLE!r} has duplicate permission records on {doctype}; "
            "reconcile them to one record by hand before rerunning activation"
        )
    seen_records.add(identity)
    by_doctype.setdefault(doctype, []).append(row)
    if doctype not in required_by_doctype:
        extra_doctypes.add(doctype)
    required = required_by_doctype.get(doctype, set())
    for ptype in permission_flags:
        value = getattr(row, ptype)
        if value not in (0, 1, False, True, "0", "1"):
            raise RuntimeError(
                f"the persisted permission flag {doctype}.{ptype} is missing or malformed"
            )
        present = int(value) == 1
        if ptype in required and not present:
            missing_records.append(f"{doctype}.{ptype}")
        elif ptype not in required and present:
            unintended.append(f"{doctype}.{ptype}")
for doctype, required in sorted(required_by_doctype.items()):
    if doctype not in by_doctype:
        missing_records.extend(f"{doctype}.{ptype}" for ptype in sorted(required))
if missing_records:
    raise RuntimeError(
        f"the persisted permission records for {ROLE!r} do not hold every required grant: "
        f"{', '.join(sorted(set(missing_records)))}. The integration account was not activated"
    )
if extra_doctypes:
    raise RuntimeError(
        f"the integration role {ROLE!r} holds permission records on DocTypes it was never "
        f"granted: {', '.join(sorted(extra_doctypes))}. Activation never widens a role; reconcile it "
        "by hand"
    )
if unintended:
    raise RuntimeError(
        f"the integration role {ROLE!r} holds broader grants than the activation requires: "
        f"{', '.join(sorted(set(unintended)))}. Activation never widens a role; reconcile it by hand"
    )

# The persisted record check does not replace the framework's effective check: the actual
# integration identity must observe every required grant after permission caches are cleared.
missing = [
    f"{doctype}.{permission_type}"
    for doctype, permission_type in REQUIRED_PERMISSIONS
    if not frappe.has_permission(doctype, permission_type, user=user)
]
if missing:
    raise RuntimeError(
        f"the integration account {user} is missing required permissions after the writes "
        f"took: {', '.join(missing)}"
    )
if int(account.get("enabled") or 0) != 1 or account.get("user_type") != "System User":
    raise RuntimeError(f"the integration account {user} is not an enabled System User")
api_key_present = bool(frappe.db.get_value("User", user, "api_key"))
print(
    f"PASS integration account {user} {state}; enabled System User; roles {held_roles}; "
    f"permissions verified through the framework; api_key present: {api_key_present}"
)
PY
}

# Stage 7 of activation: the integration account's API credentials, generated once and handed off.
#
# The pinned Frappe's supported API for this is `frappe.core.doctype.user.user.generate_keys`:
# it requires a System Manager caller, generates a new API secret every time it is called and
# keeps an existing API key, so it is invoked only when the account has no key yet, or when the
# operator explicitly requests rotation. A rerun that finds a key present never rotates it
# silently. The secret is written to a restricted operator handoff file (mode 0600) whose path is
# supplied through the environment - never a shell argument - and it is never printed, never
# echoed by the console, and never stored anywhere else: the key and secret are readable only
# from the User record and the handoff file.
configure_integration_credentials() {
  if [[ -z "${AGENCY_INTEGRATION_USER:-}" ]]; then
    printf 'STAGE 7 API credentials are pending: the integration account must exist first (set AGENCY_INTEGRATION_USER), and the first generation needs AGENCY_CREDENTIAL_HANDOFF_FILE (an absolute path outside this repository and the Bench, in an existing directory).\n' >&2
    return 3
  fi
  if [[ -n "${AGENCY_CREDENTIAL_HANDOFF_FILE:-}" ]]; then
    if [[ "$AGENCY_CREDENTIAL_HANDOFF_FILE" != /* ]]; then
      printf 'AGENCY_CREDENTIAL_HANDOFF_FILE must be an absolute path.\n' >&2
      exit 2
    fi
    if [[ "$AGENCY_CREDENTIAL_HANDOFF_FILE" == "$REPO_ROOT"/* || "$AGENCY_CREDENTIAL_HANDOFF_FILE" == "$BENCH_PATH"/* ]]; then
      printf 'AGENCY_CREDENTIAL_HANDOFF_FILE must live outside the platform repository and outside the Bench: it holds a credential and neither tree is a secret store.\n' >&2
      exit 2
    fi
    if [[ ! -d "$(dirname "$AGENCY_CREDENTIAL_HANDOFF_FILE")" ]]; then
      printf 'AGENCY_CREDENTIAL_HANDOFF_FILE names a directory that does not exist: create the directory by hand (the script never creates directories it was only told a file path in).\n' >&2
      exit 2
    fi
  fi
  export AGENCY_INTEGRATION_USER AGENCY_CREDENTIAL_HANDOFF_FILE AGENCY_ROTATE_INTEGRATION_CREDENTIALS
  bench --site "$AGENCY_SITE" console <<'PY'
import errno
import json
import os
import stat

import frappe

user = os.environ["AGENCY_INTEGRATION_USER"].strip()
rotate_requested = os.environ.get("AGENCY_ROTATE_INTEGRATION_CREDENTIALS", "0") == "1"
handoff_path = (os.environ.get("AGENCY_CREDENTIAL_HANDOFF_FILE") or "").strip()

if not frappe.db.exists("User", user):
    raise RuntimeError(
        f"the integration account {user} does not exist yet; the credential stage runs after "
        "the account stage"
    )

existing_key = frappe.db.get_value("User", user, "api_key")


def open_safe_handoff():
    """Open the handoff target and prove it safe BEFORE any credential exists to write to it.

    The open flags make the file itself safe before any credential byte is written: O_NOFOLLOW
    refuses a symbolic link where the platform supports it, O_NONBLOCK keeps the open from
    blocking on a FIFO that was raced into the handoff path, and a brand-new file is created
    0600 by the open itself (O_CREAT|O_EXCL), so the restrictive mode is in force from the
    moment the file exists rather than from a chmod after the secret is already in it. An
    existing file is validated through its opened descriptor: os.open's mode cannot tighten an
    existing file's permissions, so a file that does not already hold them is refused, not
    written through. O_TRUNC is deliberately never passed on the validation open: an unsafe
    file must not be truncated, because truncation destroys the operator's evidence before the
    refusal is reported.
    """
    if not handoff_path:
        raise RuntimeError(
            "generating the integration credential requires AGENCY_CREDENTIAL_HANDOFF_FILE: an "
            "absolute path outside the repository and the Bench, in an existing directory, where "
            "the pair is delivered to the operator with mode 0600"
        )
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(
            handoff_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow | nonblock, 0o600
        )
        state = "created"
    except FileExistsError:
        if not nofollow and os.path.islink(handoff_path):
            raise RuntimeError(
                f"the credential handoff file {handoff_path} is a symbolic link; a credential "
                "is never written through one"
            )
        try:
            descriptor = os.open(handoff_path, os.O_WRONLY | nofollow | nonblock)
        except OSError as exc:
            raise _handoff_open_refusal(exc) from exc
        state = "existing"
    except OSError as exc:
        raise _handoff_open_refusal(exc) from exc
    information = os.fstat(descriptor)
    problems = []
    if not stat.S_ISREG(information.st_mode):
        problems.append("is not a regular file")
    if stat.S_IMODE(information.st_mode) != 0o600:
        problems.append(f"has mode {oct(stat.S_IMODE(information.st_mode))}, not 0600")
    if information.st_uid != os.getuid():
        problems.append(
            f"belongs to uid {information.st_uid}, not the provisioning uid {os.getuid()}"
        )
    if problems:
        os.close(descriptor)
        raise RuntimeError(
            f"the credential handoff file {handoff_path} " + "; ".join(problems)
            + "; an unsafe handoff target is refused rather than written"
        )
    return descriptor, state


def _handoff_open_refusal(exc):
    """A handoff target that cannot be opened for writing is a refusal, never a traceback."""
    if getattr(exc, "errno", None) == errno.ELOOP:
        return RuntimeError(
            f"the credential handoff file {handoff_path} is a symbolic link; a credential is "
            "never written through one"
        )
    if getattr(exc, "errno", None) == errno.EISDIR:
        return RuntimeError(
            f"the credential handoff file {handoff_path} is a directory, not a restricted file "
            "a credential can be handed off through"
        )
    if getattr(exc, "errno", None) == errno.ENXIO:
        return RuntimeError(
            f"the credential handoff file {handoff_path} cannot be opened for writing; it is "
            "not a restricted regular file a credential can be handed off through"
        )
    return RuntimeError(
        f"the credential handoff file {handoff_path} could not be opened for writing: {exc}"
    )


def deliver_handoff(descriptor, payload, state):
    """Write the credential through the descriptor that was already proven safe."""
    # The file is proven safe on this descriptor. Truncation happens through the same descriptor
    # so no second open can race the validation that was just made.
    os.ftruncate(descriptor, 0)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
        # The final mode and shape are verified on the opened descriptor, not by re-statting the
        # path: the descriptor is the file the credential was actually written to.
        final = os.fstat(handle.fileno())
        if not stat.S_ISREG(final.st_mode) or stat.S_IMODE(final.st_mode) != 0o600:
            raise RuntimeError(
                f"the credential handoff file {handoff_path} did not stay a regular file with "
                "mode 0600 while the credential was written"
            )
    print(
        f"PASS integration credential handoff written to {handoff_path} "
        f"({state} file, mode 0600, owner uid {final.st_uid})"
    )


def write_handoff(pair):
    descriptor, state = open_safe_handoff()
    payload = json.dumps({"api_key": pair["api_key"], "api_secret": pair["api_secret"]})
    deliver_handoff(descriptor, payload, state)


def read_existing_handoff():
    """Read a previous delivery through one descriptor; it must match the persisted API key."""
    if not handoff_path:
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(handoff_path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise RuntimeError(
            f"the existing credential handoff file {handoff_path} cannot be opened safely"
        ) from None
    try:
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode):
            raise RuntimeError(
                f"the existing credential handoff file {handoff_path} is not a regular file"
            )
        if stat.S_IMODE(information.st_mode) != 0o600 or information.st_uid != os.getuid():
            raise RuntimeError(
                f"the existing credential handoff file {handoff_path} must be owned by the "
                "provisioning uid and have exact mode 0600"
            )
        maximum_bytes = 16 * 1024
        chunks = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(4096, maximum_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > maximum_bytes:
                raise RuntimeError(
                    f"the existing credential handoff file {handoff_path} exceeds "
                    f"the {maximum_bytes}-byte limit"
                )
    except OSError:
        raise RuntimeError(
            f"the existing credential handoff file {handoff_path} could not be read safely"
        ) from None
    finally:
        os.close(descriptor)

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result

    try:
        pair = json.loads(b"".join(chunks).decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, TypeError):
        raise RuntimeError(
            f"the existing credential handoff file {handoff_path} is not valid UTF-8 JSON"
        ) from None
    if (
        not isinstance(pair, dict)
        or set(pair) != {"api_key", "api_secret"}
        or not isinstance(pair.get("api_key"), str)
        or not isinstance(pair.get("api_secret"), str)
        or not pair["api_key"].strip()
        or not pair["api_secret"].strip()
    ):
        raise RuntimeError(
            f"the existing credential handoff file {handoff_path} does not contain a complete pair"
        )
    return pair


if existing_key and not rotate_requested:
    previous_pair = read_existing_handoff()
    if previous_pair is None:
        print(
            f"PENDING integration credential for {user}: the Site holds an API key, but no "
            "validated handoff pair for that key is available. No rotation was performed. "
            "Restore the matching restricted handoff file or explicitly request rotation."
        )
        raise SystemExit(3)
    if previous_pair["api_key"] != str(existing_key):
        raise RuntimeError(
            f"the existing credential handoff file {handoff_path} contains a different API key "
            "from the one currently persisted on the integration User; the handoff is stale"
        )
    print(
        f"PASS integration credential handoff for {user} validated against the API key currently "
        "persisted on the Site; no rotation was performed. Store the pair in the platform's "
        "configured secret store and remove the handoff file."
    )
else:
    # A credential is only ever generated when it can be delivered: the handoff target is opened
    # and proven safe BEFORE the pinned generate_keys is called, so a target that would refuse
    # the write never triggers a rotation whose secret nobody would ever receive.
    descriptor, state = open_safe_handoff()
    try:
        action = "rotated" if existing_key else "generated"
        generate = frappe.get_attr("frappe.core.doctype.user.user.generate_keys")
        pair = generate(user)
        frappe.db.commit()
        persisted_key = frappe.db.get_value("User", user, "api_key")
        if not persisted_key or persisted_key != pair["api_key"]:
            raise RuntimeError(
                "the Site did not persist the integration account's API key after generation; the "
                "credential was not delivered"
            )
        payload = json.dumps({"api_key": pair["api_key"], "api_secret": pair["api_secret"]})
        deliver_handoff(descriptor, payload, state)
    except BaseException:
        # deliver_handoff owns the descriptor once it starts writing; when anything failed
        # before that, close the proven-safe descriptor rather than leaking it through a
        # failure the operator is already reading.
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    print(
        f"PASS integration credential {action} for {user} through the pinned Frappe API; the "
        "API key is persisted on the account, the secret exists only in the handoff file, and "
        "neither was printed"
    )
PY
}

# The Site-side integration-account allowlist the claim endpoint authorizes against. The account
# is provisioned by the activation stage above (or adopted by the operator with the same
# permission contract); this step registers exactly that one account and verifies the write took.
configure_integration_allowlist() {
  if [[ -z "${AGENCY_INTEGRATION_USER:-}" ]]; then
    printf 'STAGE 8 the Site-side integration-account allowlist is pending: the dedicated integration account must exist first. Run the integration-account stage (set AGENCY_INTEGRATION_USER and AGENCY_INTEGRATION_USER_FIRST_NAME), then rerun to register it.\n' >&2
    return 3
  fi
  export AGENCY_INTEGRATION_USER
  bench --site "$AGENCY_SITE" console <<'PY'
import os

import frappe

user = os.environ["AGENCY_INTEGRATION_USER"]
if not frappe.db.exists("User", user):
    raise RuntimeError(
        f"the integration account {user} does not exist on this Site. Create it through the "
        "activation stage (AGENCY_INTEGRATION_USER and AGENCY_INTEGRATION_USER_FIRST_NAME) or "
        "adopt an existing one with AGENCY_ADOPT_INTEGRATION_USER=1, both of which grant exactly "
        "the required permissions, then rerun to register it."
    )
user_row = frappe.db.get_value("User", user, ("enabled", "user_type"), as_dict=True)
if not user_row or int(user_row.enabled or 0) != 1 or user_row.user_type != "System User":
    raise RuntimeError(
        f"the integration account {user} is not an enabled System User; the allowlist "
        "registers an enabled Desk account, and activation never changes an existing account's "
        "state to make it one"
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

# The one activation state model both provisioning paths report. Provisioning success (the Bench
# and Site exist), Site activation (every Site-side stage verified) and an authenticated platform
# connection (the connection check's CONNECTED answer) are three different states, and a pending
# or refused stage is never allowed to masquerade as an earlier one.
#
# Stage states: passed | passed_with_unverified_configuration | pending | refused. A stage that
# was only partially verified is preserved as its own state and blocks every dependent stage.
# A stage never attempted because an earlier stage was partial, refused or pending stays pending.
# Stages 9 and 10 run where the platform itself is configured, not on the
# provisioning host, so this script can only report them as operator actions - never as done.
#
# Exit codes (the whole script's contract):
#   0  every Site-side activation stage passed (stages 9+10 remain operator actions)
#   2  refusal before any activation stage ran: unsupported host, lock mismatch, bad input
#   3  the Bench or its runtime is not healthy yet; nothing Site-side was activated
#   4  Site activation is incomplete: at least one stage is pending or refused
STAGE_SETUP_STATE=pending
STAGE_CRM_STATE=pending
STAGE_USER_STATE=pending
STAGE_CREDENTIALS_STATE=pending
STAGE_ALLOWLIST_STATE=pending

report_agency_activation_state() {
  if [[ "$STAGE_SETUP_STATE" == "passed" && "$STAGE_CRM_STATE" == "passed" && "$STAGE_USER_STATE" == "passed" && "$STAGE_CREDENTIALS_STATE" == "passed" && "$STAGE_ALLOWLIST_STATE" == "passed" ]]; then
    printf 'ACTIVATION bench_site=passed erpnext_setup_company=%s crm_gate_integration=%s integration_user=%s credentials=%s allowlist=%s platform_connection=pending-operator-action authenticated_connection=pending-operator-action\n' \
      "$STAGE_SETUP_STATE" "$STAGE_CRM_STATE" "$STAGE_USER_STATE" "$STAGE_CREDENTIALS_STATE" "$STAGE_ALLOWLIST_STATE"
    printf 'AGENCY_ACTIVATION SITE_ACTIVATION_COMPLETE (stages 9 and 10 are operator actions: configure the platform Agency connection and run agency_connection_check.py)\n'
    return 0
  fi
  printf 'ACTIVATION bench_site=passed erpnext_setup_company=%s crm_gate_integration=%s integration_user=%s credentials=%s allowlist=%s platform_connection=pending-operator-action authenticated_connection=pending-operator-action\n' \
    "$STAGE_SETUP_STATE" "$STAGE_CRM_STATE" "$STAGE_USER_STATE" "$STAGE_CREDENTIALS_STATE" "$STAGE_ALLOWLIST_STATE"
  printf 'AGENCY_ACTIVATION SITE_ACTIVATION_INCOMPLETE\n' >&2
  return 4
}

# The one activation stage sequence both paths share: an existing Site and a freshly provisioned
# one run exactly the same stages in the same order, so a rerun resumes without duplicating a
# Company, a user, a role or a credential. Stage 1 (Bench and Site provisioned) is established by
# the path that reaches this runner. A refused stage stops the sequence (the stages that depend
# on it stay pending), the final report names every stage's state, and the runner returns 0 only
# when every Site-side stage passed.
run_agency_activation_stages() {
  # Stage 2+3: ERPNext initial setup completed and the Agency Company verified.
  if [[ -n "${AGENCY_ERPNext_COMPANY:-}" ]]; then
    if complete_agency_setup; then
      STAGE_SETUP_STATE=passed
      printf 'STAGE 2 ERPNext initial setup completed. STAGE 3 Agency Company verified.\n'
    else
      setup_status=$?
      if [[ "$setup_status" -eq 3 ]]; then
        STAGE_SETUP_STATE=passed_with_unverified_configuration
        printf 'STAGE 2+3 ERPNext setup is only partially verified. No CRM, identity, credential or allowlist stage will run until every expected accounting configuration value is supplied and read back.\n' >&2
      else
        STAGE_SETUP_STATE=refused
        printf 'STAGE 2+3 ERPNext setup verification REFUSED: the Site did not verify against the explicit configuration. The later stages stay pending.\n' >&2
      fi
      report_agency_activation_state
      return 4
    fi
  else
    printf 'STAGE 2+3 ERPNext initial setup and the Agency Company are pending: set AGENCY_ERPNext_COMPANY with the approved Company configuration and rerun.\n' >&2
  fi

  # Stages 4+5: ERPNext's native Customer-creation gate closed first, then the CRM integration
  # enabled and verified - in that order, through the one shared implementation. The integration
  # account and everything after it stay pending until the gate is closed and the CRM integration
  # is verified.
  if [[ "${AGENCY_APPLY_CRM_SETTINGS:-0}" == "1" ]]; then
    if configure_crm_settings; then
      STAGE_CRM_STATE=passed
      printf 'STAGE 4 native CRM Customer-creation gate closed and persisted. STAGE 5 ERPNext CRM integration enabled and verified.\n'
    else
      STAGE_CRM_STATE=refused
      printf 'STAGE 4+5 the CRM gate/integration stage REFUSED. The later stages stay pending.\n' >&2
      report_agency_activation_state
      return 4
    fi
  else
    printf 'STAGE 4+5 the native CRM gate and the CRM integration settings are pending: set AGENCY_APPLY_CRM_SETTINGS=1 (with AGENCY_ERPNext_COMPANY) after ERPNext setup to apply and verify them.\n' >&2
    report_agency_activation_state
    return 4
  fi

  # Stage 6: the dedicated integration account, created or adopted and permission-checked.
  if [[ -n "${AGENCY_INTEGRATION_USER:-}" ]]; then
    if configure_integration_user; then
      STAGE_USER_STATE=passed
      printf 'STAGE 6 dedicated integration account created/adopted and permission-checked.\n'
    else
      STAGE_USER_STATE=refused
      printf 'STAGE 6 the integration-account stage REFUSED. The credentials and the allowlist stay pending.\n' >&2
      report_agency_activation_state
      return 4
    fi
  else
    printf 'STAGE 6 the dedicated integration account is pending: set AGENCY_INTEGRATION_USER and AGENCY_INTEGRATION_USER_FIRST_NAME and rerun.\n' >&2
  fi

  # Stage 7: the account's API credentials, generated once and handed off through the restricted
  # file, never rotated silently on a rerun.
  if [[ "$STAGE_USER_STATE" == "passed" ]]; then
    if configure_integration_credentials; then
      STAGE_CREDENTIALS_STATE=passed
      printf 'STAGE 7 integration API credentials generated or already configured, handed off through the restricted file.\n'
    else
      credential_status=$?
      if [[ "$credential_status" -eq 3 ]]; then
        STAGE_CREDENTIALS_STATE=pending
        printf 'STAGE 7 integration credential handoff is pending: the existing API key has no validated matching handoff pair. No rotation was performed; the allowlist stays pending.\n' >&2
      else
        STAGE_CREDENTIALS_STATE=refused
        printf 'STAGE 7 the credential stage REFUSED. The allowlist stays pending.\n' >&2
      fi
      report_agency_activation_state
      return 4
    fi
  else
    printf 'STAGE 7 integration API credentials are pending: the integration account must exist first.\n' >&2
  fi

  # Stage 8: the Site-side integration-account allowlist, registered and verified through the
  # supported set-config path.
  if [[ "$STAGE_CREDENTIALS_STATE" == "passed" ]]; then
    if configure_integration_allowlist; then
      STAGE_ALLOWLIST_STATE=passed
      printf 'STAGE 8 Site-side integration-account allowlist configured and verified.\n'
    else
      STAGE_ALLOWLIST_STATE=refused
      printf 'STAGE 8 the integration-allowlist stage REFUSED.\n' >&2
      report_agency_activation_state
      return 4
    fi
  else
    printf 'STAGE 8 the Site-side integration-account allowlist is pending: the integration credential must be established first.\n' >&2
  fi

  # Stages 9+10 run where the platform itself is configured, not on the provisioning host: the
  # operator stores the handed-off credential in the platform's secret store, sets the Agency
  # connection settings, and runs the authenticated read-only verification command. A completed
  # Site-side activation is NOT a verified platform connection; only the connection check's
  # CONNECTED answer is, and this script never claims it.
  printf 'STAGE 9 OPERATOR ACTION REQUIRED: configure the Finance Operations Platform Agency connection (FINPLAT_AGENCY_FRAPPE__BASE_URL, FINPLAT_AGENCY_FRAPPE__INTEGRATION_USER, FINPLAT_AGENCY_FRAPPE__COMPANY, and the credential through the platform secret store - FINPLAT_AGENCY_FRAPPE__SECRET_PATH or a complete direct pair - never in a committed file).\n'
  printf 'STAGE 10 OPERATOR ACTION REQUIRED: run deploy/agency-site/agency_connection_check.py against the running Site to verify the authenticated, read-only connection. Only its CONNECTED answer (exit 0) is a verified connection.\n'
  report_agency_activation_state
  return $?
}

if [[ -e "$SITE_CONFIG" ]]; then
  printf 'Agency Site already exists. No app installation or migration will be attempted on this path.\n'
  APP_LIST="$(bench --site "$AGENCY_SITE" list-apps)"
  for required_app in frappe erpnext crm "$EXTENSION_NAME"; do
    if ! grep -Eq "^$required_app([[:space:]]|$)" <<<"$APP_LIST"; then
      printf 'Existing Agency Site is missing required app %s; refusing to mutate it. Install the locked app release by hand (deploy/agency-site/apps.lock.json pins its version and sha256) or reprovision a fresh Agency Site.\n' "$required_app" >&2
      exit 2
    fi
  done
  ACTIVATION_STATUS=0
  run_agency_activation_stages || ACTIVATION_STATUS=$?
  exit "$ACTIVATION_STATUS"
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
importlib.import_module(f"{app}.connection_facts")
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
# The script never invents or creates a Company. The activation stages below run in the fixed
# safe order through the same runner the existing-Site path uses, and CRM settings remain pending
# until explicit opt-in.
ACTIVATION_STATUS=0
run_agency_activation_stages || ACTIVATION_STATUS=$?

printf 'Agency Bench and Site provisioning commands completed. Run validate.sh against this Site before accepting it, and complete the operator stages the runner reports as pending.\n'
exit "$ACTIVATION_STATUS"
