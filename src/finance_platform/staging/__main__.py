"""`python -m finance_platform.staging <preflight|deploy|verify|collect-evidence|rollback>`.

The command never turns a missing Site into a pass. `preflight` and `deploy` exit non-zero when the Site
cannot be reached, `verify` exits non-zero unless every gate it ran is CLOSED, and `collect-evidence`
writes the reports whether or not they are good news.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from finance_platform.staging import config as config_module
from finance_platform.staging import deploy as deploy_module
from finance_platform.staging import evidence as evidence_module
from finance_platform.staging import preflight as preflight_module
from finance_platform.staging import verify as verify_module
from finance_platform.staging.site import HttpSiteOperator, SecretUnavailable, SiteUnavailable


def _operator(config, args):  # type: ignore[no-untyped-def]
    """The operator for this run, or None when the run has no Site to talk to."""
    if args.offline:
        return None
    key_ref = getattr(args, "key_ref", None) or "env:FINPLAT_STAGING_API_KEY"
    secret_ref = getattr(args, "secret_ref", None) or "env:FINPLAT_STAGING_API_SECRET"
    try:
        return HttpSiteOperator.from_references(
            config.site_url, key_ref=key_ref, secret_ref=secret_ref
        )
    except SecretUnavailable:
        return None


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
    deploy_cmd = sub.add_parser("deploy", help="install the extension and converge permissions")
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
    operator = _operator(config, args)

    if args.command == "preflight":
        report = preflight_module.run_preflight(config, operator=operator)
        for check in report.checks:
            print(f"[{'ok' if check.ok else 'FAIL'}] {check.name}: {check.detail}")
        print("preflight:", "ok" if report.ok else "not ok")
        return 0 if report.ok else 1

    if args.command == "deploy":
        try:
            journal = deploy_module.deploy(
                config, operator=operator, journal_path=args.journal, dry_run=args.dry_run
            )
        except SiteUnavailable as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        for entry in journal.entries:
            state = "applied" if entry.applied else "not applied"
            print(f"[{state}] {entry.step} -> {entry.method} {entry.detail}".rstrip())
        if args.dry_run:
            if operator is None:
                print(
                    "dry run without a Site: the plan assumes the extension is absent, "
                    "so the install step is included"
                )
            print("dry run: nothing was changed")
            return 0
        return 0 if all(entry.applied for entry in journal.entries) else 1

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
        report = evidence_module.build(config, results)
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
        journal = deploy_module.load_journal(path)
        undone = deploy_module.rollback(journal, operator=operator, dry_run=args.dry_run)
        for step in undone:
            print(f"undone: {step}")
        if not undone:
            print("nothing to undo")
        return 0

    return 2  # pragma: no cover - argparse rejects anything else


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
