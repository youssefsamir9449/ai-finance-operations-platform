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




def _rollback_journal_file(tmp_path: Path) -> Path:
    from finance_platform.staging.deploy import APPLY_PERMISSIONS, CONFIRMED, Journal, JournalEntry

    snapshot = {
        "integration@example.test": {
            "roles": ["Accounts User"],
            "company_permissions": [],
        }
    }
    journal = Journal(
        site="https://staging.example.test",
        extension="finance_platform_staging",
        extension_version="0.2.0",
        entries=(
            JournalEntry(
                step=APPLY_PERMISSIONS,
                method="finance_platform_staging.api.apply_permissions",
                params={},
                state=CONFIRMED,
                readback=snapshot,
            ),
        ),
        snapshot=snapshot,
    )
    path = tmp_path / "journal.json"
    path.write_text(json.dumps(journal.to_json()), encoding="utf-8")
    return path


def _patch_rollback_command(monkeypatch, tmp_path, operator, rollback):
    from finance_platform.staging import deploy as deploy_module

    path = tmp_path / "journal.json"
    path.write_text("{}", encoding="utf-8")
    _patched(monkeypatch, operator=operator)
    monkeypatch.setattr(deploy_module, "load_journal", lambda _: object())
    monkeypatch.setattr(deploy_module, "rollback", rollback)
    return path


def test_rollback_cas_conflict_is_a_controlled_refusal(config_path, tmp_path, monkeypatch, capsys):
    from finance_platform.staging.site import SiteUnavailable

    conflict = SiteUnavailable(
        "finance_platform_staging.api.restore_state answered 409: "
        "RollbackConflictError: rollback conflict; no Site state was modified: "
        "user@example.test: roles changed"
    )

    def refuse(*args, **kwargs):
        raise conflict

    journal = _patch_rollback_command(monkeypatch, tmp_path, object(), refuse)
    result = main(["--config", str(config_path), "rollback", "--journal", str(journal)])
    captured = capsys.readouterr()

    assert result == 1
    assert "refused: rollback not confirmed:" in captured.err
    assert "answered 409" in captured.err
    assert "user@example.test: roles changed" in captured.err
    assert "Traceback" not in captured.err
    assert "undone:" not in captured.out
    assert "nothing to undo" not in captured.out


def test_rollback_site_unavailable_is_a_controlled_refusal(config_path, tmp_path, monkeypatch, capsys):
    from finance_platform.staging.site import SiteUnavailable

    def refuse(*args, **kwargs):
        raise SiteUnavailable("restore_state: ConnectError")

    journal = _patch_rollback_command(monkeypatch, tmp_path, object(), refuse)
    result = main(["--config", str(config_path), "rollback", "--journal", str(journal)])
    captured = capsys.readouterr()

    assert result == 1
    assert "ConnectError" in captured.err
    assert "Traceback" not in captured.err
    assert "undone:" not in captured.out


def test_rollback_provisioning_requirement_is_a_controlled_refusal(
    config_path, tmp_path, monkeypatch, capsys
):
    from finance_platform.staging.deploy import ProvisioningRequired

    error = ProvisioningRequired(
        "finance_platform_staging", "0.2.0", "the Site reports version 0.1.0"
    )

    def refuse(*args, **kwargs):
        raise error

    journal = _patch_rollback_command(monkeypatch, tmp_path, object(), refuse)
    result = main(["--config", str(config_path), "rollback", "--journal", str(journal)])
    captured = capsys.readouterr()

    assert result == 1
    assert "version 0.1.0" in captured.err
    assert "operator step:" not in captured.err
    assert "Traceback" not in captured.err
    assert "undone:" not in captured.out


def test_rollback_success_keeps_its_normal_output(config_path, tmp_path, monkeypatch, capsys):
    def succeed(*args, **kwargs):
        return ["apply_permissions -> restore_state: restored 1 user(s)"]

    journal = _patch_rollback_command(monkeypatch, tmp_path, object(), succeed)
    result = main(["--config", str(config_path), "rollback", "--journal", str(journal)])
    captured = capsys.readouterr()

    assert result == 0
    assert "undone: apply_permissions -> restore_state: restored 1 user(s)" in captured.out
    assert not captured.err


def test_rollback_dry_run_stays_non_mutating_and_successful(config_path, tmp_path, monkeypatch, capsys):
    journal = _rollback_journal_file(tmp_path)
    _patched(monkeypatch, operator=None)

    result = main([
        "--config", str(config_path), "--offline", "rollback",
        "--journal", str(journal), "--dry-run",
    ])
    captured = capsys.readouterr()

    assert result == 0
    assert "not sent" in captured.out
    assert not captured.err


