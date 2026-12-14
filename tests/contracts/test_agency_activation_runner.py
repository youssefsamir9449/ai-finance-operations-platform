"""The activation stage runner: its state model, its report, and its exit codes.

The runner is extracted from `deploy/agency-site/provision.sh` and executed here with its stage
functions stubbed, because its contract is the thing operators and automation consume: which
stages passed, which are pending, which refused, and a process exit code that cannot report a
complete Site activation while a mandatory stage is still missing. Provisioning success, Site
activation and an authenticated platform connection are three different states, and none of
them may masquerade as another.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROVISION = (REPO / "deploy" / "agency-site" / "provision.sh").read_text(encoding="utf-8")


def extract(section: str) -> str:
    """One bash function's full text, from its definition line to its closing brace."""
    start = PROVISION.index(f"{section}() {{")
    depth = 0
    lines = PROVISION[start:].splitlines(keepends=True)
    body: list[str] = []
    for line in lines:
        body.append(line)
        depth += line.count("{") - line.count("}")
        if depth == 0:
            return "".join(body)
    raise AssertionError(f"{section} is not closed")


STAGE_VARS = PROVISION[PROVISION.index("STAGE_SETUP_STATE=pending") : PROVISION.index("STAGE_ALLOWLIST_STATE=pending\n") + len("STAGE_ALLOWLIST_STATE=pending\n")]

RUNNER = extract("run_agency_activation_stages")
REPORT = extract("report_agency_activation_state")

HARNESS = f"""#!/usr/bin/env bash
# The extracted activation runner with its stage functions stubbed: each stub is scripted
# through the environment (AGENCY_STUB_<name>=pass|fail), so the runner's own control flow is
# what is under test.
set -u

complete_agency_setup() {{
  case "${{AGENCY_STUB_setup:-pass}}" in
    pass) return 0 ;;
    partial) printf 'stub complete_agency_setup partial\n' >&2; return 3 ;;
    *) printf 'stub complete_agency_setup refused\n' >&2; return 1 ;;
  esac
}}

configure_crm_settings() {{
  if [[ "${{AGENCY_STUB_crm:-pass}}" != "pass" ]]; then
    printf 'stub configure_crm_settings refused\n' >&2
    return 1
  fi
  return 0
}}

configure_integration_user() {{
  if [[ "${{AGENCY_STUB_user:-pass}}" != "pass" ]]; then
    printf 'stub configure_integration_user refused\n' >&2
    return 1
  fi
  return 0
}}

configure_integration_credentials() {{
  case "${{AGENCY_STUB_credentials:-pass}}" in
    pass) return 0 ;;
    pending) printf 'stub configure_integration_credentials pending\n' >&2; return 3 ;;
    *) printf 'stub configure_integration_credentials refused\n' >&2; return 1 ;;
  esac
}}

configure_integration_allowlist() {{
  if [[ "${{AGENCY_STUB_allowlist:-pass}}" != "pass" ]]; then
    printf 'stub configure_integration_allowlist refused\n' >&2
    return 1
  fi
  return 0
}}

{STAGE_VARS}

{REPORT}

{RUNNER}

run_agency_activation_stages
exit $?
"""


def run_runner(
    env: dict[str, str | None], *, stubs: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = {k: v for k, v in env.items() if v is not None}
    for name, outcome in (stubs or {}).items():
        environment[f"AGENCY_STUB_{name}"] = outcome
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
        handle.write(HARNESS)
        path = handle.name
    try:
        return subprocess.run(
            ["bash", path],
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        Path(path).unlink(missing_ok=True)


def activation_line(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    line = next(l for l in result.stdout.splitlines() if l.startswith("ACTIVATION "))
    return dict(part.split("=", 1) for part in line.split()[1:])


# -- the states a partially activated Site can be in ----------------------------------


def test_only_the_bench_and_site_provisioned_reports_every_stage_pending() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": None,
            "AGENCY_APPLY_CRM_SETTINGS": None,
            "AGENCY_INTEGRATION_USER": None,
        }
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["bench_site"] == "passed"  # the path that reached the runner provisioned it
    for stage in ("erpnext_setup_company", "crm_gate_integration", "integration_user", "credentials", "allowlist"):
        assert states[stage] == "pending", stage
    assert states["platform_connection"] == "pending-operator-action"
    assert "SITE_ACTIVATION_INCOMPLETE" in result.stderr


def test_a_setup_refusal_blocks_the_crm_and_integration_stages() -> None:
    # The wrong persisted configuration (a refused setup verification) never lets CRM activation
    # or integration-user provisioning run on top of it.
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        },
        stubs={"setup": "fail"},
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["erpnext_setup_company"] == "refused"
    assert states["crm_gate_integration"] == "pending"
    assert states["integration_user"] == "pending"
    assert "stub complete_agency_setup refused" in result.stderr


def test_partial_setup_is_not_a_pass_and_blocks_every_dependent_stage() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        },
        stubs={"setup": "partial", "crm": "fail", "user": "fail"},
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["erpnext_setup_company"] == "passed_with_unverified_configuration"
    assert states["crm_gate_integration"] == "pending"
    assert states["integration_user"] == "pending"
    assert states["credentials"] == "pending"
    assert states["allowlist"] == "pending"
    assert "SITE_ACTIVATION_INCOMPLETE" in result.stderr
    assert "SITE_ACTIVATION_COMPLETE" not in result.stdout
    assert "stub configure_crm_settings refused" not in result.stderr


