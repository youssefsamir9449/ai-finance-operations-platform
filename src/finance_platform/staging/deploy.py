"""Deploy: converge the Site's configuration, journal every attempt, and be able to undo it.

Two things this module deliberately does not do.

It does not install the extension. A Site API call cannot put Python on a Bench: the app is installed by
an operator with `bench get-app` and `bench --site ... install-app`, and this module verifies that it
happened. When it has not, `deploy` raises `ProvisioningRequired` with the exact commands, because a kit
that "installed" an app by writing a row would report a deployment that never happened.

It does not treat a request that was sent as a step that succeeded. Each step is journalled as
`attempted` before the call, and confirmed only after the Site's state has been read back and compared
with what was asked for. A call that fails ambiguously leaves the step `uncertain`, which is a state a
rollback reconciles rather than a state that is retried.

The journal is written atomically, so an interrupted run leaves either the previous journal or the new
one, never half of either.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, cast

from finance_platform.staging.config import (
    ASSIGNABLE_ROLES,
    StagingConfig,
    extension_api_method,
)
from finance_platform.staging.site import SiteFacts, SiteOperator, SiteUnavailable

#: The one step a deployment applies. The app is provisioned by an operator, not by this kit; what is
#: left is the configuration the app converges.
APPLY_PERMISSIONS = "apply_permissions"
RESTORE_STATE = "restore_state"

#: What a journal entry may be. `attempted` is written before the call, `confirmed` only after the Site
#: was read back, and `uncertain` means the call failed in a way that does not say whether it happened.
ATTEMPTED = "attempted"
CONFIRMED = "confirmed"
UNCERTAIN = "uncertain"
FAILED = "failed"

ENTRY_STATES = (ATTEMPTED, CONFIRMED, UNCERTAIN, FAILED)

#: The steps a rollback may undo, and the method each one undoes with.
UNDO_METHODS = {APPLY_PERMISSIONS: RESTORE_STATE}


def _payload(answer: Any) -> Mapping[str, Any]:
    """A validated answer, read as a JSON object."""
    return cast("Mapping[str, Any]", answer)


def _rows(value: Any) -> list[object]:
    """A validated answer, read as a JSON list."""
    return cast("list[object]", value)


class ProvisioningRequired(Exception):
    """The app is not on the Bench, so there is nothing for this kit to configure.

    A Frappe application is installed by an operator, not by a REST call. The message carries the exact
    commands so the operator does not have to guess them.
    """

    def __init__(self, extension: str, version: str, detail: str) -> None:
        self.extension = extension
        self.version = version
        self.detail = detail
        self.commands = (
            f"bench get-app {extension} <path-to-deploy/site-extension>",
            f"bench --site <site> install-app {extension}",
            f"bench --site <site> migrate",
        )
        super().__init__(
            f"{detail}. A Site cannot install its own application: an operator has to run "
            + "; ".join(self.commands)
            + f", then confirm the Site reports {extension} {version}"
        )


@dataclass(frozen=True)
class Step:
    """One reversible change: what it is called, what it sends, and how it is verified."""

    name: str
    method: str
    params: Mapping[str, Any]

    @property
    def undo(self) -> str:
        return UNDO_METHODS[self.name]


@dataclass(frozen=True)
class JournalEntry:
    step: str
    method: str
    params: Mapping[str, Any]
    state: str
    detail: str = ""
    verified_by: str = ""
    readback: Mapping[str, Any] = field(default_factory=dict[str, Any])
    changes: Mapping[str, Any] = field(default_factory=dict[str, Any])


@dataclass(frozen=True)
class Journal:
    site: str
    extension: str
    extension_version: str
    entries: tuple[JournalEntry, ...] = ()
    #: The state the Site was in before the first step, so a rollback restores rather than guesses.
    snapshot: Mapping[str, Any] = field(default_factory=dict[str, Any])
    snapshot_version: int = 2

    def to_json(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "extension": self.extension,
            "extension_version": self.extension_version,
            "snapshot_version": self.snapshot_version,
            "snapshot": dict(self.snapshot),
            "entries": [asdict(entry) for entry in self.entries],
        }

    def with_entry(self, entry: JournalEntry) -> "Journal":
        """The journal with `entry` appended, or replacing an earlier entry for the same step."""
        entries = tuple(existing for existing in self.entries if existing.step != entry.step)
        return Journal(
            site=self.site,
            extension=self.extension,
            extension_version=self.extension_version,
            entries=(*entries, entry),
            snapshot=self.snapshot,
            snapshot_version=self.snapshot_version,
        )


def _flag_is(value: Any, expected: int) -> bool:
    return isinstance(value, (int, bool)) and value in (0, 1) and value == expected


def users_argument(config: StagingConfig) -> list[dict[str, Any]]:
    """The users the extension converges, in the shape its methods take."""
    return [
        {
            "user": user.name,
            "roles": list(user.roles),
            "companies": [company.name for company in config.companies],
        }
        for user in config.users
    ]


def plan(config: StagingConfig) -> tuple[Step, ...]:
    """The steps this configuration needs. There is one, and it is not an installation."""
    return (
        Step(
            name=APPLY_PERMISSIONS,
            method=extension_api_method(config.extension.name, "apply_permissions"),
            params={"users": json.dumps(users_argument(config))},
        ),
    )


def require_provisioned(config: StagingConfig, facts: SiteFacts) -> None:
    """Refuse unless the Site reports the app at the version the configuration pins."""
    installed = facts.version_of(config.extension.name)
    if installed is None:
        raise ProvisioningRequired(
            config.extension.name,
            config.extension.version,
            f"the Site does not report {config.extension.name}, so the app is not installed there",
        )
    if installed != config.extension.version:
        raise ProvisioningRequired(
            config.extension.name,
            config.extension.version,
            f"the Site reports {config.extension.name} {installed}, and this configuration pins "
            f"{config.extension.version}",
        )


def deploy(
    config: StagingConfig,
    *,
    operator: SiteOperator | None,
    journal_path: str | Path | None = None,
    dry_run: bool = False,
) -> Journal:
    """Converge the configuration, or print the plan. Never reports a step it did not verify."""
    if dry_run:
        journal = Journal(
            site=config.site_url,
            extension=config.extension.name,
            extension_version=config.extension.version,
            entries=tuple(
                JournalEntry(
                    step=step.name,
                    method=step.method,
                    params=dict(step.params),
                    state=ATTEMPTED,
                    detail="dry run: not sent",
                )
                for step in plan(config)
            ),
        )
        return journal
    if operator is None:
        raise SiteUnavailable(
            "no Site operator was configured, so nothing was deployed and nothing is claimed"
        )

    facts = operator.probe()
    require_provisioned(config, facts)

    snapshot = _capture_state(operator, config)
    journal = Journal(
        site=config.site_url,
        extension=config.extension.name,
        extension_version=config.extension.version,
        snapshot=snapshot,
    )
    for step in plan(config):
        journal = _apply_step(operator, config, journal, step, journal_path)
    _write_journal(journal, journal_path)
    return journal


def _capture_state(operator: SiteOperator, config: StagingConfig) -> dict[str, Any]:
    """What the users' roles and Company permissions are now, before anything changes."""
    answer = operator.call(
        extension_api_method(config.extension.name, "user_state"),
        params={"users": json.dumps(users_argument(config))},
    )
    expected_users = {user.name for user in config.users}
    if not isinstance(answer, Mapping) or set(_payload(answer)) != expected_users:
        raise SiteUnavailable(
            "the Site did not return the exact integration-user state set, so a rollback could not restore it"
        )
    snapshot: dict[str, Any] = {}
    permission_names: set[str] = set()
    for user, raw_state in _payload(answer).items():
        if not isinstance(raw_state, Mapping) or set(_payload(raw_state)) != {
            "roles",
            "company_permissions",
        }:
            raise SiteUnavailable(f"the Site returned malformed state for {user}")
        state = cast("Mapping[str, Any]", raw_state)
        roles = _payload(state).get("roles")
        permissions = _payload(state).get("company_permissions")
        role_names = _rows(roles) if isinstance(roles, list) else None
        if (
            role_names is None
            or not all(isinstance(role, str) and role for role in role_names)
            or len(role_names) != len(set(role_names))
        ):
            raise SiteUnavailable(f"the Site returned malformed or duplicate roles for {user}")
        unsupported = sorted(set(cast("list[str]", role_names)) - ASSIGNABLE_ROLES)
        if unsupported:
            raise SiteUnavailable(
                f"{user} has baseline roles outside the restorable extension allowlist {unsupported}; "
                "no deployment changes were applied"
            )
        if not isinstance(permissions, list):
            raise SiteUnavailable(f"the Site returned no complete Company permission rows for {user}")
        for raw_row in _rows(permissions):
            if not isinstance(raw_row, Mapping) or set(_payload(raw_row)) != {
                "name", "user", "allow", "for_value", "apply_to_all_doctypes",
                "applicable_for", "is_default", "hide_descendants",
            }:
                raise SiteUnavailable(f"the Site returned an incomplete Company permission snapshot for {user}")
            row = cast("Mapping[str, Any]", raw_row)
            if (
                _payload(row).get("user") != user
                or _payload(row).get("allow") != "Company"
                or not isinstance(_payload(row).get("name"), str)
                or not _payload(row).get("name")
                or not isinstance(_payload(row).get("for_value"), str)
                or not _payload(row).get("for_value")
            ):
                raise SiteUnavailable(f"the Site returned a foreign or unidentified permission row for {user}")
            if row["name"] in permission_names:
                raise SiteUnavailable("the Site returned duplicate permission identities across integration users")
            permission_names.add(str(_payload(row)["name"]))
            if any(
                not (_flag_is(_payload(row).get(field), 0) or _flag_is(_payload(row).get(field), 1))
                for field in ("apply_to_all_doctypes", "is_default", "hide_descendants")
            ):
                raise SiteUnavailable(f"the Site returned invalid permission flags for {user}")
            if _payload(row).get("applicable_for") not in (None, "") and not isinstance(_payload(row).get("applicable_for"), str):
                raise SiteUnavailable(f"the Site returned invalid DocType applicability for {user}")
        snapshot[str(user)] = {
            "roles": sorted(cast("list[str]", role_names)),
            "company_permissions": [
                dict(cast("Mapping[str, Any]", item)) for item in _rows(permissions)
            ],
        }
    return snapshot


