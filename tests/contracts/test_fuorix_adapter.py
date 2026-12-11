"""Fuorix authentication contract.

The mechanism under test is the one the docs and config describe: a dedicated service account,
email + password login, an access token with a readable `exp`, proactive refresh, one refresh on
401 with a fresh-login fallback, a 403 refused without re-authentication, and a revoked account
failing closed.

The fake issues a genuinely new access token every time and rejects the previous one, so a request
retried with a stale Authorization header cannot pass. Every assertion about "which token went out"
is made on the header the fake actually received.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from finance_platform.integrations.base import AuthenticationError, ForbiddenError, PermanentError
from finance_platform.integrations.fuorix.client import FuorixClient, jwt_expiry


def make_jwt(exp: datetime) -> str:
    def b64(payload: dict) -> str:
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{b64({'alg': 'HS256', 'typ': 'JWT'})}.{b64({'sub': 'svc', 'exp': int(exp.timestamp())})}.sig"


class FakeFuorixAuth:
    """Minimal Fuorix auth server: login, refresh, and one read endpoint.

    Every issued access token is distinct and supersedes the previous one, which is what makes a
    stale-header retry observable.
    """

    def __init__(
        self,
        *,
        access_ttl: timedelta = timedelta(hours=1),
        reject_login: bool = False,
        reject_refresh: bool = False,
        read_status: int = 200,
    ) -> None:
        self.access_ttl = access_ttl
        self.reject_login = reject_login
        self.reject_refresh = reject_refresh
        self.read_status = read_status
        self.now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
        self.logins = 0
        self.refreshes = 0
        self.reads = 0
        self.issued_tokens: list[str] = []
        self.used_tokens: list[str] = []
        self.valid_access: set[str] = set()
        self.refresh_token = "refresh-1"
        self._issued = 0

    def _issue(self) -> dict:
        self._issued += 1
        # unique per issue, and outside the client's refresh skew so only the expiry test refreshes
        access = make_jwt(self.now + self.access_ttl + timedelta(seconds=self._issued))
        self.issued_tokens.append(access)
        self.valid_access = {access}
        return {
            "access_token": access,
            "refresh_token": self.refresh_token,
            "token_type": "bearer",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content or b"{}")
        if path == "/api/v1/auth/login":
            self.logins += 1
            if self.reject_login:
                return httpx.Response(401, json={"detail": "Invalid credentials"})
            assert body["email"] == "svc-platform@agency.test"
            return httpx.Response(200, json=self._issue())
        if path == "/api/v1/auth/refresh":
            self.refreshes += 1
            if self.reject_refresh or body.get("refresh_token") != self.refresh_token:
                return httpx.Response(401, json={"detail": "Invalid refresh token"})
            return httpx.Response(200, json=self._issue())
        self.reads += 1
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.used_tokens.append(token)
        if token not in self.valid_access:
            return httpx.Response(401, json={"detail": "Invalid or expired token"})
        if self.read_status != 200:
            return httpx.Response(self.read_status, json={"detail": "Forbidden"})
        return httpx.Response(200, json={"id": "c-1", "name": "Acme"})

    def client(self, *, clock=None) -> FuorixClient:
        return FuorixClient(
            "https://fuorix.example.test",
            service_email="svc-platform@agency.test",
            service_password="from-openbao",
            client=httpx.Client(
                base_url="https://fuorix.example.test",
                transport=httpx.MockTransport(self.handler),
            ),
            sleep=lambda _s: None,
            clock=clock or (lambda: self.now),
        )


# -- A: reactive 401 recovery uses the new token ----------------------------


def test_reactive_401_refresh_uses_the_new_token_and_no_extra_login():
    server = FakeFuorixAuth()
    client = server.client()
    client.get_client("c-1")
    first_token = server.issued_tokens[0]

    server.valid_access = set()  # the server no longer accepts the access token
    assert client.get_client("c-1")["name"] == "Acme"

    assert server.refreshes == 1, "exactly one refresh"
    assert server.logins == 1, "no unnecessary login"
    assert server.reads == 3, "first call, rejected retry attempt, accepted retry"
    assert server.used_tokens[1] == first_token, "the first attempt carried the old token"
    refreshed = server.issued_tokens[-1]
    assert refreshed != first_token
    assert server.used_tokens[-1] == refreshed, "the retry carried the refreshed token"
    assert server.used_tokens[-1] in server.valid_access


# -- B: rejected refresh during proactive renewal falls back to login -------


def test_rejected_refresh_during_proactive_renewal_falls_back_to_login():
    server = FakeFuorixAuth(access_ttl=timedelta(seconds=5), reject_refresh=True)
    client = server.client()
    client.get_client("c-1")
    old_token = server.issued_tokens[0]

    # the token is inside the refresh skew, so this call renews before it goes out
    assert client.get_client("c-1")["name"] == "Acme"

    assert server.refreshes == 1, "one proactive refresh attempt"
    assert server.logins == 2, "one initial login, one fallback login"
    assert server.used_tokens[-1] == server.issued_tokens[-1], "the login token was used"
    assert server.used_tokens[-1] != old_token, "the expired token was not reused"
    assert server.reads == 2, "no extra API call was needed"


# -- C: stale refresh token falls back to login, retry uses the login token --


def test_stale_refresh_token_falls_back_to_login_and_retries_with_the_new_token():
    server = FakeFuorixAuth()
    client = server.client()
    client.get_client("c-1")

    server.valid_access = set()
    server.refresh_token = "rotated-elsewhere"  # the stored refresh token is no longer valid
    assert client.get_client("c-1")["name"] == "Acme"

    assert server.refreshes == 1
    assert server.logins == 2
    login_token = server.issued_tokens[-1]
    assert server.used_tokens[-1] == login_token
    assert server.used_tokens[-1] in server.valid_access


# -- D: a revoked account fails closed --------------------------------------


def test_revoked_account_fails_closed_without_looping():
    server = FakeFuorixAuth(reject_login=True)
    with pytest.raises(AuthenticationError):
        server.client().get_client("c-1")
    assert server.logins == 1, "one login attempt only"
    assert server.reads == 0, "no API call without credentials"
    assert server.refreshes == 0


def test_account_revoked_mid_flight_fails_closed():
    server = FakeFuorixAuth()
    client = server.client()
    client.get_client("c-1")

    server.valid_access = set()
    server.reject_refresh = True
    server.reject_login = True
    with pytest.raises(AuthenticationError):
        client.get_client("c-1")

    assert server.refreshes == 1
    assert server.logins == 2, "initial login plus one failed fallback login"
    assert server.reads == 2, "no retry loop after the fallback failed"


# -- E: a permission failure is not an authentication failure ---------------


def test_permission_the_account_does_not_hold_is_refused_without_reauth():
    server = FakeFuorixAuth(read_status=403)
    with pytest.raises(ForbiddenError):
        server.client().get_client("c-1")
    assert server.reads == 1
    assert server.refreshes == 0, "a 403 is not an expiry"
    assert server.logins == 1


# -- supporting behaviour ---------------------------------------------------


def test_first_call_authenticates_the_service_account():
    server = FakeFuorixAuth()
    assert server.client().get_client("c-1")["name"] == "Acme"
    assert server.logins == 1
    assert server.reads == 1
    assert server.used_tokens[0] == server.issued_tokens[0]


def test_missing_client_is_reported():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/auth/"):
            return httpx.Response(
                200,
                json={
                    "access_token": make_jwt(
                        datetime.now(timezone.utc) + timedelta(hours=1)
                    ),
                    "refresh_token": "r",
                },
            )
        return httpx.Response(404, json={"detail": "not found"})

    client = FuorixClient(
        "https://fuorix.example.test",
        service_email="svc-platform@agency.test",
        service_password="x",
        client=httpx.Client(
            base_url="https://fuorix.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
    with pytest.raises(PermanentError):
        client.require_client("c-9")


def test_operational_task_is_created_once():
    created: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(
                200,
                json={
                    "access_token": make_jwt(
                        datetime.now(timezone.utc) + timedelta(hours=1)
                    ),
                    "refresh_token": "r",
                },
            )
        if request.method == "GET":
            return httpx.Response(200, json=created)
        body = json.loads(request.content)
        created.append({"id": "task-1", "status": "open", "description": body["description"]})
        return httpx.Response(200, json={"id": "task-1", "status": "open"})

    client = FuorixClient(
        "https://fuorix.example.test",
        service_email="svc-platform@agency.test",
        service_password="x",
        client=httpx.Client(
            base_url="https://fuorix.example.test", transport=httpx.MockTransport(handler)
        ),
        sleep=lambda _s: None,
    )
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


def test_credentials_never_appear_in_error_messages():
    server = FakeFuorixAuth(reject_login=True)
    with pytest.raises(AuthenticationError) as exc:
        server.client().get_client("c-1")
    message = str(exc.value)
    assert "from-openbao" not in message
    assert "svc-platform@agency.test" not in message


def test_jwt_expiry_is_read_without_verification():
    when = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    assert jwt_expiry(make_jwt(when)) == when
    assert jwt_expiry("not-a-jwt") is None
