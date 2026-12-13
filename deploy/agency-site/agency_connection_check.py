#!/usr/bin/env python3.14
"""The platform's authenticated, read-only Agency connection verification.

This is the operator command for the activation's final stage: it builds the platform's Agency
connection from the same environment variables the deployed platform reads
(FINPLAT_AGENCY_FRAPPE__*), takes the expected app versions from the committed Agency lock, and
verifies the connection through the platform's own client - the identity the credential
authenticates as, the running apps against the lock, the locked extension, the Site-side
integration authority and its permission answers, the configured Company, the native
Customer-creation gate, and the persisted CRM integration settings.

The credential is read from the same secret design the platform uses: the FINPLAT environment
variables (which a deployed environment resolves from its secret manager), or - during the
activation handoff - the restricted handoff file the provisioning step wrote, named by
AGENCY_CREDENTIAL_HANDOFF_FILE. The file must be mode 0600; a file with broader permissions is
refused rather than read. Neither the values nor the Authorization header is ever printed.

Exit codes: 0 - CONNECTED. 1 - a verification failure (status reported). 2 - the connection is
not configured or the configuration is unusable.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent

#: The Agency lock: the one source of the versions the running Site must match.
APP_LOCK = SCRIPT_DIR / "apps.lock.json"


def _import_platform() -> Any:
    """Import the finance_platform package, from the environment or this checkout's src."""
    try:
        from finance_platform.integrations.erpnext import agency_connection  # noqa: F401

        return agency_connection
    except ImportError:
        source = REPO_ROOT / "src"
        if not (source / "finance_platform").is_dir():
            raise
        sys.path.insert(0, str(source))
        from finance_platform.integrations.erpnext import (  # noqa: F401,E501
            agency_connection,
        )

        return agency_connection


def _expected_versions() -> dict[str, str]:
    """The lock's exact versions: the Bench's Frappe and every locked app."""
    try:
        lock = json.loads(APP_LOCK.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"refused: the Agency lock {APP_LOCK} is not readable: {exc}")
    except ValueError as exc:
        raise SystemExit(f"refused: the Agency lock {APP_LOCK} is not valid JSON: {exc}")
    apps = {entry["name"]: str(entry["version"]) for entry in lock.get("apps", [])}
    frappe = lock.get("bench", {}).get("frappe", {})
    if frappe.get("version"):
        apps["frappe"] = str(frappe["version"])
    required = ("frappe", "erpnext", "crm", "finance_platform_staging")
    missing = [name for name in required if not apps.get(name)]
    if missing:
        raise SystemExit(
            f"refused: the Agency lock does not pin {', '.join(missing)}, so no version contract "
            "can be verified"
        )
    return {name: apps[name] for name in required}


def _handoff_pair() -> tuple[str, str] | None:
    """The handoff file's credential pair, or None when no handoff file is named.

    The file is the provisioning step's restricted operator handoff: it must exist and it must be
    mode 0600. A file with broader permissions is refused rather than read, because reading it
    would make the check the place a leaked secret got used.
    """
    path = os.environ.get("AGENCY_CREDENTIAL_HANDOFF_FILE", "").strip()
    if not path:
        return None
    file = Path(path)
    if not file.is_file():
        raise SystemExit(
            f"refused: the credential handoff file {path} named by AGENCY_CREDENTIAL_HANDOFF_FILE "
            "does not exist; rerun the activation step that generates it"
        )
    mode = stat.S_IMODE(file.stat().st_mode)
    if mode != 0o600:
        raise SystemExit(
            f"refused: the credential handoff file {path} has mode {oct(mode)}; it must be 0600"
        )
    try:
        pair = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SystemExit(f"refused: the credential handoff file {path} is not valid JSON: {exc}")
    if (
        not isinstance(pair, dict)
        or not str(pair.get("api_key") or "").strip()
        or not str(pair.get("api_secret") or "").strip()
    ):
        raise SystemExit(
            f"refused: the credential handoff file {path} does not hold both an api_key and an "
            "api_secret"
        )
    return str(pair["api_key"]), str(pair["api_secret"])


def _spec(agency_connection: Any, expected: dict[str, str], args: argparse.Namespace) -> Any:
    from pydantic import SecretStr

    pair = _handoff_pair()
    if pair is not None:
        api_key = SecretStr(pair[0])
        api_secret = SecretStr(pair[1])
    else:
        api_key = SecretStr(os.environ.get("FINPLAT_AGENCY_FRAPPE__API_KEY", ""))
        api_secret = SecretStr(os.environ.get("FINPLAT_AGENCY_FRAPPE__API_SECRET", ""))
    try:
        return agency_connection.AgencyConnectionSpec(
            base_url=os.environ.get("FINPLAT_AGENCY_FRAPPE__BASE_URL", ""),
            integration_user=os.environ.get("FINPLAT_AGENCY_FRAPPE__INTEGRATION_USER", ""),
            company=os.environ.get("FINPLAT_AGENCY_FRAPPE__COMPANY", ""),
            api_key=api_key,
            api_secret=api_secret,
            expected_versions=expected,
            allow_loopback_http=args.allow_loopback_http,
        )
    except agency_connection.AgencyConnectionSpecError as exc:
        print(f"NOT_CONFIGURED: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _report(verification: Any) -> int:
    print(f"Agency connection: {verification.status.value}")
    for check in verification.checks:
        marker = "PASS" if check.ok else "FAIL"
        line = f"[{marker}] {check.name}: {check.detail}".rstrip()
        print(line)
    facts = verification.as_dict()
    if facts.get("app_versions"):
        print("apps: " + ", ".join(f"{app} {version}" for app, version in sorted(facts["app_versions"].items())))
    if facts.get("crm_settings"):
        settings = ", ".join(f"{name}={value!r}" for name, value in sorted(facts["crm_settings"].items()))
        print(f"crm settings: {settings}")
    return 0 if verification.connected else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agency_connection_check",
        description="Authenticated read-only verification of the platform's Agency Site connection",
    )
    parser.add_argument(
        "--allow-loopback-http",
        action="store_true",
        help=(
            "permit plain HTTP against a loopback host for an explicitly configured local or "
            "disposable acceptance topology"
        ),
    )
    parser.add_argument(
        "--describe",
        action="store_true",
        help="report the connection's configuration state without contacting the Site",
    )
    args = parser.parse_args(argv)

    agency_connection = _import_platform()
    expected = _expected_versions()
    spec = _spec(agency_connection, expected, args)
    if args.describe:
        verification = agency_connection.describe_connection(spec)
        return _report(verification)
    verification = agency_connection.verify_agency_connection(spec)
    return _report(verification)


if __name__ == "__main__":
    raise SystemExit(main())
