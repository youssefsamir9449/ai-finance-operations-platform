"""Deploy: idempotent, journalled, reversible.

The kit installs one thing on a Site - the extension the gates call - and asks the Site to make the
integration users' permissions match the configuration. Every step is written to a journal before it is
applied, so a failed run leaves a record of what to undo, and `rollback` walks that journal backwards.

`--dry-run` prints the plan and touches nothing, which is the only mode available without a Site: a
deploy that cannot reach its Site raises rather than reporting success.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from finance_platform.staging.config import StagingConfig
from finance_platform.staging.site import SiteOperator, SiteUnavailable

#: The Site-side methods the kit calls. They are the extension's own, and the extension declares them.
VERSION_METHOD = "version"
INSTALL_METHOD = "install"
REMOVE_METHOD = "remove"
PERMISSIONS_METHOD = "ensure_permissions"


@dataclass(frozen=True)
class Step:
    """One reversible change: what it is called, what it does, and how to undo it."""

    name: str
    method: str
    params: Mapping[str, Any]
    undo: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class JournalEntry:
    step: str
    method: str
    params: Mapping[str, Any]
    undo: Mapping[str, Any] | None
    applied: bool
    detail: str = ""


@dataclass(frozen=True)
class Journal:
    site: str
    extension: str
    entries: tuple[JournalEntry, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "extension": self.extension,
            "entries": [asdict(entry) for entry in self.entries],
        }


def plan(config: StagingConfig, *, installed_version: str | None) -> tuple[Step, ...]:
    """The steps this configuration needs, given what the Site already has.

    It is deterministic and it is idempotent: an extension already at the declared version is not
    installed again, and the permission step is always run because it converges rather than toggles.
    """
    extension = config.extension
    steps: list[Step] = []
    if installed_version != extension.version:
        steps.append(
            Step(
                name=f"install:{extension.name}",
                method=f"{extension.name}.{INSTALL_METHOD}",
                params={"version": extension.version},
                undo={"method": f"{extension.name}.{REMOVE_METHOD}", "params": {"name": extension.name}},
            )
        )
    steps.append(
        Step(
            name="permissions",
            method=f"{extension.name}.{PERMISSIONS_METHOD}",
            params={
                "users": [
                    {"user": user.name, "roles": list(user.roles)} for user in config.users
                ],
                "companies": [company.name for company in config.companies],
            },
            # The permission step converges to the configuration, so undoing it is a no-op that the
            # journal still records: a rollback that silently skipped it would leave roles nobody
            # could explain.
            undo={"method": f"{extension.name}.{PERMISSIONS_METHOD}", "params": {"restore": True}},
        )
    )
    return tuple(steps)


def deploy(
    config: StagingConfig,
    *,
    operator: SiteOperator | None,
    journal_path: str | Path | None = None,
    dry_run: bool = False,
) -> Journal:
    """Apply the plan, or return it unapplied for a dry run."""
    if operator is None:
        if not dry_run:
            raise SiteUnavailable(
                "no Site operator was configured, so nothing was deployed and nothing is claimed"
            )
        return Journal(
            site=config.site_url,
            extension=config.extension.name,
            entries=tuple(
                JournalEntry(
                    step=step.name,
                    method=step.method,
                    params=dict(step.params),
                    undo=dict(step.undo) if step.undo else None,
                    applied=False,
                    detail="dry run",
                )
                for step in plan(config, installed_version=None)
            ),
        )

    facts = operator.probe()
    steps = plan(config, installed_version=facts.app_versions.get(config.extension.name))
    if dry_run:
        # A dry run may read the Site to find out what it needs. It may not change it, and it leaves no
        # journal behind: a journal records what happened, and nothing happened.
        return Journal(
            site=config.site_url,
            extension=config.extension.name,
            entries=tuple(
                JournalEntry(
                    step=step.name,
                    method=step.method,
                    params=dict(step.params),
                    undo=dict(step.undo) if step.undo else None,
                    applied=False,
                    detail="dry run",
                )
                for step in steps
            ),
        )
    entries: list[JournalEntry] = []
    for step in steps:
        try:
            operator.call(step.method, params=step.params)
        except SiteUnavailable as exc:
            entries.append(
                JournalEntry(
                    step=step.name,
                    method=step.method,
                    params=dict(step.params),
                    undo=dict(step.undo) if step.undo else None,
                    applied=False,
                    detail=str(exc),
                )
            )
            _write_journal(config, entries, journal_path)
            raise
        entries.append(
            JournalEntry(
                step=step.name,
                method=step.method,
                params=dict(step.params),
                undo=dict(step.undo) if step.undo else None,
                applied=True,
            )
        )
    journal = Journal(site=config.site_url, extension=config.extension.name, entries=tuple(entries))
    _write_journal(config, entries, journal_path)
    return journal


def rollback(
    journal: Journal, *, operator: SiteOperator | None, dry_run: bool = False
) -> list[str]:
    """Undo the applied steps, newest first. Returns what was undone, in order."""
    undone: list[str] = []
    for entry in reversed(journal.entries):
        if not entry.applied or not entry.undo:
            continue
        method = str(entry.undo.get("method") or "")
        params = entry.undo.get("params") or {}
        if dry_run or operator is None:
            undone.append(f"{entry.step} -> {method} (not sent)")
            continue
        operator.call(method, params=params)
        undone.append(f"{entry.step} -> {method}")
    return undone


def load_journal(path: str | Path) -> Journal:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = tuple(
        JournalEntry(
            step=str(entry["step"]),
            method=str(entry["method"]),
            params=dict(entry.get("params") or {}),
            undo=entry.get("undo"),
            applied=bool(entry.get("applied")),
            detail=str(entry.get("detail") or ""),
        )
        for entry in raw.get("entries", [])
    )
    return Journal(site=str(raw.get("site") or ""), extension=str(raw.get("extension") or ""), entries=entries)


def _write_journal(
    config: StagingConfig, entries: list[JournalEntry], journal_path: str | Path | None
) -> None:
    if journal_path is None:
        return
    path = Path(journal_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    journal = Journal(
        site=config.site_url, extension=config.extension.name, entries=tuple(entries)
    )
    path.write_text(json.dumps(journal.to_json(), indent=2, sort_keys=True), encoding="utf-8")
