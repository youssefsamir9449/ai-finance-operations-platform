#!/usr/bin/env python3.14
"""The platform's authenticated, read-only Agency connection verification.

This is the operator command for the activation's final stage: it builds the platform's Agency
connection from the same environment variables the deployed platform reads
(FINPLAT_AGENCY_FRAPPE__*), takes the expected app versions from the committed Agency lock, and
verifies the connection through the platform's own client - the identity the credential
authenticates as, the running apps against the lock, the locked extension, the Site-side
integration authority and its permission answers, the configured Company, the native
Customer-creation gate, and the persisted CRM integration settings.

The credential is read from exactly one authoritative source, and ambiguity between sources is
refused rather than resolved by an undocumented precedence:

* `AGENCY_CREDENTIAL_HANDOFF_FILE` - the activation handoff: the restricted 0600 file the
  provisioning step wrote, for the verification that runs during activation;
* `FINPLAT_AGENCY_FRAPPE__SECRET_PATH` - the OpenBao KV path (read through the platform's own
  OpenBao connection, FINPLAT_OPENBAO__*) whose record holds the `api_key` and `api_secret`
  fields: the same design every customer binding uses, and the one a deployed platform runs
  with;
* a complete `FINPLAT_AGENCY_FRAPPE__API_KEY`/`FINPLAT_AGENCY_FRAPPE__API_SECRET` pair in the
  process environment.

Neither the values nor the Authorization header is ever printed.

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


def _refuse(message: str) -> None:
    """Refuse without contacting the Site: exit code 2, the reason on stderr, never a secret."""
    print(f"refused: {message}", file=sys.stderr)
    raise SystemExit(2)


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
        _refuse(f"the Agency lock {APP_LOCK} is not readable: {exc}")
    except ValueError as exc:
        _refuse(f"the Agency lock {APP_LOCK} is not valid JSON: {exc}")
    apps = {entry["name"]: str(entry["version"]) for entry in lock.get("apps", [])}
    frappe = lock.get("bench", {}).get("frappe", {})
    if frappe.get("version"):
        apps["frappe"] = str(frappe["version"])
    required = ("frappe", "erpnext", "crm", "finance_platform_staging")
    missing = [name for name in required if not apps.get(name)]
    if missing:
        _refuse(
            f"the Agency lock does not pin {', '.join(missing)}, so no version contract "
            "can be verified"
        )
    return {name: apps[name] for name in required}


def _handoff_pair() -> tuple[str, str] | None:
    """Read one safely opened, bounded handoff file, or None when none is named.

    Validation and content reads use the same descriptor. Path-based is_file/stat/read_text
    checks are deliberately avoided: they follow symlinks and leave a replacement race between
    validation and use.
    """
    path = os.environ.get("AGENCY_CREDENTIAL_HANDOFF_FILE", "").strip()
    if not path:
        return None

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        reason = (
            "is a symbolic link"
            if exc.errno == getattr(os, "ELOOP", 40)
            else "does not exist"
            if exc.errno == getattr(os, "ENOENT", 2)
            else "could not be opened safely"
        )
        _refuse(
            f"the credential handoff file {path} {reason}; use the original restricted "
            "0600 regular file from the activation step"
        )

    try:
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode):
            _refuse(
                f"the credential handoff file {path} is not a regular file; "
                "symbolic links, FIFOs and directories are refused"
            )
        mode = stat.S_IMODE(information.st_mode)
        if mode != 0o600:
            _refuse(
                f"the credential handoff file {path} has mode {oct(mode)}; it must be 0600"
            )
        if information.st_uid != os.getuid():
            _refuse(
                f"the credential handoff file {path} is owned by uid {information.st_uid}, "
                f"not the current operator uid {os.getuid()}"
            )

        maximum_bytes = 16 * 1024
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(4096, maximum_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > maximum_bytes:
                _refuse(
                    f"the credential handoff file {path} exceeds the {maximum_bytes}-byte limit"
                )
    except OSError:
        _refuse(f"the credential handoff file {path} could not be read safely")
    finally:
        os.close(descriptor)

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result

    try:
        payload = b"".join(chunks).decode("utf-8")
        pair = json.loads(payload, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, TypeError):
        _refuse(f"the credential handoff file {path} does not contain valid UTF-8 JSON")
    if (
        not isinstance(pair, dict)
        or set(pair) != {"api_key", "api_secret"}
        or not isinstance(pair.get("api_key"), str)
        or not isinstance(pair.get("api_secret"), str)
        or not pair["api_key"].strip()
        or not pair["api_secret"].strip()
    ):
        _refuse(
            f"the credential handoff file {path} must contain non-empty string api_key "
            "and api_secret fields only"
        )
    return pair["api_key"], pair["api_secret"]


def _openbao_reader() -> Any:
    """The platform's own OpenBao client, built from the FINPLAT_OPENBAO__* environment."""
    from finance_platform.integrations.openbao.client import OpenBaoClient

    base_url = os.environ.get("FINPLAT_OPENBAO__BASE_URL", "").strip()
    token = os.environ.get("FINPLAT_OPENBAO__TOKEN", "").strip()
    if not base_url or not token:
        _refuse(
            "resolving the Agency credential from OpenBao requires the platform's own "
            "OpenBao connection (FINPLAT_OPENBAO__BASE_URL and FINPLAT_OPENBAO__TOKEN)"
        )
    try:
        timeout = float(os.environ.get("FINPLAT_OPENBAO__TIMEOUT_SECONDS", "10"))
    except ValueError:
        _refuse("FINPLAT_OPENBAO__TIMEOUT_SECONDS is not a number")
    return OpenBaoClient(
        base_url,
        token=token,
        kv_mount=os.environ.get("FINPLAT_OPENBAO__KV_MOUNT", "secret"),
        timeout=timeout,
    )


