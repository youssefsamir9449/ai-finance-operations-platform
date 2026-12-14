"""The reusable adapter: headers are rebuilt per attempt, so a refreshed token is what goes out."""

from __future__ import annotations

import httpx
import pytest

from finance_platform.integrations.base import (
    AuthenticationError,
    HttpAdapter,
    PermanentError,
    TransientError,
)


class RotatingTokenAdapter(HttpAdapter):
    """An adapter with a session that changes when it re-authenticates."""

    service = "fake"

    def __init__(self, **kw):
        super().__init__("https://fake.example.test", **kw)
        self.token = "token-1"
        self.reauths = 0

    def _default_headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}

    def _reauth(self) -> bool:
        self.reauths += 1
        self.token = f"token-{self.reauths + 1}"
        return True


def make(handler, adapter_cls=RotatingTokenAdapter, **kw):
    return adapter_cls(
        client=httpx.Client(
            base_url="https://fake.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
        **kw,
    )


def test_retry_after_reauth_carries_the_new_token():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        seen.append(token)
        if token != "token-2":
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, json={"ok": True})

    adapter = make(handler)
    assert adapter.request("GET", "/x", idempotent=True).json() == {"ok": True}
    assert seen == ["token-1", "token-2"], "the retry must carry the refreshed token"
    assert adapter.reauths == 1


def test_correlation_and_explicit_headers_survive_the_rebuild():
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.headers))
        return httpx.Response(200, json={})

    from finance_platform.logging import correlation_context

    adapter = make(handler)
    with correlation_context("fin-abc"):
        adapter.request("GET", "/x", headers={"X-Custom": "1", "Accept": "text/csv"})
    assert captured["x-correlation-id"] == "fin-abc"
    assert captured["x-custom"] == "1"
    assert captured["accept"] == "text/csv", "an explicit header wins over the adapter default"
    assert captured["authorization"] == "Bearer token-1"


def test_reauth_happens_once_only():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("authorization", ""))
        return httpx.Response(401, json={"detail": "nope"})

    adapter = make(handler)
    with pytest.raises(AuthenticationError):
        adapter.request("GET", "/x", idempotent=True)
    assert len(calls) == 2, "one attempt, one retry, then fail"
    assert adapter.reauths == 1


def test_auth_endpoints_opt_out_of_reauth():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"detail": "nope"})

    adapter = make(handler)
    with pytest.raises(AuthenticationError):
        adapter.request("POST", "/login", json={"u": "x"}, allow_reauth=False)
    assert calls["n"] == 1
    assert adapter.reauths == 0


def test_transient_failures_keep_their_retry_behaviour():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"ok": True})

    adapter = make(handler)
    assert adapter.request("GET", "/x", idempotent=True).status_code == 200
    assert attempts["n"] == 3
    assert adapter.reauths == 0


def test_non_idempotent_transient_failure_is_not_retried():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(503, text="unavailable")

    adapter = make(handler)
    with pytest.raises(TransientError):
        adapter.request("POST", "/x", idempotent=False)
    assert attempts["n"] == 1


def test_forbidden_is_permanent_and_never_reauthenticates():
    from finance_platform.integrations.base import ForbiddenError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "no"})

    adapter = make(handler)
    with pytest.raises(ForbiddenError):
        adapter.request("GET", "/x", idempotent=True)
    assert adapter.reauths == 0


def test_client_error_is_permanent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "bad payload"})

    adapter = make(handler)
    with pytest.raises(PermanentError):
        adapter.request("POST", "/x")


def test_reauth_log_does_not_expose_operation_values(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != "Bearer token-2":
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, json={"ok": True})

    adapter = make(handler)
    sensitive_operation = "POST /auth?access_token=canary-secret"

    with caplog.at_level("INFO", logger="finance_platform.integrations"):
        adapter.request("GET", "/resource", idempotent=True, operation=sensitive_operation)

    assert "credentials refreshed after 401" in caplog.text
    assert "canary-secret" not in caplog.text
    record = next(
        record for record in caplog.records
        if record.getMessage() == "credentials refreshed after 401"
    )
    assert record.service == "fake"
    assert not hasattr(record, "operation")


def test_retry_log_does_not_expose_operation_values(caplog):
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"ok": True})

    adapter = make(handler)
    sensitive_operation = "POST /resource?api_key=canary-secret"

    with caplog.at_level("WARNING", logger="finance_platform.integrations"):
        response = adapter.request(
            "POST", "/resource", idempotent=True, operation=sensitive_operation
        )

    assert response.status_code == 200
    assert "external call failed; retrying" in caplog.text
    assert "canary-secret" not in caplog.text
    record = next(
        record for record in caplog.records
        if record.getMessage() == "external call failed; retrying"
    )
    assert record.service == "fake"
    assert record.attempt == 1
    assert record.status_code == 503
    assert not hasattr(record, "operation")
