"""The Agency origin workflow guard and preflight, tested as behavior.

The dangerous UX this file pins out: a requested mutating test whose disposable-Site confirmation
is absent used to appear as a skipped job. These tests execute the real guard and preflight
programs as subprocesses for every row of the dispatch truth table, and they evaluate the actual
``if`` conditions of the ``site-extension`` workflow the way GitHub evaluates them, so a condition
that stops meaning what it says fails here instead of quietly changing the workflow's behavior.

They also pin the structure the conditions cannot express alone: the guard runs on the hosted
runner (never on the Agency host), the mutating job needs the guard and keeps its own full
condition, and the Purchase Invoice concurrency job keeps its independent dispatch-only behavior.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
AGENCY = ROOT / "deploy" / "agency-site"
GUARD = AGENCY / "agency_origin_guard.py"
PREFLIGHT = AGENCY / "agency_origin_preflight.py"
GATE = AGENCY / "agency_origin_evidence_gate.py"
WORKFLOW = ROOT / ".github" / "workflows" / "site-extension.yml"
LIVE_TEST = ROOT / "tests" / "integration" / "test_agency_customer_origin_concurrency.py"

CONFIRMATION = "CONFIRM_DISPOSABLE_SITE"

# The dispatch truth table from the guard's contract:
# (requested, confirmation) -> (guard exit, a phrase the guard must actually say)
TRUTH_TABLE = [
    ("0", "", 0, "was not requested"),
    ("0", "NOT_CONFIRMED", 0, "was not requested"),
    ("0", CONFIRMATION, 0, "was not requested"),
    ("1", "", 1, "the disposable-Site confirmation is missing"),
    ("1", "NOT_CONFIRMED", 1, "still the 'NOT_CONFIRMED' default"),
    ("1", "INVALID_VALUE", 1, "is 'INVALID_VALUE'"),
    ("1", CONFIRMATION, 0, "the protected self-hosted job may start"),
]


def run_guard(requested: str, confirmation: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "AGENCY_ORIGIN_REQUESTED": requested, "AGENCY_ORIGIN_CONFIRMATION": confirmation}
    return subprocess.run(
        [sys.executable, str(GUARD)], env=env, capture_output=True, text=True, timeout=30
    )


@pytest.mark.parametrize(("requested", "confirmation", "code", "message"), TRUTH_TABLE)
def test_the_guard_answers_every_row_of_the_dispatch_truth_table(requested, confirmation, code, message):
    result = run_guard(requested, confirmation)
    assert result.returncode == code, result.stderr + result.stdout
    assert message in result.stdout or message in result.stderr


def test_the_guard_refusal_names_the_confirmation_and_never_logs_site_details():
    result = run_guard("1", "NOT_CONFIRMED")
    assert result.returncode == 1
    assert CONFIRMATION in result.stderr
    assert "skipped" in result.stderr.lower()
    # The refusal explains the failure; it does not echo Site identifiers (there are none to echo).
    assert "agency.example" not in result.stderr


def test_the_guard_rejects_a_malformed_request_flag():
    result = run_guard("yes", CONFIRMATION)
    assert result.returncode == 1
    assert "must be exactly '1' or '0'" in result.stderr


def test_the_not_requested_guard_prints_no_mutation_and_no_connection():
    result = run_guard("0", "")
    assert result.returncode == 0
    assert "no Agency Site connection or mutation will occur" in result.stdout


# -- the workflow's actual conditions ----------------------------------
def _job_blocks(text: str) -> dict[str, list[str]]:
    """Split the workflow's jobs section into job-name -> body lines."""
    jobs_start = text.index("\njobs:\n") + len("\njobs:\n")
    body = text[jobs_start:]
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            blocks[current] = []
            continue
        if current is not None and (line.startswith("    ") or not line.strip()):
            blocks[current].append(line)
    return blocks


def _condition_of(block: list[str]) -> str:
    """Reconstruct a job's ``if:`` expression, inline or folded, exactly as YAML folds it."""
    for index, line in enumerate(block):
        if line.startswith("    if:"):
            rest = line[len("    if:"):].strip()
            if rest not in (">-", ">", "|", "|-", ">-", "|+"):
                return rest.strip("'\"")
            parts = []
            for continuation in block[index + 1 :]:
                if not continuation.startswith("      "):
                    break
                parts.append(continuation.strip())
            return " ".join(parts)
    raise AssertionError("the job declares no if: condition")