def _apply_step(
    operator: SiteOperator,
    config: StagingConfig,
    journal: Journal,
    step: Step,
    journal_path: str | Path | None,
) -> Journal:
    """Journal the intent, send the call, then confirm it from the Site's own state."""
    intent = JournalEntry(
        step=step.name, method=step.method, params=dict(step.params), state=ATTEMPTED
    )
    journal = journal.with_entry(intent)
    _write_journal(journal, journal_path)
    try:
        mutation_answer = operator.call(step.method, params=dict(step.params))
    except SiteUnavailable as exc:
        # The request may have reached the Site and completed there. That is not a failure this kit
        # may treat as "nothing happened", so the step is recorded as uncertain and reconciliation is
        # the only way forward.
        journal = journal.with_entry(
            JournalEntry(
                step=step.name,
                method=step.method,
                params=dict(step.params),
                state=UNCERTAIN,
                detail=str(exc),
            )
        )
        _write_journal(journal, journal_path)
        raise
    verified, detail, uncertain, readback = _verify_step(
        operator, config, step, mutation_answer=mutation_answer
    )
    journal = journal.with_entry(
        JournalEntry(
            step=step.name,
            method=step.method,
            params=dict(step.params),
            state=CONFIRMED if verified else (UNCERTAIN if uncertain else FAILED),
            detail=detail,
            verified_by="user_state + isolation read-back",
            readback=readback,
            changes=_permission_changes(journal.snapshot, readback),
        )
    )
    _write_journal(journal, journal_path)
    if not verified:
        raise SiteUnavailable(f"{step.name} was sent but the Site does not show it: {detail}")
    return journal


