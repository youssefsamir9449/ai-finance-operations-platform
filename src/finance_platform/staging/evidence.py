"""Evidence: one report per gate, with the status and the checks behind it.

The report is written whether the gate closed or not, because a gate that could not be verified is
evidence too - the honest record is that it was blocked, and why. Nothing in this file decides a status;
it records what `verify` found.

Every report carries its origin, so a reader can tell what produced it. `origin` is `site` only when a
Site answered the questions; a run with no Site records `no-site` and every gate it could not take is
BLOCKED. A double, a canned response or a snapshot loaded from disk never makes a gate CLOSED, so no
report written here can describe a check that did not happen against the deployment it names.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from finance_platform.staging.config import StagingConfig
from finance_platform.staging.verify import GateResult


@dataclass(frozen=True)
class EvidenceReport:
    site: str
    site_name: str
    generated_at: str
    gates: tuple[dict, ...]
    origin: str = "no-site"
    extension: str = ""
    extension_version: str = ""
    prerequisites: tuple[str, ...] = ()

    @property
    def closed(self) -> tuple[str, ...]:
        return tuple(gate["gate"] for gate in self.gates if gate["status"] == "CLOSED")

    @property
    def outstanding(self) -> tuple[str, ...]:
        return tuple(gate["gate"] for gate in self.gates if gate["status"] != "CLOSED")


def build(
    config: StagingConfig,
    results: tuple[GateResult, ...],
    *,
    now: datetime | None = None,
    origin: str = "no-site",
) -> EvidenceReport:
    """Build the report. `origin` says what answered: `site`, or `no-site` for a run without one."""
    if origin not in ("site", "no-site"):
        raise ValueError(f"{origin!r} is not an origin this kit records")
    stamp = (now or datetime.now(tz=timezone.utc)).isoformat()
    return EvidenceReport(
        site=config.site_url,
        site_name=config.site_name,
        generated_at=stamp,
        origin=origin,
        extension=config.extension.name,
        extension_version=config.extension.version,
        prerequisites=_prerequisites(config, results, origin),
        gates=tuple(
            {
                "gate": result.gate,
                "status": result.status,
                "reason": result.reason,
                "checks": [asdict(check) for check in result.checks],
            }
            for result in results
        ),
    )


def _prerequisites(
    config: StagingConfig, results: tuple[GateResult, ...], origin: str
) -> tuple[str, ...]:
    """What a reader has to know before trusting, or before dismissing, the statuses below."""
    notes: list[str] = []
    if origin == "no-site":
        notes.append(
            "no Site answered this run: every gate that needs one is BLOCKED, and none of the "
            "statuses is evidence about a deployment"
        )
    notes.append(
        "the kit verifies an installed extension; installing it is an operator step "
        "(`bench get-app` / `bench install-app`) and is not performed here"
    )
    if config.posting is None:
        notes.append(
            "no posting under test is configured, so C11 and C12 cannot be taken even against a Site"
        )
    if not any(result.closed for result in results):
        notes.append("no gate closed in this run")
    return tuple(notes)


def write(report: EvidenceReport, out_dir: str | Path) -> Path:
    """Write the per-gate reports and a summary, and return the directory they are in."""
    directory = Path(out_dir) / report.generated_at.replace(":", "").replace("+", "_")
    directory.mkdir(parents=True, exist_ok=True)
    for gate in report.gates:
        (directory / f"{gate['gate']}.json").write_text(
            json.dumps(gate, indent=2, sort_keys=True), encoding="utf-8"
        )
    (directory / "summary.md").write_text(_summary(report), encoding="utf-8")
    return directory


def _summary(report: EvidenceReport) -> str:
    lines = [
        f"# Staging verification - {report.site_name}",
        "",
        f"- Site: {report.site}",
        f"- Extension: {report.extension} {report.extension_version}".rstrip(),
        f"- Origin: {report.origin}",
        f"- Generated: {report.generated_at}",
        f"- Closed: {', '.join(report.closed) or 'none'}",
        f"- Outstanding: {', '.join(report.outstanding) or 'none'}",
        "",
        "",
        "## Prerequisites",
        "",
        *(f"- {note}" for note in report.prerequisites),
        "",
        "| Gate | Status | Reason |",
        "| --- | --- | --- |",
    ]
    for gate in report.gates:
        reason = str(gate.get("reason") or "").replace("|", "\\|")
        lines.append(f"| {gate['gate']} | {gate['status']} | {reason or 'checks below'} |")
    lines.append("")
    for gate in report.gates:
        if not gate["checks"]:
            continue
        lines.append(f"## {gate['gate']}")
        lines.append("")
        for check in gate["checks"]:
            mark = "pass" if check["ok"] else "fail"
            lines.append(f"- {check['name']}: {mark} - {check['detail']}")
        lines.append("")
    return "\n".join(lines)