def _evaluate(expression: str, context: dict[str, object]) -> object:
    """Evaluate a GitHub Actions ``if`` expression subset against a context.

    Supports the operators and operands the workflow conditions actually use: dotted context
    references, single-quoted string literals, the booleans, ==, !=, &&, ||, ! and parentheses.
    The semantics follow GitHub's: non-boolean values are falsy when empty, and && / || return
    the same truth values Python's do for these operands.
    """
    tokens = re.findall(r"\s*(&&|\|\||==|!=|!|\(|\)|'[^']*'|[A-Za-z_][\w.]*)", expression)
    tokens = [token for token in tokens if token.strip()]

    def atom(index: int) -> tuple[object, int]:
        token = tokens[index]
        if token == "(":
            value, after = expression_value(index + 1)
            assert tokens[after] == ")", "unbalanced parentheses in condition"
            return value, after + 1
        if token == "!":
            value, after = atom(index + 1)
            return (not value), after
        if token.startswith("'"):
            return token[1:-1], index + 1
        if token in ("true", "false"):
            return token == "true", index + 1
        assert token in context, f"the condition references {token!r}, which the test does not simulate"
        return context[token], index + 1

    def equality(index: int) -> tuple[object, int]:
        left, after = atom(index)
        while after < len(tokens) and tokens[after] in ("==", "!="):
            operator = tokens[after]
            right, after = atom(after + 1)
            left = (left == right) if operator == "==" else (left != right)
        return left, after

    def conjunction(index: int) -> tuple[object, int]:
        left, after = equality(index)
        while after < len(tokens) and tokens[after] in ("&&", "||"):
            operator = tokens[after]
            right, after = equality(after + 1)
            left = (bool(left) and bool(right)) if operator == "&&" else (bool(left) or bool(right))
        return left, after

    def expression_value(index: int) -> tuple[object, int]:
        return conjunction(index)

    value, _ = expression_value(0)
    return value


def _dispatch_context(*, requested: bool, confirmation: str) -> dict[str, object]:
    return {
        "github.event_name": "workflow_dispatch",
        "inputs.run_agency_origin_concurrency": requested,
        "inputs.agency_disposable_site_confirmation": confirmation,
    }


def _push_context() -> dict[str, object]:
    return {
        "github.event_name": "push",
        "inputs.run_agency_origin_concurrency": False,
        "inputs.agency_disposable_site_confirmation": "",
    }


def _guard_condition() -> str:
    return _condition_of(_job_blocks(WORKFLOW.read_text(encoding="utf-8"))["agency-origin-guard"])


def _agency_condition() -> str:
    return _condition_of(_job_blocks(WORKFLOW.read_text(encoding="utf-8"))["agency-origin-concurrency"])


def test_the_guard_job_runs_exactly_when_the_race_is_requested_on_dispatch():
    condition = _guard_condition()
    assert _evaluate(condition, _dispatch_context(requested=True, confirmation="")) is True
    assert (
        _evaluate(condition, _dispatch_context(requested=True, confirmation="NOT_CONFIRMED")) is True
    )
    assert _evaluate(condition, _dispatch_context(requested=False, confirmation=CONFIRMATION)) is False
    assert _evaluate(condition, _push_context()) is False


def test_the_mutating_job_runs_only_when_requested_and_confirmed():
    condition = _agency_condition()
    assert _evaluate(condition, _dispatch_context(requested=True, confirmation=CONFIRMATION)) is True
    # A requested race without the confirmation never satisfies the mutating job's own condition.
    assert _evaluate(condition, _dispatch_context(requested=True, confirmation="")) is False
    assert (
        _evaluate(condition, _dispatch_context(requested=True, confirmation="NOT_CONFIRMED")) is False
    )
    assert _evaluate(condition, _dispatch_context(requested=False, confirmation="")) is False
    assert _evaluate(condition, _push_context()) is False


def test_the_mutating_job_needs_the_guard_before_it_can_start():
    blocks = _job_blocks(WORKFLOW.read_text(encoding="utf-8"))
    agency_block = blocks["agency-origin-concurrency"]
    needs = [line for line in agency_block if line.strip().startswith("needs:")]
    assert needs and "agency-origin-guard" in needs[0], "the mutating job must depend on the guard"


def test_the_guard_runs_on_the_hosted_runner_and_the_mutating_job_on_the_frappe_bench():
    blocks = _job_blocks(WORKFLOW.read_text(encoding="utf-8"))
    guard_block = blocks["agency-origin-guard"]
    agency_block = blocks["agency-origin-concurrency"]
    assert any(line.strip() == "runs-on: ubuntu-latest" for line in guard_block)
    for line in agency_block:
        stripped = line.strip()
        if stripped.startswith("runs-on:"):
            assert stripped == "runs-on: [self-hosted, frappe-bench]", stripped


def test_the_purchase_invoice_concurrency_job_keeps_its_independent_behavior():
    blocks = _job_blocks(WORKFLOW.read_text(encoding="utf-8"))
    concurrency_block = blocks["concurrency"]
    needs = [line for line in concurrency_block if line.strip().startswith("needs:")]
    assert not needs, "the Purchase Invoice job must not depend on the Agency guard"
    condition = _condition_of(concurrency_block)
    assert "run_agency_origin_concurrency" not in condition
    assert "agency_disposable_site_confirmation" not in condition
    assert "run_concurrency" in condition