def _verify_step(
    operator: SiteOperator,
    config: StagingConfig,
    step: Step,
    *,
    mutation_answer: Any,
) -> tuple[bool, str, bool, Mapping[str, Any]]:
    """Read roles and complete Company permission rows back from the Site."""
    if step.name != APPLY_PERMISSIONS:
        return False, f"{step.name} has no verification this kit knows", False, {}
    users = users_argument(config)
    state: Any = {}
    try:
        state = operator.call(
            extension_api_method(config.extension.name, "user_state"),
            params={"users": json.dumps(users)},
        )
        isolation = operator.call(
            extension_api_method(config.extension.name, "isolation"),
            params={"users": json.dumps(users)},
        )
    except SiteUnavailable as exc:
        observed: Mapping[str, Any] = _payload(state) if isinstance(state, Mapping) else {}
        return False, f"the Site read-back could not be completed: {exc}", True, observed

    expected_names = {user.name for user in config.users}
    if not isinstance(state, Mapping) or set(_payload(state)) != expected_names:
        return False, "the Site user_state response has missing or unexpected users", True, {}
    if (
        not isinstance(isolation, Mapping)
        or set(_payload(isolation)) != {"isolated", "per_user"}
        or not isinstance(_payload(isolation).get("isolated"), bool)
        or not isinstance(_payload(isolation).get("per_user"), Mapping)
        or set(_payload(isolation)["per_user"]) != expected_names
    ):
        return (
            False,
            "the Site isolation response is malformed or has missing users",
            True,
            _payload(state),
        )

    problems: list[str] = []
    unverifiable = False
    expected_order = [user.name for user in config.users]
    if (
        not isinstance(mutation_answer, Mapping)
        or set(_payload(mutation_answer)) != {"applied", "state"}
        or _payload(mutation_answer).get("applied") != expected_order
        or not isinstance(_payload(mutation_answer).get("state"), Mapping)
        or set(_payload(mutation_answer)["state"]) != expected_names
    ):
        problems.append("apply_permissions returned a malformed or incomplete response")
    expected_companies = {company.name for company in config.companies}
    permission_fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    for configured in config.users:
        raw_actual = _payload(state)[configured.name]
        if not isinstance(raw_actual, Mapping) or set(_payload(raw_actual)) != {
            "roles",
            "company_permissions",
        }:
            problems.append(f"{configured.name}: malformed user state")
            unverifiable = True
            continue
        actual = cast("Mapping[str, Any]", raw_actual)
        roles = actual.get("roles")
        permissions = actual.get("company_permissions")
        role_names = _rows(roles) if isinstance(roles, list) else None
        if (
            role_names is None
            or not all(isinstance(role, str) and role for role in role_names)
            or len(role_names) != len(set(role_names))
        ):
            problems.append(f"{configured.name}: malformed role read-back")
            unverifiable = True
        elif set(cast("list[str]", role_names)) != set(configured.roles) or len(
            role_names
        ) != len(configured.roles):
            problems.append(
                f"{configured.name}: roles expected {sorted(configured.roles)}, "
                f"found {sorted(cast('list[str]', role_names))}"
            )
        if not isinstance(permissions, list):
            problems.append(f"{configured.name}: missing Company permission read-back")
            unverifiable = True
            continue
        companies: list[str] = []
        for raw_row in _rows(permissions):
            if not isinstance(raw_row, Mapping) or set(_payload(raw_row)) != permission_fields:
                problems.append(f"{configured.name}: incomplete Company permission row")
                unverifiable = True
                continue
            row = cast("Mapping[str, Any]", raw_row)
            if (
                not isinstance(_payload(row).get("name"), str)
                or not _payload(row).get("name")
                or not isinstance(_payload(row).get("for_value"), str)
                or not _payload(row).get("for_value")
                or any(
                    not (_flag_is(_payload(row).get(field), 0) or _flag_is(_payload(row).get(field), 1))
                    for field in ("apply_to_all_doctypes", "is_default", "hide_descendants")
                )
            ):
                problems.append(f"{configured.name}: malformed Company permission identity or flags")
                unverifiable = True
            company = str(_payload(row).get("for_value") or "")
            companies.append(company)
            if (
                _payload(row).get("user") != configured.name
                or _payload(row).get("allow") != "Company"
                or not _flag_is(_payload(row).get("apply_to_all_doctypes"), 1)
                or _payload(row).get("applicable_for") not in (None, "")
                or not _flag_is(_payload(row).get("is_default"), 0)
                or not _flag_is(_payload(row).get("hide_descendants"), 1)
                or not _payload(row).get("name")
            ):
                problems.append(f"{configured.name}: Company permission for {company} is not canonical")
        if set(companies) != expected_companies or len(companies) != len(expected_companies):
            problems.append(
                f"{configured.name}: Companies expected {sorted(expected_companies)}, found {sorted(companies)}"
            )
        raw_report = _payload(_payload(isolation)["per_user"])[configured.name]
        required_report = {
            "ok", "expected", "actual", "missing", "unexpected", "duplicates", "invalid"
        }
        if not isinstance(raw_report, Mapping) or set(_payload(raw_report)) != required_report:
            problems.append(f"{configured.name}: the Site isolation result has an invalid schema")
            unverifiable = True
        else:
            report = cast("Mapping[str, Any]", raw_report)
            if not isinstance(_payload(report).get("ok"), bool):
                problems.append(f"{configured.name}: the Site isolation result has no boolean status")
            list_fields = ("expected", "actual", "missing", "unexpected", "duplicates", "invalid")
            if not isinstance(_payload(report).get("ok"), bool) or any(
                not isinstance(_payload(report).get(field), list) for field in list_fields
            ):
                problems.append(f"{configured.name}: the Site isolation result has invalid field types")
                unverifiable = True
            else:
                if any(
                    not isinstance(value, str)
                    for field in ("missing", "unexpected", "duplicates", "invalid")
                    for value in report[field]
                ):
                    problems.append(f"{configured.name}: the Site isolation details are malformed")
                    unverifiable = True
                expected_rows = report["expected"]
                expected_fields = {
                    "user", "allow", "for_value", "apply_to_all_doctypes",
                    "applicable_for", "is_default", "hide_descendants",
                }
                if not all(
                    isinstance(row, Mapping) and set(_payload(row)) == expected_fields
                    for row in _rows(expected_rows)
                ):
                    problems.append(f"{configured.name}: expected permission rows are malformed")
                    unverifiable = True
                else:
                    expected_values = {str(_payload(row).get("for_value") or "") for row in _rows(expected_rows)}
                    if expected_values != expected_companies or len(expected_rows) != len(expected_companies):
                        problems.append(f"{configured.name}: expected Company permission set is wrong")
                        unverifiable = True
                    if any(
                        _payload(row).get("user") != configured.name
                        or _payload(row).get("allow") != "Company"
                        or not _flag_is(_payload(row).get("apply_to_all_doctypes"), 1)
                        or _payload(row).get("applicable_for") not in (None, "")
                        or not _flag_is(_payload(row).get("is_default"), 0)
                        or not _flag_is(_payload(row).get("hide_descendants"), 1)
                        for row in _rows(expected_rows)
                    ):
                        problems.append(f"{configured.name}: expected permission behavior is not canonical")
                        unverifiable = True
                if report["actual"] != permissions:
                    problems.append(f"{configured.name}: isolation and user_state permission rows disagree")
                    unverifiable = True
                calculated_ok = (
                    set(companies) == expected_companies
                    and len(companies) == len(expected_companies)
                    and not any(_payload(report)[field] for field in ("missing", "unexpected", "duplicates", "invalid"))
                )
                if report["ok"] is not calculated_ok:
                    problems.append(f"{configured.name}: isolation status contradicts its details")
                    unverifiable = True
                if _payload(report).get("ok") is not True:
                    problems.append(f"{configured.name}: the Site isolation result is not successful")

        if isinstance(mutation_answer, Mapping) and isinstance(
            _payload(mutation_answer).get("state"), Mapping
        ):
            if _payload(_payload(mutation_answer)["state"]).get(configured.name) != actual:
                problems.append(f"{configured.name}: apply response and read-back state disagree")

    if _payload(isolation)["isolated"] is not all(
        isinstance(_payload(_payload(isolation)["per_user"]).get(name), Mapping)
        and _payload(_payload(_payload(isolation)["per_user"])[name]).get("ok") is True
        for name in expected_names
    ):
        problems.append("the Site isolation summary contradicts per-user results")
        unverifiable = True
    if problems:
        return False, "; ".join(problems), unverifiable, _payload(state)
    return (
        True,
        "roles and exact global Company permissions match for every configured user",
        False,
        _payload(state),
    )


