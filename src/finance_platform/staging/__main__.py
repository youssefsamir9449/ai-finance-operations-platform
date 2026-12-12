"""`python -m finance_platform.staging <preflight|deploy|verify|collect-evidence|rollback>`.

The command never turns a missing Site into a pass. `preflight` and `deploy` exit non-zero when the Site
cannot be reached, `verify` exits non-zero unless every gate it ran is CLOSED, and `collect-evidence`
writes the reports whether or not they are good news.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

from finance_platform.staging import config as config_module
from finance_platform.staging import deploy as deploy_module
from finance_platform.staging import evidence as evidence_module
from finance_platform.staging import preflight as preflight_module
from finance_platform.staging import verify as verify_module
from finance_platform.staging.site import HttpSiteOperator, SecretUnavailable, SiteUnavailable


class OperatorUnavailable(Exception):
    """The deployment credential is not available, so the run cannot talk to the Site."""


def _openbao(environ: Mapping[str, str]) -> Any:
    """The platform's OpenBao client, when this run was given an address and a token for it.

    A staging run is not the place to invent a second secret path: the client is the platform's own, it
    reads the KV path the configuration names, and when it is not configured the run says so instead of
    looking for a variable named after the path. The token itself is the run's bootstrap credential and
    is never printed, written to evidence, or put in a journal.
    """
    address = environ.get("OPENBAO_ADDR", "").strip()
    token = environ.get("OPENBAO_TOKEN", "").strip()
    if not address or not token:
        return None
    from finance_platform.integrations.openbao.client import OpenBaoClient

    return OpenBaoClient(address, token=token, kv_mount=environ.get("OPENBAO_KV_MOUNT", "secret"))


def _operator(
    config: config_module.StagingConfig, args: argparse.Namespace, openbao: Any = None
) -> "HttpSiteOperator | None":
    """The operator for this run, or a refusal.

    The credential is the configuration's deployment authority and nothing else: there is no
    environment-variable default to fall back to, because a fallback is a credential the configuration
    did not choose. When it cannot be resolved the run says which reference is missing and stops -
    it does not become a run with no Site, which would report every gate BLOCKED for the wrong reason.
    """
    if args.offline:
        return None
    authority = config.deployment_authority
    try:
        return HttpSiteOperator.from_references(
            config.site_url,
            key_ref=authority.secret_ref,
            secret_ref=authority.api_secret_ref,
            openbao=openbao,
        )
    except SecretUnavailable as exc:
        raise OperatorUnavailable(
            f"the deployment authority's credential is not available: {exc}"
        ) from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finance_platform.staging")
    parser.add_argument("--config", default="deploy/staging/staging.json")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="do not contact a Site; every Site-dependent result is BLOCKED",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight", help="inspect the environment and the Site without changing anything")
    deploy_cmd = sub.add_parser(
        "deploy", help="converge the extension's configuration on a Site that already has it"
    )
    deploy_cmd.add_argument("--dry-run", action="store_true")
    deploy_cmd.add_argument("--journal", default="evidence/deploy-journal.json")
    verify_cmd = sub.add_parser("verify", help="run the Site-dependent gate checks")
    verify_cmd.add_argument("--gate", default="all")
    evidence_cmd = sub.add_parser("collect-evidence", help="write a report per gate")
    evidence_cmd.add_argument("--out", default="evidence")
    evidence_cmd.add_argument("--gate", default="all")
    rollback_cmd = sub.add_parser("rollback", help="undo an applied deploy, newest first")
    rollback_cmd.add_argument("--journal", default="evidence/deploy-journal.json")
    rollback_cmd.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = config_module.load(args.config)
    except config_module.StagingConfigError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    if args.command in ("verify", "collect-evidence") and args.gate != "all":
        if args.gate not in verify_module.KNOWN_GATES:
            print(
                f"refused: {args.gate} is not a gate this kit knows "
                f"({', '.join(verify_module.KNOWN_GATES)})",
                file=sys.stderr,
            )
            return 2

    environ = os.environ
    openbao = _openbao(environ)
    try:
        operator = _operator(config, args, openbao)
    except OperatorUnavailable as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1

    if args.command == "preflight":
        report = preflight_module.run_preflight(
            config, operator=operator, environ=environ, openbao=openbao
        )
        for check in report.checks:
            print(f"[{'ok' if check.ok else 'FAIL'}] {check.name}: {check.detail}")
        print("preflight:", "ok" if report.ok else "not ok")
        return 0 if report.ok else 1

    if args.command == "deploy":
        try:
            journal = deploy_module.deploy(
                config, operator=operator, journal_path=args.journal, dry_run=args.dry_run
            )
        except deploy_module.ProvisioningRequired as exc:
            print(f"refused: {exc}", file=sys.stderr)
            for command in exc.commands:
                print(f"  operator step: {command}", file=sys.stderr)
            return 1
        except SiteUnavailable as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        for entry in journal.entries:
            print(f"[{entry.state}] {entry.step} -> {entry.method} {entry.detail}".rstrip())
        if args.dry_run:
            print("dry run: nothing was changed")
            return 0
        confirmed = all(entry.state == deploy_module.CONFIRMED for entry in journal.entries)
        return 0 if confirmed else 1

    if args.command == "verify":
        gates = None if args.gate == "all" else (args.gate,)
        results = verify_module.verify_all(config, operator=operator, gates=gates)
        for result in results:
            print(f"{result.gate}: {result.status} {result.reason}".rstrip())
            for check in result.checks:
                print(f"  [{'ok' if check.ok else 'FAIL'}] {check.name}: {check.detail}")
        return 0 if results and all(result.closed for result in results) else 1

    if args.command == "collect-evidence":
        gates = None if args.gate == "all" else (args.gate,)
        results = verify_module.verify_all(config, operator=operator, gates=gates)
        report = evidence_module.build(config, results, operator=operator)
        directory = evidence_module.write(report, args.out)
        print(f"evidence written to {directory}")
        print(f"closed: {', '.join(report.closed) or 'none'}")
        print(f"outstanding: {', '.join(report.outstanding) or 'none'}")
        return 0 if not report.outstanding else 1

    if args.command == "rollback":
        path = Path(args.journal)
        if not path.is_file():
            print(f"refused: no journal at {path}", file=sys.stderr)
            return 1
        try:
            journal = deploy_module.load_journal(path)
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        try:
            undone = deploy_module.rollback(journal, operator=operator, dry_run=args.dry_run)
        except (SiteUnavailable, deploy_module.ProvisioningRequired) as exc:
            print(f"refused: rollback not confirmed: {exc}", file=sys.stderr)
            return 1
        for step in undone:
            print(f"undone: {step}")
        if not undone:
            print("nothing to undo")
        return 0

    return 2  # pragma: no cover - argparse rejects anything else


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