def test_crm_configured_but_the_integration_user_missing() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": None,
        }
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["erpnext_setup_company"] == "passed"
    assert states["crm_gate_integration"] == "passed"
    assert states["integration_user"] == "pending"
    assert states["credentials"] == "pending"
    assert states["allowlist"] == "pending"


def test_the_integration_user_created_but_the_credential_stage_refused() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        },
        stubs={"credentials": "fail"},
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["integration_user"] == "passed"
    assert states["credentials"] == "refused"
    assert states["allowlist"] == "pending"


def test_existing_api_key_without_matching_handoff_keeps_stage_seven_pending() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        },
        stubs={"credentials": "pending", "allowlist": "fail"},
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["integration_user"] == "passed"
    assert states["credentials"] == "pending"
    assert states["allowlist"] == "pending"
    assert "SITE_ACTIVATION_COMPLETE" not in result.stdout
    assert "stub configure_integration_allowlist refused" not in result.stderr


def test_credentials_delivered_but_the_allowlist_incomplete() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        },
        stubs={"allowlist": "fail"},
    )
    assert result.returncode == 4
    states = activation_line(result)
    assert states["credentials"] == "passed"
    assert states["allowlist"] == "refused"


def test_every_site_side_stage_passing_is_the_only_zero_exit() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": "1",
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        }
    )
    assert result.returncode == 0
    states = activation_line(result)
    for stage in ("erpnext_setup_company", "crm_gate_integration", "integration_user", "credentials", "allowlist"):
        assert states[stage] == "passed", stage
    assert "SITE_ACTIVATION_COMPLETE" in result.stdout
    # A completed Site-side activation still says the platform connection is an operator action:
    # it is not a CONNECTED answer and this script never claims one.
    assert states["platform_connection"] == "pending-operator-action"
    # The runner may tell the operator what CONNECTED would mean, but it never reports a
    # verified connection itself: only the connection check's own answer may say that.
    assert "Agency connection: CONNECTED" not in result.stdout


def test_a_crm_gate_pending_stops_the_sequence_before_the_integration_user() -> None:
    result = run_runner(
        {
            "AGENCY_ERPNext_COMPANY": "Agency Studio LLC",
            "AGENCY_APPLY_CRM_SETTINGS": None,
            "AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        },
        stubs={"user": "fail"},  # would fail; must never run
    )
    assert result.returncode == 4
    assert "stub configure_integration_user refused" not in result.stderr
    states = activation_line(result)
    assert states["crm_gate_integration"] == "pending"
    assert states["integration_user"] == "pending"


# -- both provisioning paths share the same exit semantics ----------------------------


def test_the_existing_site_path_propagates_the_runners_status() -> None:
    # The existing-Site path must not turn a refused or pending activation into exit 0: the
    # runner's status is the script's exit code on both paths.
    existing_site_block = PROVISION.split('if [[ -e "$SITE_CONFIG" ]]; then', 1)[1].split("\nfi\n", 1)[0]
    assert 'run_agency_activation_stages || ACTIVATION_STATUS=$?' in existing_site_block
    assert 'exit "$ACTIVATION_STATUS"' in existing_site_block
    assert "exit 0" not in existing_site_block.split("run_agency_activation_stages", 1)[1]


def test_the_fresh_site_path_propagates_the_runners_status() -> None:
    fresh_tail = PROVISION.rsplit("run_agency_activation_stages", 1)[1]
    assert 'ACTIVATION_STATUS=0' in fresh_tail or "ACTIVATION_STATUS=0" in PROVISION.rsplit("run_agency_activation_stages", 1)[0][-300:]
    assert 'exit "$ACTIVATION_STATUS"' in fresh_tail


def test_the_exit_code_contract_is_documented_centrally() -> None:
    for line in (
        "#   0  every Site-side activation stage passed",
        "#   2  refusal before any activation stage ran",
        "#   3  the Bench or its runtime is not healthy yet",
        "#   4  Site activation is incomplete",
    ):
        assert line in PROVISION, line