def _permission_changes(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, Any]:
    """Record permission identities only when the entire post-change read-back is usable."""
    if set(before) != set(after):
        return {}
    permission_fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    seen_permission_names: set[str] = set()
    for user, raw_state in _payload(after).items():
        if (
            not isinstance(raw_state, Mapping)
            or set(_payload(raw_state)) != {"roles", "company_permissions"}
            or not isinstance(_payload(raw_state).get("roles"), list)
            or not all(isinstance(role, str) and role for role in _rows(_payload(raw_state)["roles"]))
            or len(_payload(raw_state)["roles"]) != len(set(_rows(_payload(raw_state)["roles"])))
            or not isinstance(_payload(raw_state).get("company_permissions"), list)
        ):
            return {}
        state = cast("Mapping[str, Any]", raw_state)
        for row in _rows(state["company_permissions"]):
            if (
                not isinstance(row, Mapping)
                or set(_payload(row)) != permission_fields
                or _payload(row).get("user") != user
                or _payload(row).get("allow") != "Company"
                or not isinstance(_payload(row).get("name"), str)
                or not _payload(row).get("name")
                or not isinstance(_payload(row).get("for_value"), str)
                or not _payload(row).get("for_value")
                or row["name"] in seen_permission_names
                or any(
                    not (_flag_is(_payload(row).get(field), 0) or _flag_is(_payload(row).get(field), 1))
                    for field in ("apply_to_all_doctypes", "is_default", "hide_descendants")
                )
            ):
                return {}
            seen_permission_names.add(_payload(row)["name"])

    changes: dict[str, Any] = {}
    for user in sorted(before):
        old_state = before[user]
        new_state = after[user]
        old_roles = sorted(str(role) for role in _rows(old_state.get("roles") or []))
        new_roles = sorted(str(role) for role in _rows(new_state.get("roles") or []))
        old_permissions = old_state.get("company_permissions")
        new_permissions = new_state.get("company_permissions")
        old_rows = {
            str(_payload(row)["name"]): dict(cast("Mapping[str, Any]", row))
            for row in _rows(old_permissions)
            if isinstance(row, Mapping) and _payload(row).get("name")
        }
        new_rows = {
            str(_payload(row)["name"]): dict(cast("Mapping[str, Any]", row))
            for row in _rows(new_permissions)
            if isinstance(row, Mapping) and _payload(row).get("name")
        }
        created = [new_rows[name] for name in sorted(set(new_rows) - set(old_rows))]
        removed = [old_rows[name] for name in sorted(set(old_rows) - set(new_rows))]
        changed = [
            {"before": old_rows[name], "after": new_rows[name]}
            for name in sorted(set(old_rows) & set(new_rows))
            if old_rows[name] != new_rows[name]
        ]
        if old_roles != new_roles or created or removed or changed:
            changes[user] = {
                "roles": {
                    "before": old_roles,
                    "after": new_roles,
                    "added": sorted(set(new_roles) - set(old_roles)),
                    "removed": sorted(set(old_roles) - set(new_roles)),
                },
                "company_permissions": {
                    "created": created,
                    "removed": removed,
                    "changed": changed,
                },
            }
    return changes


