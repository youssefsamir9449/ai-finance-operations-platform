"""Evidence reports with provenance derived from the authenticated Site transport."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from finance_platform.staging.config import StagingConfig
from finance_platform.staging.site import (
    HttpSiteOperator,
    SiteOperator,
    is_authenticated_live_site,
)
from finance_platform.staging.verify import GateResult

#: The origin a report carries only when the concrete HTTP operator probed the configured Site.
LIVE_SITE_ORIGIN: str = "site"


@dataclass(frozen=True)
class EvidenceReport:
    site: str
    site_name: str
    generated_at: str
    gates: tuple[dict[str, Any], ...]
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
    operator: SiteOperator | None = None,
    now: datetime | None = None,
) -> EvidenceReport:
    """Derive origin; callers cannot label a double or an offline run as a Site."""
    origin: str
    if operator is None:
        origin = "no-site"
    elif type(operator) is HttpSiteOperator and operator._client is None:
        origin = (
            LIVE_SITE_ORIGIN
            if is_authenticated_live_site(
                operator,
                site_url=config.site_url,
                frappe_major=config.frappe_major,
                extension=config.extension.name,
                extension_version=config.extension.version,
            )
            else "no-site"
        )
    else:
        origin = "test-double"

    for result in results:
        if result.status == "CLOSED" and (
            origin != LIVE_SITE_ORIGIN or result.origin != LIVE_SITE_ORIGIN
        ):
            raise ValueError(
                f"{result.gate} cannot be reported CLOSED without authenticated live Site evidence"
            )
        if result.origin != origin and result.origin != "not-applicable":
            raise ValueError(
                f"{result.gate} provenance ({result.origin}) contradicts evidence source ({origin})"
            )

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
                "origin": result.origin,
                "checks": [asdict(check) for check in result.checks],
            }
            for result in results
        ),
    )


def _prerequisites(
    config: StagingConfig, results: tuple[GateResult, ...], origin: str
) -> tuple[str, ...]:
    notes: list[str] = []
    if origin == "no-site":
        notes.append(
            "no Site answered this run: every Site-dependent gate is BLOCKED and no status is evidence "
            "about a deployment"
        )
    elif origin == "test-double":
        notes.append(
            "a test double or injected transport answered this run: its responses are not Site evidence "
            "and cannot close a Site-dependent gate"
        )
    notes.append(
        "the kit verifies an installed extension; installing it is an operator step "
        "(`bench get-app` / `bench install-app`) and is not performed here"
    )
    if config.posting is None:
        notes.append("no posting under test is configured, so C11 and C12 cannot be taken")
    notes.append(
        "C11 remains BLOCKED until an authoritative durable approval record can be bound to the exact "
        "posting; a filesystem snapshot is not approval evidence"
    )
    if not any(result.closed for result in results):
        notes.append("no gate closed in this run")
    return tuple(notes)


def write(report: EvidenceReport, out_dir: str | Path) -> Path:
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
        "## Prerequisites",
        "",
        *(f"- {note}" for note in report.prerequisites),
        "",
        "| Gate | Status | Origin | Reason |",
        "| --- | --- | --- | --- |",
    ]
    for gate in report.gates:
        reason = str(gate.get("reason") or "").replace("|", "\\|")
        lines.append(
            f"| {gate['gate']} | {gate['status']} | {gate.get('origin', 'unknown')} | "
            f"{reason or 'checks below'} |"
        )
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