def _resolve_credentials(agency_connection: Any) -> Any:
    """Resolve the credential pair from exactly one authoritative source.

    The three sources are mutually exclusive: naming two is refused, because a precedence between
    them would let a stale credential survive a rotation. The resolution is the platform's own
    (`resolve_agency_credentials`), so the CLI verifies with the same credential path the
    deployed platform uses, not a private copy of the logic.
    """
    from pydantic import SecretStr

    handoff = _handoff_pair()
    secret_path = os.environ.get("FINPLAT_AGENCY_FRAPPE__SECRET_PATH", "").strip()
    direct_key = os.environ.get("FINPLAT_AGENCY_FRAPPE__API_KEY", "").strip()
    direct_secret = os.environ.get("FINPLAT_AGENCY_FRAPPE__API_SECRET", "").strip()
    named = [
        name
        for name, present in (
            ("AGENCY_CREDENTIAL_HANDOFF_FILE", handoff is not None),
            ("FINPLAT_AGENCY_FRAPPE__SECRET_PATH", bool(secret_path)),
            (
                "FINPLAT_AGENCY_FRAPPE__API_KEY/API_SECRET",
                bool(direct_key or direct_secret),
            ),
        )
        if present
    ]
    if len(named) > 1:
        _refuse(
            "the Agency credential was named through more than one source ("
            + ", ".join(named)
            + "); exactly one authoritative source is allowed. Remove the others."
        )
    if handoff is not None:
        return agency_connection.AgencyCredentialPair(
            api_key=SecretStr(handoff[0]),
            api_secret=SecretStr(handoff[1]),
            source="handoff-file",
        )
    if direct_key and direct_secret:
        # Use the platform's own Settings model and policy method. The activation handoff file is
        # intentionally separate: it is a short-lived operator-delivery source, not a deployed
        # direct-environment credential configuration.
        from finance_platform.config import Environment, Settings

        settings = Settings()
        deployed = settings.environment in (Environment.STAGING, Environment.PRODUCTION)
        policy_error = settings.agency_frappe.credential_source_error(deployed=deployed)
        if policy_error:
            _refuse(
                "direct Agency credentials violate the platform's deployment policy: "
                + policy_error
            )

    if secret_path or direct_key or direct_secret:
        try:
            return agency_connection.resolve_agency_credentials(
                secret_path=secret_path or None,
                api_key=SecretStr(direct_key) if direct_key else None,
                api_secret=SecretStr(direct_secret) if direct_secret else None,
                reader=_openbao_reader() if secret_path else None,
            )
        except agency_connection.AgencyConnectionSpecError as exc:
            print(f"NOT_CONFIGURED: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
    _refuse(
        "no Agency credential source is configured. Set "
        "FINPLAT_AGENCY_FRAPPE__SECRET_PATH (resolved through the platform's OpenBao connection), "
        "a complete FINPLAT_AGENCY_FRAPPE__API_KEY/API_SECRET pair, or "
        "AGENCY_CREDENTIAL_HANDOFF_FILE for the activation handoff."
    )


def _spec(agency_connection: Any, expected: dict[str, str], args: argparse.Namespace) -> Any:
    credentials = _resolve_credentials(agency_connection)
    try:
        return agency_connection.AgencyConnectionSpec(
            base_url=os.environ.get("FINPLAT_AGENCY_FRAPPE__BASE_URL", ""),
            integration_user=os.environ.get("FINPLAT_AGENCY_FRAPPE__INTEGRATION_USER", ""),
            company=os.environ.get("FINPLAT_AGENCY_FRAPPE__COMPANY", ""),
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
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