def _validate_user_state_map(
    state: Any, expected_users: set[str], *, label: str
) -> dict[str, dict[str, Any]]:
    """Validate a complete roles + full Company permission read-back without inventing state."""
    permission_fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    if not isinstance(state, Mapping) or set(_payload(state)) != expected_users:
        raise ValueError(f"{label} does not contain the exact integration-user set")

    permission_names: set[str] = set()
    normalized: dict[str, dict[str, Any]] = {}
    for user in sorted(expected_users):
        raw_user_state = _payload(state)[user]
        if not isinstance(raw_user_state, Mapping) or set(_payload(raw_user_state)) != {
            "roles",
            "company_permissions",
        }:
            raise ValueError(f"{label} for {user} is missing roles or Company permission rows")
        user_state = cast("Mapping[str, Any]", raw_user_state)
        roles = user_state["roles"]
        rows = user_state["company_permissions"]
        role_names = _rows(roles) if isinstance(roles, list) else None
        if (
            role_names is None
            or not all(isinstance(role, str) and role for role in role_names)
            or len(role_names) != len(set(role_names))
            or cast("list[str]", role_names) != sorted(cast("list[str]", role_names))
            or set(cast("list[str]", role_names)) - ASSIGNABLE_ROLES
        ):
            raise ValueError(f"{label} for {user} contains malformed or unrestorable roles")
        if not isinstance(rows, list):
            raise ValueError(f"{label} for {user} lacks a Company permission list")
        copied_rows: list[Mapping[str, Any]] = []
        for raw_row in _rows(rows):
            if not isinstance(raw_row, Mapping) or set(_payload(raw_row)) != permission_fields:
                raise ValueError(f"{label} for {user} contains an incomplete Company permission row")
            row = cast("Mapping[str, Any]", raw_row)
            if (
                _payload(row).get("user") != user
                or _payload(row).get("allow") != "Company"
                or not isinstance(_payload(row).get("name"), str)
                or not _payload(row).get("name")
                or not isinstance(_payload(row).get("for_value"), str)
                or not _payload(row).get("for_value")
            ):
                raise ValueError(f"{label} for {user} contains a foreign or unidentified permission row")
            if row["name"] in permission_names:
                raise ValueError(f"{label} contains duplicate User Permission identities")
            permission_names.add(str(row["name"]))
            if any(
                not (_flag_is(_payload(row).get(field), 0) or _flag_is(_payload(row).get(field), 1))
                for field in ("apply_to_all_doctypes", "is_default", "hide_descendants")
            ):
                raise ValueError(f"{label} for {user} contains invalid permission behavior flags")
            if _payload(row).get("applicable_for") not in (None, "") and not isinstance(_payload(row).get("applicable_for"), str):
                raise ValueError(f"{label} for {user} contains invalid DocType applicability")
            copied_rows.append(dict(row))
        if [_payload(row)["name"] for row in copied_rows] != sorted(
            _payload(row)["name"] for row in copied_rows
        ):
            raise ValueError(f"{label} for {user} has non-canonical permission row order")
        normalized[user] = {
            "roles": list(cast("list[str]", role_names)),
            "company_permissions": copied_rows,
        }
    return normalized


