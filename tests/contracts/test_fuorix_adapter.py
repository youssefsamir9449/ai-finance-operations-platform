import httpx
import pytest

from finance_platform.integrations.base import AuthenticationError, PermanentError
from finance_platform.integrations.fuorix.client import FuorixClient


def make(handler) -> FuorixClient:
    return FuorixClient(
        "https://fuorix.example.test",
        token="jwt",
        client=httpx.Client(
            base_url="https://fuorix.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )


def test_reads_a_client():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer jwt"
        return httpx.Response(200, json={"id": "c-1", "name": "Acme"})

    assert make(handler).get_client("c-1")["name"] == "Acme"


def test_operational_task_is_created_once():
    created = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=created)
        body = __import__("json").loads(request.content)
        created.append(
            {"id": "task-1", "status": "open", "description": body["description"]}
        )
        return httpx.Response(200, json={"id": "task-1", "status": "open"})

    client = make(handler)
    first = client.ensure_task(
        project_id="p-1",
        title="Request corrected invoice",
        description="Ask the supplier",
        reference="proc-1:step-3",
    )
    second = client.ensure_task(
        project_id="p-1",
        title="Request corrected invoice",
        description="Ask the supplier",
        reference="proc-1:step-3",
    )
    assert first.created is True
    assert second.created is False
    assert second.task_id == "task-1"


def test_authentication_failure_is_permanent():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Not authenticated"})

    with pytest.raises(AuthenticationError):
        make(handler).get_client("c-1")


def test_missing_client_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "not found"})

    with pytest.raises(PermanentError):
        make(handler).require_client("c-9")
