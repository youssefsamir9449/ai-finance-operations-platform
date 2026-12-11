import json

import httpx

from finance_platform.integrations.frappe_press.client import FrappePressClient


def make(handler) -> FrappePressClient:
    return FrappePressClient(
        "https://press.example.test",
        api_key="key",
        api_secret="secret",
        client=httpx.Client(
            base_url="https://press.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )


def test_site_creation_uses_the_whitelisted_method():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"job": "JOB-1"}})

    job = make(handler).create_site("acme.frappe.test")
    assert captured["path"] == "/api/method/press.api.site.new"
    assert captured["body"] == {"site": "acme.frappe.test"}
    assert job.job_id == "JOB-1"


def test_backup_history_is_read():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": [{"name": "b1", "status": "Success"}]})

    history = make(handler).backup_history("acme.frappe.test")
    assert history[0]["status"] == "Success"


def test_site_state_is_read_back():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/resource/Site/acme.frappe.test"
        return httpx.Response(200, json={"data": {"name": "acme.frappe.test", "status": "Active"}})

    assert make(handler).get_site("acme.frappe.test")["status"] == "Active"