def rollback(
    journal: Journal, *, operator: SiteOperator | None, dry_run: bool = False
) -> list[str]:
    """Restore only from a confirmed post-deployment state, using Site-side compare-and-swap."""
    _validate_journal(journal)
    if dry_run:
        return [f"{APPLY_PERMISSIONS} -> {RESTORE_STATE} (not sent)"]
    if operator is None:
        raise SiteUnavailable(
            "no Site operator was available, so the rollback was not performed and is not claimed"
        )
    facts = operator.probe()
    if facts.site.rstrip("/") != journal.site.rstrip("/"):
        raise SiteUnavailable(
            f"the journal was written for {journal.site}, and this operator talks to {facts.site}"
        )
    installed = facts.version_of(journal.extension)
    if installed != journal.extension_version:
        raise ProvisioningRequired(
            journal.extension,
            journal.extension_version,
            f"the Site reports {journal.extension} {installed or 'not at all'}, and the journal was "
            f"written against {journal.extension_version}",
        )

    expected_users = set(journal.snapshot)
    users = _snapshot_users(journal.snapshot)
    latest = journal.entries[-1] if journal.entries else None
    if latest is None or latest.step != APPLY_PERMISSIONS or latest.state != CONFIRMED:
        # An attempted, failed or uncertain request has no trustworthy post-deployment baseline.
        # Reconcile it without writing. Only an already-restored original state is safe to accept.
        try:
            current_answer = operator.call(
                extension_api_method(journal.extension, "user_state"),
                params={"users": json.dumps(users)},
            )
            current = _validate_user_state_map(
                current_answer, expected_users, label="the current Site reconciliation read-back"
            )
        except ValueError as exc:
            raise SiteUnavailable(
                f"automatic rollback refused because the uncertain journal could not be reconciled: {exc}"
            ) from exc
        if current == journal.snapshot:
            return [
                f"{APPLY_PERMISSIONS} -> {RESTORE_STATE}: the original state is already present; "
                "no mutation was sent"
            ]
        raise SiteUnavailable(
            "automatic rollback refused: the journal has no confirmed post-deployment read-back "
            "(latest state is "
            f"{latest.state if latest else 'missing'}); the Site differs from the original snapshot. "
            "Inspect and reconcile the Site manually; no restore request was sent."
        )

    expected_current = _validate_user_state_map(
        latest.readback,
        expected_users,
        label="the confirmed post-deployment journal read-back",
    )
    restore_answer = operator.call(
        extension_api_method(journal.extension, "restore_state"),
        params={
            "state": json.dumps(dict(journal.snapshot), sort_keys=True),
            "expected_current": json.dumps(expected_current, sort_keys=True),
        },
    )
    restored = operator.call(
        extension_api_method(journal.extension, "user_state"),
        params={"users": json.dumps(users)},
    )
    try:
        independent_readback = _validate_user_state_map(
            restored, expected_users, label="the independent rollback read-back"
        )
    except ValueError as exc:
        raise SiteUnavailable(f"the Site returned malformed state after rollback: {exc}") from exc

    if (
        not isinstance(restore_answer, Mapping)
        or set(_payload(restore_answer)) != {"restored"}
        or not isinstance(_payload(restore_answer).get("restored"), Mapping)
        or set(_payload(_payload(restore_answer)["restored"])) != expected_users
    ):
        raise SiteUnavailable("the Site returned an incomplete or malformed rollback response")
    try:
        endpoint_readback = _validate_user_state_map(
            _payload(restore_answer)["restored"],
            expected_users,
            label="the restore endpoint response",
        )
    except ValueError as exc:
        raise SiteUnavailable(f"the restore endpoint returned malformed state: {exc}") from exc
    if endpoint_readback != independent_readback:
        raise SiteUnavailable("the restore response contradicts the independent user_state read-back")
    mismatched = [
        user
        for user, state in journal.snapshot.items()
        if independent_readback[user] != dict(state)
    ]
    if mismatched:
        raise SiteUnavailable(
            "the Site accepted the restore request but does not show the captured original state for "
            + ", ".join(sorted(mismatched))
        )
    return [f"{APPLY_PERMISSIONS} -> {RESTORE_STATE}: restored {len(journal.snapshot)} user(s)"]

