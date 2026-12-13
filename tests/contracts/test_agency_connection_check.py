"""The connection-check CLI: the credential path it actually uses, and the exit codes it reports.

The CLI is the operator command for the activation's final stage, so its contract is tested end
to end: which credential source it resolves (the OpenBao path the deployed platform uses, the
activation handoff file, or a direct pair), that an ambiguous set of sources is refused rather
than resolved by a hidden precedence, and that its exit code says exactly what happened - 0 only
for a verified CONNECTED answer, 1 for a verification failure, 2 for a configuration refusal.

The verification itself is the platform module's own contract (see test_agency_connection.py);
here it is scripted so the CLI's behaviour around it is what is under test. No credential value
may ever reach the CLI's stdout or stderr.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "agency-site"))
import agency_connection_check as cli  # noqa: E402

from finance_platform.integrations.erpnext import agency_connection  # noqa: E402

AGENCY_USER = "finplat-agency@agency.example.test"
AGENCY_COMPANY = "Agency Studio LLC"
SECRET_PATH = "platform/agency-frappe"

BASE_ENV = {
    "FINPLAT_AGENCY_FRAPPE__BASE_URL": "https://agency.example.test",
    "FINPLAT_AGENCY_FRAPPE__INTEGRATION_USER": AGENCY_USER,
    "FINPLAT_AGENCY_FRAPPE__COMPANY": AGENCY_COMPANY,
    "FINPLAT_OPENBAO__BASE_URL": "https://bao.example.test",
    "FINPLAT_OPENBAO__TOKEN": "the-openbao-token",
}


class StubReader:
    def __init__(self, values: dict[str, str]) -> None:
        from finance_platform.integrations.openbao.client import SecretRecord

        self.record = SecretRecord(
            path=SECRET_PATH,
            version=2,
            values={key: SecretStr(value) for key, value in values.items()},
        )
        self.paths: list[str] = []

    def read_kv(self, path: str):
        self.paths.append(path)
        return self.record


def verification_of(status: agency_connection.AgencyConnectionStatus):
    return agency_connection.AgencyConnectionVerification(status=status)


@pytest.fixture()
def recorded_verification(monkeypatch: pytest.MonkeyPatch) -> list:
    """Patch the verification the CLI runs, recording the spec it was handed."""
    recorded: list[object] = []

    def fake_verify(spec, *, client=None):  # type: ignore[no-untyped-def]
        recorded.append(spec)
        return verification_of(cli_verification_status[0])

    monkeypatch.setattr(agency_connection, "verify_agency_connection", fake_verify)
    return recorded


cli_verification_status = [agency_connection.AgencyConnectionStatus.CONNECTED]


def run_cli(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], *argv: str) -> int:
    for name in (
        "FINPLAT_AGENCY_FRAPPE__BASE_URL",
        "FINPLAT_AGENCY_FRAPPE__INTEGRATION_USER",
        "FINPLAT_AGENCY_FRAPPE__COMPANY",
        "FINPLAT_AGENCY_FRAPPE__API_KEY",
        "FINPLAT_AGENCY_FRAPPE__API_SECRET",
        "FINPLAT_AGENCY_FRAPPE__SECRET_PATH",
        "FINPLAT_OPENBAO__BASE_URL",
        "FINPLAT_OPENBAO__TOKEN",
        "AGENCY_CREDENTIAL_HANDOFF_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return cli.main(list(argv))


def test_the_cli_resolves_the_agency_credential_from_openbao(
    monkeypatch: pytest.MonkeyPatch, recorded_verification: list, capsys: pytest.CaptureFixture
) -> None:
    reader = StubReader({"api_key": "agency-openbao-key", "api_secret": "agency-openbao-secret"})
    monkeypatch.setattr(cli, "_openbao_reader", lambda: reader)
    status = run_cli(
        monkeypatch,
        {**BASE_ENV, "FINPLAT_AGENCY_FRAPPE__SECRET_PATH": SECRET_PATH},
    )
    assert status == 0
    # The OpenBao reader was used on the real path, and the verification ran with the pair it
    # returned: the CLI resolves the credential exactly the way the deployed platform does.
    assert reader.paths == [SECRET_PATH]
    assert len(recorded_verification) == 1
    spec = recorded_verification[0]
    assert spec.api_key.get_secret_value() == "agency-openbao-key"
    assert spec.api_secret.get_secret_value() == "agency-openbao-secret"
    assert spec.integration_user == AGENCY_USER
    out = capsys.readouterr()
    assert "agency-openbao-key" not in out.out + out.err
    assert "agency-openbao-secret" not in out.out + out.err


def test_the_cli_uses_the_activation_handoff_file_when_it_is_the_one_source(
    monkeypatch: pytest.MonkeyPatch, recorded_verification: list, tmp_path: Path
) -> None:
    import json
    import os
    import stat

    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text(
        json.dumps({"api_key": "handoff-key", "api_secret": "handoff-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(0o600)
    status = run_cli(
        monkeypatch,
        {**BASE_ENV, "AGENCY_CREDENTIAL_HANDOFF_FILE": str(handoff)},
    )
    assert status == 0
    spec = recorded_verification[0]
    assert spec.api_key.get_secret_value() == "handoff-key"


def test_the_cli_uses_a_complete_direct_pair(
    monkeypatch: pytest.MonkeyPatch, recorded_verification: list
) -> None:
    status = run_cli(
        monkeypatch,
        {
            **BASE_ENV,
            "FINPLAT_AGENCY_FRAPPE__API_KEY": "direct-key",
            "FINPLAT_AGENCY_FRAPPE__API_SECRET": "direct-secret",
        },
    )
    assert status == 0
    assert recorded_verification[0].api_key.get_secret_value() == "direct-key"


def test_every_status_other_than_connected_is_a_nonzero_exit(
    monkeypatch: pytest.MonkeyPatch, recorded_verification: list
) -> None:
    for status in (
        agency_connection.AgencyConnectionStatus.AUTHENTICATION_FAILED,
        agency_connection.AgencyConnectionStatus.AUTHORIZATION_FAILED,
        agency_connection.AgencyConnectionStatus.SITE_CONFIGURATION_MISMATCH,
        agency_connection.AgencyConnectionStatus.INCOMPATIBLE_VERSION,
        agency_connection.AgencyConnectionStatus.UNREACHABLE,
    ):
        cli_verification_status[0] = status
        assert (
            run_cli(
                monkeypatch,
                {
                    **BASE_ENV,
                    "FINPLAT_AGENCY_FRAPPE__API_KEY": "k",
                    "FINPLAT_AGENCY_FRAPPE__API_SECRET": "s",
                },
            )
            == 1
        ), status
    cli_verification_status[0] = agency_connection.AgencyConnectionStatus.CONNECTED


def test_no_credential_source_is_a_configuration_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    with pytest.raises(SystemExit) as refusal:
        run_cli(monkeypatch, dict(BASE_ENV))
    assert refusal.value.code == 2
    assert "no Agency credential source" in capsys.readouterr().err


def test_two_credential_sources_are_refused_rather_than_prioritised(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, tmp_path: Path
) -> None:
    import json

    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text(
        json.dumps({"api_key": "handoff-key", "api_secret": "handoff-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(0o600)
    # handoff AND secret path
    with pytest.raises(SystemExit) as refusal:
        run_cli(
            monkeypatch,
            {
                **BASE_ENV,
                "AGENCY_CREDENTIAL_HANDOFF_FILE": str(handoff),
                "FINPLAT_AGENCY_FRAPPE__SECRET_PATH": SECRET_PATH,
            },
        )
    assert refusal.value.code == 2
    assert "more than one source" in capsys.readouterr().err

    # secret path AND direct pair
    with pytest.raises(SystemExit) as refusal:
        run_cli(
            monkeypatch,
            {
                **BASE_ENV,
                "FINPLAT_AGENCY_FRAPPE__SECRET_PATH": SECRET_PATH,
                "FINPLAT_AGENCY_FRAPPE__API_KEY": "direct-key",
            },
        )
    assert refusal.value.code == 2
    assert "exactly one authoritative source" in capsys.readouterr().err


def test_a_partial_direct_pair_is_a_configuration_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    with pytest.raises(SystemExit) as refusal:
        run_cli(
            monkeypatch,
            {**BASE_ENV, "FINPLAT_AGENCY_FRAPPE__API_KEY": "only-a-key"},
        )
    assert refusal.value.code == 2
    assert "partial direct credential" in capsys.readouterr().err


def test_a_secret_path_without_the_openbao_connection_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    env = {**BASE_ENV, "FINPLAT_AGENCY_FRAPPE__SECRET_PATH": SECRET_PATH}
    env.pop("FINPLAT_OPENBAO__TOKEN")
    with pytest.raises(SystemExit) as refusal:
        run_cli(monkeypatch, env)
    assert refusal.value.code == 2
    assert "FINPLAT_OPENBAO__BASE_URL and FINPLAT_OPENBAO__TOKEN" in capsys.readouterr().err


def test_an_unreadable_openbao_secret_is_a_configuration_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from finance_platform.integrations.base import PermanentError

    class RefusingReader:
        def read_kv(self, path: str):
            raise PermanentError("openbao", "read secret", "permission denied")

    monkeypatch.setattr(cli, "_openbao_reader", lambda: RefusingReader())
    with pytest.raises(SystemExit) as refusal:
        run_cli(
            monkeypatch,
            {**BASE_ENV, "FINPLAT_AGENCY_FRAPPE__SECRET_PATH": SECRET_PATH},
        )
    assert refusal.value.code == 2
    err = capsys.readouterr().err
    assert "could not be read from OpenBao" in err
    # The refusal names the path and the reason, never a credential value.
    assert "permission denied" in err


def test_the_handoff_file_with_broader_permissions_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    import json

    handoff = tmp_path / "agency-integration-credential.json"
    handoff.write_text(
        json.dumps({"api_key": "handoff-key", "api_secret": "handoff-secret"}),
        encoding="utf-8",
    )
    handoff.chmod(0o644)
    with pytest.raises(SystemExit) as refusal:
        run_cli(
            monkeypatch,
            {**BASE_ENV, "AGENCY_CREDENTIAL_HANDOFF_FILE": str(handoff)},
        )
    assert refusal.value.code == 2
    assert "must be 0600" in capsys.readouterr().err


def test_a_describe_run_reports_the_configured_state_without_contacting_the_site(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    status = run_cli(
        monkeypatch,
        {
            **BASE_ENV,
            "FINPLAT_AGENCY_FRAPPE__API_KEY": "k",
            "FINPLAT_AGENCY_FRAPPE__API_SECRET": "s",
        },
        "--describe",
    )
    assert status == 1  # configured, not verified: not CONNECTED, so nonzero
    out = capsys.readouterr().out
    assert "CONFIGURED_NOT_VERIFIED" in out