def test_rollback_does_not_swallow_unexpected_programming_errors(
    config_path, tmp_path, monkeypatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("unexpected programming defect")

    journal = _patch_rollback_command(monkeypatch, tmp_path, object(), broken)
    with pytest.raises(RuntimeError, match="unexpected programming defect"):
        main(["--config", str(config_path), "rollback", "--journal", str(journal)])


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


# -- the same command, with an operator that answers -------------------
def _patched(monkeypatch, operator=None, error=None, openbao=None):
    import finance_platform.staging.__main__ as cli

    def fake_operator(config, args, reader=None):
        if error is not None:
            raise error
        return operator

    monkeypatch.setattr(cli, "_operator", fake_operator)
    monkeypatch.setattr(cli, "_openbao", lambda environ: openbao)


def test_a_configuration_that_cannot_be_loaded_is_refused(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "absent.json"), "preflight"]) == 2
    assert "refused:" in capsys.readouterr().err


def test_a_gate_the_kit_does_not_know_is_a_usage_error(config_path, capsys):
    assert main(["--config", str(config_path), "--offline", "verify", "--gate", "C99"]) == 2
    err = capsys.readouterr().err
    assert "C99 is not a gate this kit knows" in err
    assert "C10" in err and "A18" in err


def test_a_missing_deployment_credential_is_a_refusal_and_not_a_site(config_path, monkeypatch, capsys):
    from finance_platform.staging.__main__ import OperatorUnavailable

    _patched(monkeypatch, error=OperatorUnavailable("the credential is not available"))
    assert main(["--config", str(config_path), "preflight"]) == 1
    err = capsys.readouterr().err
    assert "refused:" in err
    assert "credential" in err


def test_preflight_against_a_converged_site_is_ok(config_path, monkeypatch, capsys):
    from tests.staging.test_staging_kit import FakeSite, converged_state

    from tests.staging.test_staging_kit import secrets

    _patched(
        monkeypatch,
        operator=FakeSite(state=converged_state()),
        openbao=secrets(password="y"),
    )
    monkeypatch.setenv("FINPLAT_STAGING_AGENCY_SECRET", "x")
    assert main(["--config", str(config_path), "preflight"]) == 0
    out = capsys.readouterr().out
    assert "preflight: ok" in out
    assert "probe" not in out


def test_deploy_dry_run_against_a_site_changes_nothing(config_path, tmp_path, monkeypatch, capsys):
    from tests.staging.test_staging_kit import FakeSite, converged_state

    fake = FakeSite(state=converged_state())
    _patched(monkeypatch, operator=fake)
    journal = tmp_path / "journal.json"
    code = main(
        ["--config", str(config_path), "deploy", "--dry-run", "--journal", str(journal)]
    )
    out = capsys.readouterr().out
    assert code == 0, out
    assert "dry run: nothing was changed" in out
    assert not journal.exists()
    assert not [c for c in fake.calls if c[0].endswith(("apply_permissions", "restore_state"))]


def test_a_deploy_that_fails_part_way_keeps_its_journal(config_path, tmp_path, monkeypatch, capsys):
    from finance_platform.staging.site import SiteUnavailable
    from tests.staging.test_staging_kit import FakeSite, converged_state

    class Refusing(FakeSite):
        def call(self, method, params=None):
            if method.endswith("api.apply_permissions"):
                raise SiteUnavailable("the Site stopped answering mid-deploy")
            return super().call(method, params=params)

    _patched(monkeypatch, operator=Refusing(state=converged_state()))
    journal = tmp_path / "journal.json"
    assert main(["--config", str(config_path), "deploy", "--journal", str(journal)]) == 1
    assert journal.exists()
    assert "refused:" in capsys.readouterr().err


def test_verify_against_a_site_that_cannot_answer_every_gate_exits_non_zero(
    config_path, monkeypatch, capsys
):
    from tests.staging.test_staging_kit import FakeSite, converged_state

    _patched(monkeypatch, operator=FakeSite(state=converged_state()))
    assert main(["--config", str(config_path), "verify"]) == 1
    out = capsys.readouterr().out
    assert "BLOCKED" in out


def test_collect_evidence_records_the_origin_and_writes_on_failure(
    config_path, tmp_path, monkeypatch, capsys
):
    from tests.staging.test_staging_kit import FakeSite, converged_state

    _patched(monkeypatch, operator=FakeSite(state=converged_state()))
    out_dir = tmp_path / "evidence"
    assert main(["--config", str(config_path), "collect-evidence", "--out", str(out_dir)]) == 1
    out = capsys.readouterr().out
    assert "evidence written to" in out
    summaries = list(out_dir.rglob("summary.md"))
    assert summaries, "no summary was written"
    summary = summaries[0].read_text()
    assert "Origin: test-double" in summary
    assert "## Prerequisites" in summary


def test_offline_evidence_records_that_no_site_answered(config_path, tmp_path, capsys):
    out_dir = tmp_path / "evidence"
    assert main(
        ["--config", str(config_path), "--offline", "collect-evidence", "--out", str(out_dir)]
    ) == 1
    summary = next(out_dir.rglob("summary.md")).read_text()
    assert "Origin: no-site" in summary
    assert "no Site answered this run" in summary