def _snapshot_users(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "user": user,
            "roles": list(_payload(state)["roles"]),
            "companies": sorted(
                {str(_payload(row)["for_value"]) for row in state["company_permissions"]}
            ),
        }
        for user, state in snapshot.items()
    ]


def _validate_journal(journal: Journal) -> None:
    """Refuse a journal this kit did not write, or one it cannot safely act on."""
    if not journal.site or not journal.extension or not journal.extension_version:
        raise ValueError("the journal does not identify the Site and the extension it belongs to")
    if journal.snapshot_version != 2:
        raise ValueError(
            f"journal snapshot version {journal.snapshot_version!r} cannot restore full Frappe 15 permission state"
        )
    if not journal.snapshot:
        raise ValueError(
            "the journal carries no captured state, so there is nothing to restore and a rollback "
            "would be a no-op reported as a success"
        )
    permission_fields = {
        "name", "user", "allow", "for_value", "apply_to_all_doctypes",
        "applicable_for", "is_default", "hide_descendants",
    }
    all_permission_names: set[str] = set()
    for user, state in journal.snapshot.items():
        if not isinstance(state, Mapping) or not isinstance(_payload(state).get("roles"), list):
            raise ValueError(f"the snapshot for {user} lacks a roles list")
        permissions = _payload(state).get("company_permissions")
        if not isinstance(permissions, list):
            raise ValueError(f"the snapshot for {user} lacks complete Company permission rows")
        roles = _rows(state["roles"])
        if (
            not all(isinstance(role, str) and role for role in roles)
            or len(roles) != len(set(roles))
            or set(roles) - ASSIGNABLE_ROLES
        ):
            raise ValueError(f"the snapshot for {user} contains invalid, duplicate or unrestorable roles")
        for raw_row in _rows(permissions):
            if (
                not isinstance(raw_row, Mapping)
                or set(_payload(raw_row)) != permission_fields
                or _payload(raw_row).get("user") != user
                or _payload(raw_row).get("allow") != "Company"
                or not isinstance(_payload(raw_row).get("name"), str)
                or not _payload(raw_row).get("name")
                or not isinstance(_payload(raw_row).get("for_value"), str)
                or not _payload(raw_row).get("for_value")
            ):
                raise ValueError(f"the snapshot for {user} contains an incomplete permission record")
            row = cast("Mapping[str, Any]", raw_row)
            if row["name"] in all_permission_names:
                raise ValueError(f"the snapshot for {user} contains duplicate permission identities")
            all_permission_names.add(str(row["name"]))
            if any(
                not (_flag_is(_payload(row).get(field), 0) or _flag_is(_payload(row).get(field), 1))
                for field in ("apply_to_all_doctypes", "is_default", "hide_descendants")
            ):
                raise ValueError(f"the snapshot for {user} contains invalid permission flags")
            if _payload(row).get("applicable_for") not in (None, "") and not isinstance(_payload(row).get("applicable_for"), str):
                raise ValueError(f"the snapshot for {user} contains invalid DocType applicability")
    for entry in journal.entries:
        if entry.step not in UNDO_METHODS:
            raise ValueError(f"the journal names a step this kit cannot undo: {entry.step!r}")
        if entry.state not in ENTRY_STATES:
            raise ValueError(f"the journal entry {entry.step!r} is in an unknown state")
        if entry.state == CONFIRMED:
            _validate_user_state_map(
                entry.readback,
                set(journal.snapshot),
                label=f"confirmed journal read-back for {entry.step}",
            )


