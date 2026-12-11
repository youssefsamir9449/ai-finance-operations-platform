import pytest

from finance_platform.config import (
    ConfigurationError,
    Environment,
    IntegrationState,
    Settings,
    load_settings,
)


def test_local_settings_need_no_integrations():
    settings = Settings(environment=Environment.LOCAL)
    report = settings.readiness()
    assert report.ready is True
    assert report.required_missing == ()
    for name in ("agency_frappe", "euron", "erpnext", "frappe_press", "docling", "openbao"):
        assert report.states[name] == "unconfigured", name


def test_production_requires_its_dependencies():
    settings = Settings(environment=Environment.PRODUCTION)
    report = settings.readiness()
    assert report.ready is False
    assert "erpnext" in report.required_missing
    with pytest.raises(ConfigurationError) as exc:
        settings.validate_for_environment()
    assert "required integrations are not configured" in str(exc.value)


def test_partially_configured_section_is_invalid():
    settings = Settings(erpnext={"base_url": "https://erp.example.test"})  # type: ignore[arg-type]
    assert settings.integration_states()["erpnext"] is IntegrationState.INVALID
    with pytest.raises(ConfigurationError):
        settings.validate_for_environment()


def test_plain_http_is_refused_outside_local():
    settings = Settings(
        environment=Environment.STAGING,
        erpnext={
            "base_url": "http://erp.example.test",
            "api_key": "k",
            "api_secret": "s",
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
        }  # type: ignore[arg-type]
    )
    assert "super-secret-token" not in repr(settings)
    assert "integration-key" not in repr(settings)
    assert settings.agency_frappe.state() is IntegrationState.CONFIGURED


def test_env_prefix_and_nesting(monkeypatch):
    monkeypatch.setenv("FINPLAT_ERPNEXT__BASE_URL", "https://erp.example.test")
    monkeypatch.setenv("FINPLAT_ERPNEXT__API_KEY", "key")
    monkeypatch.setenv("FINPLAT_ERPNEXT__API_SECRET", "secret")
    settings = load_settings()
    assert settings.integration_states()["erpnext"] is IntegrationState.CONFIGURED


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
    settings = load_settings()
    assert settings.integration_states()["agency_frappe"] is IntegrationState.CONFIGURED


def test_a_fuorix_section_is_no_longer_accepted():
    """The retired integration's configuration is rejected outright, not ignored."""
    with pytest.raises(Exception):
        Settings(fuorix={"base_url": "https://fuorix.example.test"})  # type: ignore[arg-type]
