"""The command line, and the exit codes that stop a run from looking greener than it is.

Every case here runs offline, which is the only honest way to run this kit in this environment: there is
no Site. The contract under test is that an unreachable Site produces a non-zero exit and a BLOCKED
status, never a pass.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from finance_platform.staging.__main__ import main

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "deploy" / "staging" / "staging.example.json"


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "staging.json"
    path.write_text(TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
    return path


def test_preflight_offline_exits_non_zero(config_path, capsys):
    assert main(["--config", str(config_path), "--offline", "preflight"]) == 1
    output = capsys.readouterr().out
    assert "preflight: not ok" in output


def test_verify_offline_reports_blocked_and_exits_non_zero(config_path, capsys):
    assert main(["--config", str(config_path), "--offline", "verify", "--gate", "all"]) == 1
    output = capsys.readouterr().out
    for gate in ("A18", "C10", "C11", "C12"):
        assert f"{gate}: BLOCKED" in output


def test_verify_refuses_a_gate_that_is_not_a_site_verification(config_path, capsys):
    assert main(["--config", str(config_path), "--offline", "verify", "--gate", "A12"]) == 1
    assert "IMPLEMENTED_NOT_VERIFIED" in capsys.readouterr().out


def test_collect_evidence_offline_writes_reports_and_exits_non_zero(config_path, tmp_path, capsys):
    out = tmp_path / "evidence"
    assert main(
        ["--config", str(config_path), "--offline", "collect-evidence", "--out", str(out)]
    ) == 1
    written = sorted(path for path in out.iterdir() if path.is_dir())
    assert len(written) == 1, "one run writes one evidence directory"
    assert (written[0] / "summary.md").is_file()
    assert json.loads((written[0] / "C10.json").read_text())["status"] == "BLOCKED"
    assert "outstanding: A18, C10, C11, C12" in capsys.readouterr().out


def test_deploy_without_a_site_refuses_and_writes_no_journal(config_path, tmp_path):
    journal = tmp_path / "journal.json"
    assert main(
        ["--config", str(config_path), "--offline", "deploy", "--journal", str(journal)]
    ) == 1
    assert not journal.exists()


def test_deploy_dry_run_offline_prints_the_plan_and_exits_zero(config_path, tmp_path, capsys):
    journal = tmp_path / "journal.json"
    assert main(
        [
            "--config",
            str(config_path),
            "--offline",
            "deploy",
            "--dry-run",
            "--journal",
            str(journal),
        ]
    ) == 0
    output = capsys.readouterr().out
    # The plan is the permission convergence: the app itself is installed by an operator, so a dry
    # run has no installation step to print.
    assert "apply_permissions" in output
    assert "install" not in output
    assert "dry run: nothing was changed" in output
    assert not journal.exists()


def test_rollback_without_a_journal_refuses(config_path, tmp_path):
    assert main(
        ["--config", str(config_path), "--offline", "rollback", "--journal", str(tmp_path / "nope.json")]
    ) == 1


def test_a_configuration_with_a_literal_secret_is_refused_before_anything_runs(tmp_path, capsys):
    raw = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    raw["users"][0]["password"] = "hunter2"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert main(["--config", str(path), "--offline", "preflight"]) == 2
    assert "refused" in capsys.readouterr().err


def test_the_cli_never_prints_a_secret_value(config_path, capsys):
    assert main(["--config", str(config_path), "--offline", "preflight"]) == 1
    captured = capsys.readouterr()
    for text in (captured.out, captured.err):
        assert "FINPLAT_STAGING_AGENCY_SECRET=" not in text