def test_the_guard_script_and_the_workflow_condition_agree_on_the_confirmation_value():
    source = GUARD.read_text(encoding="utf-8")
    assert f'CONFIRMATION_VALUE = "{CONFIRMATION}"' in source
    assert f"== 'CONFIRM_DISPOSABLE_SITE'" in _agency_condition()


def test_the_evidence_gate_required_scenarios_match_the_live_test_declaration():
    gate_source = GATE.read_text(encoding="utf-8")
    test_source = LIVE_TEST.read_text(encoding="utf-8")
    gate_scenarios = re.findall(r'^\s{4}"([a-z_]+)",', gate_source, re.MULTILINE)
    test_scenarios = re.findall(r'^\s{4}"([a-z_]+)",', test_source, re.MULTILINE)
    assert set(gate_scenarios) == set(test_scenarios), (
        "the gate and the live test must require the same scenarios"
    )


# -- the self-hosted preflight -----------------------------------------
def _run_preflight(env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    # GITHUB_SHA is always set explicitly: the surrounding CI environment carries one, and the
    # preflight under test must never pick it up accidentally.
    environment = {k: v for k, v in os.environ.items() if k != "GITHUB_SHA"}
    environment |= env
    return subprocess.run(
        [sys.executable, str(PREFLIGHT)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=cwd,
    )


def _complete_env(sites_path: Path) -> dict[str, str]:
    return {
        "FINPLAT_AGENCY_SITES_PATH": str(sites_path),
        "FINPLAT_AGENCY_SITE": "agency.example.test",
        "FINPLAT_AGENCY_COMPANY": "The Agency Company",
        "FINPLAT_AGENCY_INTEGRATION_USER": "finplat-agency@agency.example.test",
        "FINPLAT_AGENCY_BASE_URL": "http://127.0.0.1:8000",
        "FINPLAT_AGENCY_INTEGRATION_TOKEN": "secret-token-value",
        "FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS": "1",
        "FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED": "1",
        "GITHUB_SHA": "",
    }


def _site_directory(root: Path) -> Path:
    sites = root / "sites"
    (sites / "agency.example.test").mkdir(parents=True)
    (sites / "agency.example.test" / "site_config.json").write_text("{}", encoding="utf-8")
    return sites


def test_the_preflight_accepts_a_complete_configuration(tmp_path):
    sites = _site_directory(tmp_path)
    result = _run_preflight(_complete_env(sites), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "preflight" in result.stdout.lower()


def test_the_preflight_fails_closed_on_every_missing_variable_and_never_prints_values(tmp_path):
    sites = _site_directory(tmp_path)
    complete = _complete_env(sites)
    for name in (
        "FINPLAT_AGENCY_SITES_PATH",
        "FINPLAT_AGENCY_SITE",
        "FINPLAT_AGENCY_COMPANY",
        "FINPLAT_AGENCY_INTEGRATION_USER",
        "FINPLAT_AGENCY_BASE_URL",
        "FINPLAT_AGENCY_INTEGRATION_TOKEN",
    ):
        env = {key: value for key, value in complete.items() if key != name}
        result = _run_preflight(env, tmp_path)
        assert result.returncode == 1, f"{name} missing did not fail: {result.stdout}"
        assert name in result.stderr
        assert "secret-token-value" not in result.stderr
        assert "The Agency Company" not in result.stderr


def test_the_preflight_fails_closed_without_both_attestations(tmp_path):
    sites = _site_directory(tmp_path)
    complete = _complete_env(sites)
    for name in ("FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS", "FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED"):
        env = complete | {name: "0"}
        result = _run_preflight(env, tmp_path)
        assert result.returncode == 1
        assert name in result.stderr


def test_the_preflight_refuses_a_site_that_is_not_under_the_configured_sites_path(tmp_path):
    sites = _site_directory(tmp_path)
    env = _complete_env(sites) | {"FINPLAT_AGENCY_SITE": "another-site.example.test"}
    result = _run_preflight(env, tmp_path)
    assert result.returncode == 1
    assert "not operating on the exact expected Bench and Site" in result.stderr


def test_the_preflight_refuses_a_checkout_that_is_not_the_dispatched_commit(tmp_path):
    sites = _site_directory(tmp_path)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=checkout, check=True, timeout=30)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "t", "--quiet"],
        cwd=checkout,
        check=True,
        timeout=30,
    )
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=checkout, capture_output=True, text=True, check=True).stdout.strip()
    mismatched = _complete_env(sites) | {"GITHUB_SHA": "0" * 40}
    result = _run_preflight(mismatched, checkout)
    assert result.returncode == 1
    assert "differs from the dispatched SHA" in result.stderr
    matching = _complete_env(sites) | {"GITHUB_SHA": head}
    result = _run_preflight(matching, checkout)
    assert result.returncode == 0, result.stderr
