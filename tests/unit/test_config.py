"""Configuration: two credential models, one of which has no global credentials at all.

The agency Site is one Site with one section. A customer Site is reached through that customer's own
binding and its own OpenBao reference, so there is no global customer URL, API key or API secret to
require, to share, or to leave lying in an environment file.
"""

import pytest

from finance_platform.config import (
    ConfigurationError,
    Environment,
    IntegrationState,
    Settings,
    TemporalSettings,
    load_settings,
)


def test_local_settings_need_no_integrations():
    settings = Settings(environment=Environment.LOCAL)
    report = settings.readiness()
    assert report.ready is True
    assert report.required_missing == ()
    for name in ("agency_frappe", "euron", "frappe_press", "docling", "openbao", "temporal"):
        assert report.states[name] == "unconfigured", name


def test_customer_erpnext_is_not_a_global_dependency():
    """There is no shared customer credential, so there is nothing global to be missing."""
    settings = Settings(environment=Environment.PRODUCTION)
    report = settings.readiness()
    assert "erpnext" not in report.states
    assert "erpnext" not in report.required_missing
    assert "agency_frappe" in report.required_missing


def test_production_requires_its_dependencies():
    settings = Settings(environment=Environment.PRODUCTION)
    report = settings.readiness()
    assert report.ready is False
    assert "agency_frappe" in report.required_missing
    assert "temporal" in report.required_missing
    with pytest.raises(ConfigurationError) as exc:
        settings.validate_for_environment()
    assert "required integrations are not configured" in str(exc.value)


def test_a_partially_configured_section_is_invalid():
    settings = Settings(agency_frappe={"base_url": "https://agency.frappe.test"})  # type: ignore[arg-type]
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID
    with pytest.raises(ConfigurationError):
        settings.validate_for_environment()


def test_the_agency_secret_path_is_a_complete_credential_source():
    settings = Settings(  # type: ignore[arg-type]
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "company": "Agency Studio LLC",
        }
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.CONFIGURED


def test_a_secret_path_and_a_direct_pair_together_are_invalid():
    settings = Settings(  # type: ignore[arg-type]
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "api_key": "k",
            "api_secret": "s",
            "company": "Agency Studio LLC",
        }
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID


def test_a_partial_direct_pair_is_invalid_but_a_secret_path_is_not():
    settings = Settings(  # type: ignore[arg-type]
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "k",
            "company": "Agency Studio LLC",
        }
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID


def test_the_agency_company_is_part_of_the_agency_connection():
    settings = Settings(
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "k",
            "api_secret": "s",
        }  # type: ignore[arg-type]
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID


def test_plain_http_is_refused_outside_local():
    settings = Settings(
        environment=Environment.STAGING,
        agency_frappe={
            "base_url": "http://agency.frappe.test",
            "api_key": "k",
            "api_secret": "s",
            "company": "Agency Studio LLC",
        },  # type: ignore[arg-type]
    )
    with pytest.raises(ConfigurationError) as exc:
        settings.validate_for_environment()
    assert "https" in str(exc.value)


def test_debug_logging_is_refused_in_production():
    settings = Settings(environment=Environment.PRODUCTION, log_level="DEBUG")
    with pytest.raises(ConfigurationError) as exc:
        settings.validate_for_environment()
    assert "debug logging" in str(exc.value)


def test_secrets_are_not_in_repr():
    settings = Settings(
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "integration-key",
            "api_secret": "super-secret-token",
            "company": "Agency Studio LLC",
        }  # type: ignore[arg-type]
    )
    assert "super-secret-token" not in repr(settings)
    assert "integration-key" not in repr(settings)
    assert settings.agency_frappe.state() is IntegrationState.CONFIGURED


def test_env_prefix_and_nesting(monkeypatch):
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__BASE_URL", "https://agency.frappe.test")
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__API_KEY", "key")
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__API_SECRET", "secret")
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__COMPANY", "Agency Studio LLC")
    settings = load_settings()
    assert settings.integration_states()["agency_frappe"] is IntegrationState.CONFIGURED


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_deployed_agency_url_and_company_without_credentials_are_invalid(environment):
    settings = Settings(
        environment=environment,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "company": "Agency Studio LLC",
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
    )
    report = settings.readiness()
    assert report.states["agency_frappe"] == "invalid"
    assert "agency_frappe" in report.required_missing
    with pytest.raises(ConfigurationError) as exc:
        settings.validate_for_environment()
    assert "explicit credential source" in str(exc.value)


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_deployed_agency_direct_credentials_require_explicit_policy_opt_in(environment):
    values = {
        "base_url": "https://agency.frappe.test",
        "api_key": "integration-key",
        "api_secret": "integration-secret",
        "company": "Agency Studio LLC",
        "integration_user": "finplat-agency@example.test",
    }
    settings = Settings(
        environment=environment,
        agency_frappe=values,  # type: ignore[arg-type]
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID

    permitted = Settings(
        environment=environment,
        agency_frappe={**values, "allow_direct_credentials": True},  # type: ignore[arg-type]
    )
    assert permitted.integration_states()["agency_frappe"] is IntegrationState.CONFIGURED


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_deployed_agency_secret_path_requires_a_configured_openbao_connection(environment):
    settings = Settings(
        environment=environment,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "company": "Agency Studio LLC",
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID
    assert "agency_frappe" in settings.readiness().required_missing


@pytest.mark.parametrize("environment", [Environment.STAGING, Environment.PRODUCTION])
def test_deployed_agency_secret_path_requires_a_designated_integration_identity(environment):
    settings = Settings(
        environment=environment,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "secret_path": "platform/agency-frappe",
            "company": "Agency Studio LLC",
        },  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "token"},
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID


def test_local_agency_without_a_credential_source_remains_optional():
    settings = Settings(
        environment=Environment.LOCAL,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "company": "Agency Studio LLC",
        },  # type: ignore[arg-type]
    )
    # Local composition stays flexible; the deployment policy is applied only in Staging/Production.
    assert settings.integration_states()["agency_frappe"] is IntegrationState.CONFIGURED


