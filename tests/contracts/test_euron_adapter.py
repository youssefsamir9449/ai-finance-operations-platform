import httpx
import pytest

from finance_platform.integrations.base import ConflictError, TransientError
from finance_platform.integrations.euron.client import EuronClient, RunBudgetExceeded


def make(handler, **kw) -> EuronClient:
    return EuronClient(
        "https://euron.example.test",
        api_key="aos_key",
        project_id="proj-a",
        client=httpx.Client(
            base_url="https://euron.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
        **kw,
    )


def test_start_run_sends_project_scope_and_idempotency():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["project"] = request.headers.get("x-project-id")
        captured["idempotency"] = request.headers.get("idempotency-key")
        return httpx.Response(201, json={"id": "run-1", "status": "queued"})

    run = make(handler).start_agent_run(
        "agent-a", task="review", idempotency_key="idem-1"
    )
    assert run.run_id == "run-1"
    assert captured["auth"] == "Bearer aos_key"
    assert captured["project"] == "proj-a"
    assert captured["idempotency"] == "idem-1"


def test_budget_exceeded_is_a_non_retryable_stop():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"id": "run-2", "status": "budget_exceeded"})

    with pytest.raises(RunBudgetExceeded):
        make(handler).start_agent_run("agent-a", task="review", idempotency_key="idem-2")


def test_conflict_is_permanent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": {"code": "duplicate_key"}})

    with pytest.raises(ConflictError):
        make(handler).start_agent_run("agent-a", task="review", idempotency_key="idem-3")


def test_transient_failure_is_retried_once_then_succeeds():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(201, json={"id": "run-3", "status": "completed", "output": {"narrative": "ok"}})

    run = make(handler).start_agent_run("agent-a", task="review", idempotency_key="idem-4")
    assert run.succeeded
    assert attempts["n"] == 2


def test_missing_run_id_is_a_permanent_error():
    from finance_platform.integrations.base import PermanentError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"status": "queued"})

    with pytest.raises(PermanentError):
        make(handler).start_agent_run("agent-a", task="review", idempotency_key="idem-5")