def load_journal(path: str | Path) -> Journal:
    """Read a journal strictly: a malformed or foreign file is refused, not interpreted."""
    file = Path(path)
    if not file.is_file():
        raise ValueError(f"no deployment journal at {file}")
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{file} is not valid JSON: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise ValueError(f"{file} does not contain a journal object")
    entries_raw: Any = _payload(raw).get("entries") or []
    if not isinstance(entries_raw, list):
        raise ValueError("the journal's entries are not a list")
    entries: list[JournalEntry] = []
    for raw_entry in _rows(entries_raw):
        if not isinstance(raw_entry, Mapping):
            raise ValueError("a journal entry is not an object")
        entry: Mapping[str, Any] = _payload(raw_entry)
        readback: Any = entry.get("readback") or {}
        changes: Any = entry.get("changes") or {}
        if not isinstance(readback, Mapping) or not isinstance(changes, Mapping):
            raise ValueError("a journal entry's read-back or permission changes are malformed")
        entries.append(
            JournalEntry(
                step=str(entry.get("step") or ""),
                method=str(entry.get("method") or ""),
                params=dict(cast("Mapping[str, Any]", entry.get("params") or {})),
                state=str(entry.get("state") or ""),
                detail=str(entry.get("detail") or ""),
                verified_by=str(entry.get("verified_by") or ""),
                readback=dict(cast("Mapping[str, Any]", readback)),
                changes=dict(cast("Mapping[str, Any]", changes)),
            )
        )
    snapshot_version = _payload(raw).get("snapshot_version", 1)
    if not isinstance(snapshot_version, int) or isinstance(snapshot_version, bool):
        raise ValueError("the journal snapshot_version is invalid")
    snapshot: Any = _payload(raw).get("snapshot") or {}
    if not isinstance(snapshot, Mapping):
        raise ValueError("the journal's snapshot is not an object")
    journal = Journal(
        site=str(_payload(raw).get("site") or ""),
        extension=str(_payload(raw).get("extension") or ""),
        extension_version=str(_payload(raw).get("extension_version") or ""),
        entries=tuple(entries),
        snapshot={
            str(user): dict(cast("Mapping[str, Any]", state))
            for user, state in _payload(snapshot).items()
        },
        snapshot_version=snapshot_version,
    )
    _validate_journal(journal)
    return journal


def _write_journal(journal: Journal, journal_path: str | Path | None) -> None:
    """Write the journal so that a crash leaves the old file or the new one, never half of either."""
    if journal_path is None:
        return
    path = Path(journal_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(journal.to_json(), handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


__all__ = [
    "APPLY_PERMISSIONS",
    "ATTEMPTED",
    "CONFIRMED",
    "FAILED",
    "UNCERTAIN",
    "Journal",
    "JournalEntry",
    "ProvisioningRequired",
    "Step",
    "deploy",
    "load_journal",
    "plan",
    "require_provisioned",
    "rollback",
    "users_argument",
]