def test_an_empty_direct_secret_does_not_count_as_a_credential_source():
    settings = Settings(
        environment=Environment.PRODUCTION,
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "integration-key",
            "api_secret": "   ",
            "company": "Agency Studio LLC",
            "integration_user": "finplat-agency@example.test",
        },  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "token"},
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID


def test_production_requires_the_agency_frappe_connection():
    settings = Settings(environment=Environment.PRODUCTION)
    report = settings.readiness()
    assert "agency_frappe" in report.required_missing
    assert "fuorix" not in report.required_missing
    assert "fuorix" not in report.states


def test_a_partially_configured_agency_frappe_section_is_invalid():
    settings = Settings(
        agency_frappe={"base_url": "https://agency.frappe.test"}  # type: ignore[arg-type]
    )
    assert settings.integration_states()["agency_frappe"] is IntegrationState.INVALID
    with pytest.raises(ConfigurationError):
        settings.validate_for_environment()


def test_the_agency_frappe_connection_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__BASE_URL", "https://agency.frappe.test")
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__API_KEY", "integration-key")
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__API_SECRET", "integration-secret")
    monkeypatch.setenv("FINPLAT_AGENCY_FRAPPE__COMPANY", "Agency Studio LLC")
    settings = load_settings()
    assert settings.integration_states()["agency_frappe"] is IntegrationState.CONFIGURED


def test_a_fuorix_section_is_no_longer_accepted():
    """The retired integration's configuration is rejected outright, not ignored."""
    with pytest.raises(Exception):
        Settings(fuorix={"base_url": "https://fuorix.example.test"})  # type: ignore[arg-type]


# -- the credential model ------------------------------------------------
def test_a_global_customer_erpnext_credential_is_not_part_of_the_settings():
    """A shared customer credential cannot be configured, so it cannot be shared by accident."""
    with pytest.raises(Exception):
        Settings(
            erpnext={
                "base_url": "https://erp.example.test",
                "api_key": "k",
                "api_secret": "s",
            }  # type: ignore[arg-type]
        )


def test_a_global_customer_credential_in_the_environment_is_refused(monkeypatch):
    monkeypatch.setenv("FINPLAT_ERPNEXT__BASE_URL", "https://erp.example.test")
    monkeypatch.setenv("FINPLAT_ERPNEXT__API_KEY", "shared-key")
    monkeypatch.setenv("FINPLAT_ERPNEXT__API_SECRET", "shared-secret")
    with pytest.raises(ConfigurationError) as exc:
        load_settings()
    assert "per customer from OpenBao" in str(exc.value)


def test_shared_client_settings_keep_the_protocol_defaults():
    settings = Settings()
    assert settings.frappe_client.api_version == "v2"
    assert settings.frappe_client.timeout_seconds > 0


def test_temporal_has_no_default_host():
    """A default of localhost:7233 would let production look configured while pointing nowhere."""
    assert TemporalSettings().host is None
    assert TemporalSettings().state() is IntegrationState.UNCONFIGURED


def test_production_requires_a_durable_idempotency_store():
    settings = Settings(environment=Environment.PRODUCTION)
    with pytest.raises(ConfigurationError) as exc:
        settings.validate_for_environment()
    assert "idempotency" in str(exc.value)


def test_production_readiness_is_not_claimed_from_configuration_alone():
    """Configuration readiness outside local development is never reported as readiness."""
    settings = Settings(
        environment=Environment.PRODUCTION,
        idempotency_db_path="/var/lib/finance-platform/idempotency.db",
        agency_frappe={
            "base_url": "https://agency.frappe.test",
            "api_key": "k",
            "api_secret": "s",
            "company": "Agency Studio LLC",
            "integration_user": "finplat-agency@example.test",
            # A deployed Agency section needs an explicit credential policy; this test is about
            # readiness not being claimed from configuration, so the policy is satisfied here.
            "allow_direct_credentials": True,
        },  # type: ignore[arg-type]
        euron={"base_url": "https://euron.test", "api_key": "k", "project_id": "p"},  # type: ignore[arg-type]
        frappe_press={"base_url": "https://press.test", "api_key": "k", "api_secret": "s"},  # type: ignore[arg-type]
        docling={"base_url": "https://docling.test"},  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "t"},  # type: ignore[arg-type]
        temporal={"host": "temporal.internal:7233"},  # type: ignore[arg-type]
    )
    report = settings.readiness()
    assert report.required_missing == ()
    # Every dependency is configured, and nothing has been probed yet.
    assert report.probe == "not_probed"
    assert report.ready is False
