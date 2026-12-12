"""Readiness says which answer it got, not only that it was not a pass.

"Could not be taken" and "the app is not installed" used to look the same to an operator, and a probe
refused by permission looked like a missing app. Each reason now has its own state, its own line in the
report, and a test here. None of them is ever a ready state.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from finance_platform.config import ReadinessState
from finance_platform.integrations.base import CapabilityReason
from finance_platform.integrations.frappe.client import FrappeClient
from finance_platform.security.context import AuthorizationError
from finance_platform.integrations.readiness import (
    CapabilityCheck,
    CapabilityReport,
    TemporalUnreachable,
    check_temporal,
    deployment_readiness,
)
from finance_platform.config import Settings


def client(responder) -> FrappeClient:  # type: ignore[no-untyped-def]
    return FrappeClient(
        "https://agency.frappe.test",
        api_key="integration-key",
        api_secret="integration-secret",
        client=httpx.Client(
            base_url="https://agency.frappe.test", transport=httpx.MockTransport(responder)
        ),
        sleep=lambda _s: None,
    )


def probe_with(response: httpx.Response) -> Any:
    return client(lambda _request: response).probe_doctype("CRM Lead")


# -- one test per answer the Site can give ------------------------------
def test_a_readable_doctype_is_available():
    probe = probe_with(httpx.Response(200, json={"data": [{"name": "CRM-LEAD-1"}]}))
    assert probe.available is True
    assert probe.reason is CapabilityReason.AVAILABLE


def test_an_empty_list_still_proves_the_doctype_is_there():
    probe = probe_with(httpx.Response(200, json={"data": []}))
    assert probe.available is True


def test_a_missing_app_is_not_installed():
    probe = probe_with(httpx.Response(404, json={"exc_type": "DoesNotExistError"}))
    assert probe.available is False
    assert probe.reason is CapabilityReason.NOT_INSTALLED


def test_a_refused_read_is_permission_denied_not_a_missing_app():
    probe = probe_with(httpx.Response(403, json={"exc_type": "PermissionError"}))
    assert probe.available is False
    assert probe.reason is CapabilityReason.PERMISSION_DENIED


def test_a_malformed_answer_is_its_own_reason():
    probe = probe_with(httpx.Response(200, json={"data": None}))
    assert probe.available is False
    assert probe.reason is CapabilityReason.MALFORMED


def test_a_timeout_is_a_service_failure():
    def responder(_request):  # type: ignore[no-untyped-def]
        raise httpx.ReadTimeout("timed out", request=None)

    assert client(responder).probe_doctype("CRM Lead").reason is CapabilityReason.TIMEOUT


def test_a_server_error_is_a_service_failure():
    probe = probe_with(httpx.Response(503, json={"exc_type": "ServiceUnavailable"}))
    assert probe.available is False
    assert probe.reason is CapabilityReason.SERVICE_UNAVAILABLE


def test_a_rejected_credential_is_not_a_capability_answer_at_all():
    """A wrong credential is the deployment's problem, not one DocType's, so it still propagates."""
    from finance_platform.integrations.base import AuthenticationError

    with pytest.raises(AuthenticationError):
        probe_with(httpx.Response(401, json={"exc_type": "AuthenticationError"}))


def test_a_refusal_from_the_platforms_own_boundary_is_not_a_capability_answer():
    """The actual internal boundary exception propagates unchanged, not as a capability reason."""
    error = AuthorizationError("the boundary refused this request")

    class Refusing(FrappeClient):
        def request(self, method, path, **kw):  # type: ignore[no-untyped-def]
            raise error

    refusing = Refusing(
        "https://agency.frappe.test",
        api_key="k",
        api_secret="s",
        client=httpx.Client(
            base_url="https://agency.frappe.test",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": []})),
        ),
        sleep=lambda _s: None,
    )
    with pytest.raises(AuthorizationError) as caught:
        refusing.probe_doctype("CRM Lead")
    assert caught.value is error


# -- the reason reaches the readiness answer ---------------------------
def test_an_unavailable_capability_without_a_reason_defaults_consistently():
    check = CapabilityCheck("crm:CRM Lead", False)
    report = CapabilityReport((check,))

    assert check.reason is CapabilityReason.NOT_ESTABLISHED
    assert check.state is ReadinessState.NOT_ESTABLISHED
    assert report.as_dict() == {"crm:CRM Lead": "missing"}
    assert report.reasons() == {"crm:CRM Lead": "not_established"}
    assert report.details() == {}
    payload = deployment_readiness(Settings(), report).as_dict()
    assert payload["capabilities"] == {"crm:CRM Lead": "missing"}
    assert payload["capability_reasons"] == {"crm:CRM Lead": "not_established"}
    assert payload["status"] == "degraded"


def test_an_available_capability_without_a_reason_defaults_consistently():
    check = CapabilityCheck("crm:CRM Lead", True)
    report = CapabilityReport((check,))

    assert check.reason is CapabilityReason.AVAILABLE
    assert check.state is ReadinessState.HEALTHY
    assert report.as_dict() == {"crm:CRM Lead": "available"}
    assert report.reasons() == {"crm:CRM Lead": "available"}


@pytest.mark.parametrize(
    ("available", "reason"),
    [
        (False, CapabilityReason.AVAILABLE),
        (True, CapabilityReason.NOT_INSTALLED),
    ],
)
def test_explicitly_contradictory_capability_answers_are_rejected(available, reason):
    with pytest.raises(ValueError):
        CapabilityCheck("crm:CRM Lead", available, reason=reason)


@pytest.mark.parametrize(
    ("reason", "state"),
    [
        (CapabilityReason.NOT_INSTALLED, ReadinessState.CAPABILITY_UNAVAILABLE),
        (CapabilityReason.PERMISSION_DENIED, ReadinessState.PERMISSION_DENIED),
        (CapabilityReason.AUTHORIZATION_UNAVAILABLE, ReadinessState.AUTHORIZATION_UNAVAILABLE),
        (CapabilityReason.MALFORMED, ReadinessState.MALFORMED_RESPONSE),
        (CapabilityReason.TIMEOUT, ReadinessState.SERVICE_UNAVAILABLE),
        (CapabilityReason.SERVICE_UNAVAILABLE, ReadinessState.SERVICE_UNAVAILABLE),
        (CapabilityReason.NOT_ESTABLISHED, ReadinessState.NOT_ESTABLISHED),
        (CapabilityReason.NOT_PROBED, ReadinessState.NOT_PROBED),
    ],
)
def test_every_reason_maps_to_a_state_that_is_not_ready(reason, state):  # type: ignore[no-untyped-def]
    check = CapabilityCheck("crm:CRM Lead", False, "detail", reason=reason)
    assert check.state is state
    assert check.state is not ReadinessState.HEALTHY


def test_an_available_check_is_the_only_healthy_one():
    assert (
        CapabilityCheck("crm:CRM Lead", True, reason=CapabilityReason.AVAILABLE).state
        is ReadinessState.HEALTHY
    )


def test_the_report_exposes_the_reason_and_the_detail():
    report = CapabilityReport(
        (
            CapabilityCheck(
                "crm:CRM Lead", False, "this credential may not read the DocType",
                reason=CapabilityReason.PERMISSION_DENIED,
            ),
            CapabilityCheck("crm:CRM Deal", True, reason=CapabilityReason.AVAILABLE),
        )
    )
    assert report.as_dict() == {"crm:CRM Lead": "missing", "crm:CRM Deal": "available"}
    assert report.reasons() == {
        "crm:CRM Lead": "permission_denied",
        "crm:CRM Deal": "available",
    }
    assert report.details() == {"crm:CRM Lead": "this credential may not read the DocType"}
    assert report.missing == ("crm:CRM Lead",)


def test_temporal_that_does_not_answer_is_a_service_failure():
    class Dead:
        def probe(self) -> None:
            raise TemporalUnreachable("Temporal at temporal:7233 did not answer")

    check = check_temporal(Dead())
    assert check.available is False
    assert check.state is ReadinessState.SERVICE_UNAVAILABLE


def test_no_temporal_probe_is_not_probed():
    check = check_temporal(None)
    assert check.state is ReadinessState.NOT_PROBED
    assert check.reason is CapabilityReason.NOT_PROBED


def test_an_unexpected_probe_failure_is_not_established():
    class Broken:
        def probe(self) -> None:
            raise ValueError("something else")

    check = check_temporal(Broken())
    assert check.state is ReadinessState.NOT_ESTABLISHED


def test_the_readyz_payload_carries_the_reasons():
    settings = Settings()
    report = deployment_readiness(
        settings,
        CapabilityReport(
            (
                CapabilityCheck(
                    "crm:CRM Lead", False, "this credential may not read the DocType",
                    reason=CapabilityReason.PERMISSION_DENIED,
                ),
            )
        ),
    )
    payload = report.as_dict()
    assert payload["capability_reasons"] == {"crm:CRM Lead": "permission_denied"}
    assert payload["capability_details"] == {
        "crm:CRM Lead": "this credential may not read the DocType"
    }
    assert payload["status"] == "degraded"
    assert report.ready is False


def test_a_detail_never_carries_a_credential():
    """The probes read metadata; the only text they add is the reason, never a header or a key."""
    probe = probe_with(httpx.Response(403, json={"exc_type": "PermissionError"}))
    for leak in ("integration-key", "integration-secret", "Authorization"):
        assert leak not in probe.detail
