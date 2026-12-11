"""Fuorix over `/api/v1`.

Authentication is one story, implemented here and nowhere else:

- the platform holds the credentials of a **dedicated Fuorix service account** (never an employee's
  account) in OpenBao, at `secret/data/platform/fuorix`;
- it logs in with `POST /api/v1/auth/login` (email + password) and receives an access token and a
  refresh token, which live in memory only;
- the access token's `exp` claim is read so a token is refreshed before it expires;
- a `401` triggers exactly one refresh (`POST /api/v1/auth/refresh`), falling back to a fresh login
  if the refresh token is no longer valid, and then the original call is retried once;
- a `403` is a permission the service account does not hold: refused, never retried.

Fuorix has no machine-credential type, so a service user account is the mechanism. That is a
workaround for an upstream gap, and it is what the code implements.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from pydantic import SecretStr

from finance_platform.integrations.base import (
    AuthenticationError,
    HttpAdapter,
    NotFoundError,
    PermanentError,
    json_body,
)
from finance_platform.logging import get_logger

log = get_logger("finance_platform.integrations.fuorix")

#: Refresh this long before the access token's `exp`, to avoid racing the clock.
REFRESH_SKEW = timedelta(seconds=30)


def _secret(value: SecretStr | str | None) -> str | None:
    if value is None:
        return None
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def jwt_expiry(token: str) -> datetime | None:
    """Read `exp` from a JWT without verifying it. Used only to schedule a refresh."""
    try:
        payload_b64 = token.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        exp = claims.get("exp")
        if isinstance(exp, (int, float)):
            return datetime.fromtimestamp(float(exp), tz=timezone.utc)
    except (IndexError, ValueError, TypeError):
        return None
    return None


@dataclass(frozen=True)
class OperationalTask:
    task_id: str
    title: str
    status: str
    created: bool


class FuorixClient(HttpAdapter):
    service = "fuorix"

    def __init__(
        self,
        base_url: str,
        *,
        service_email: str,
        service_password: SecretStr | str,
        timeout: float = 10.0,
        clock: Callable[[], datetime] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._email = service_email
        self._password = _secret(service_password) or ""
        self._clock = clock or (lambda: datetime.now(tz=timezone.utc))
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._access_expires_at: datetime | None = None
        self.login_count = 0
        self.refresh_count = 0
        self._reauthenticating = False

    # -- credentials -----------------------------------------------------
    def _default_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._access_token:
            headers["Authorization"] = f"Bearer {self._access_token}"
        return headers

    def _store_tokens(self, body: Mapping[str, Any]) -> None:
        access = body.get("access_token")
        if not access:
            raise AuthenticationError(self.service, "login", "no access token in response")
        self._access_token = str(access)
        refresh = body.get("refresh_token")
        self._refresh_token = str(refresh) if refresh else self._refresh_token
        self._access_expires_at = jwt_expiry(self._access_token)

    def login(self) -> None:
        """Authenticate the service account. Raises AuthenticationError when refused."""
        response = super().request(
            "POST",
            "/api/v1/auth/login",
            json={"email": self._email, "password": self._password},
            operation="login",
            allow_reauth=False,
        )
        self.login_count += 1
        self._store_tokens(json_body(response, service=self.service, operation="login"))
        log.info("fuorix service account authenticated")

    def refresh(self) -> bool:
        """Refresh the access token. Returns False when the refresh token is unusable."""
        if not self._refresh_token:
            return False
        response = super().request(
            "POST",
            "/api/v1/auth/refresh",
            json={"refresh_token": self._refresh_token},
            operation="refresh",
            allow_reauth=False,
        )
        self.refresh_count += 1
        self._store_tokens(json_body(response, service=self.service, operation="refresh"))
        return True

    def _clear_tokens(self) -> None:
        """Drop every credential before a fresh login, so a failure cannot leave one in use."""
        self._access_token = None
        self._refresh_token = None
        self._access_expires_at = None

    def _fresh_login(self) -> None:
        """Log in from scratch. Raises AuthenticationError when the account is refused."""
        self._clear_tokens()
        self.login()

    def _reauth(self) -> bool:
        """One re-authentication attempt after a 401: refresh first, then a fresh login.

        Re-entrant calls (a 401 on the refresh or login call itself) return False so a rejected
        credential fails closed instead of looping. A transient or permission failure is never
        turned into a login attempt: only an AuthenticationError moves to the fallback.
        """
        if self._reauthenticating:
            return False
        self._reauthenticating = True
        try:
            try:
                if self.refresh():
                    return True
            except AuthenticationError:
                log.info("refresh token rejected; falling back to a fresh login")
            try:
                self._fresh_login()
            except AuthenticationError:
                return False
            return True
        finally:
            self._reauthenticating = False

    def _ensure_token(self) -> None:
        """Ensure a usable access token before a call.

        Proactive and reactive recovery behave the same way: refresh if a refresh token exists,
        fall back to a fresh login when it is absent or rejected, and fail closed if login fails.
        A transient failure from the refresh endpoint propagates unchanged, so it keeps its retry
        and error semantics instead of being mistaken for a dead credential.
        """
        if not self._access_token:
            self._fresh_login()
            return
        expires = self._access_expires_at
        if expires is not None and self._clock() >= expires - REFRESH_SKEW:
            try:
                if self.refresh():
                    return
            except AuthenticationError:
                log.info("refresh token rejected during proactive renewal; logging in again")
            self._fresh_login()

    def request(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self._ensure_token()
        return super().request(*args, **kwargs)

    # -- reads -----------------------------------------------------------
    def get_client(self, client_id: str) -> dict[str, Any]:
        response = self.request(
            "GET", f"/api/v1/clients/{client_id}", idempotent=True, operation="get client"
        )
        return json_body(response, service=self.service, operation="get_client")

    def list_projects(self, *, client_id: str | None = None) -> list[dict[str, Any]]:
        params = {"client_id": client_id} if client_id else None
        response = self.request(
            "GET",
            "/api/v1/projects",
            params=params,
            idempotent=True,
            operation="list projects",
        )
        body = json_body(response, service=self.service, operation="list_projects")
        return body if isinstance(body, list) else body.get("data", [])

    def get_task(self, task_id: str) -> dict[str, Any]:
        response = self.request(
            "GET", f"/api/v1/tasks/{task_id}", idempotent=True, operation="get task"
        )
        return json_body(response, service=self.service, operation="get_task")

    def find_task_by_reference(self, *, project_id: str, reference: str) -> str | None:
        """Look for an open operational task already created for this process step."""
        response = self.request(
            "GET",
            "/api/v1/tasks",
            params={"project_id": project_id, "search": reference},
            idempotent=True,
            operation="search tasks",
        )
        rows = json_body(response, service=self.service, operation="find_task")
        rows = rows if isinstance(rows, list) else rows.get("data", [])
        for row in rows:
            if reference in str(row.get("description", "")) and row.get("status") not in (
                "done",
                "cancelled",
            ):
                return str(row.get("id"))
        return None

    # -- the one write ---------------------------------------------------
    def ensure_task(
        self,
        *,
        project_id: str,
        title: str,
        description: str,
        reference: str,
    ) -> OperationalTask:
        """Create the operational task once. A replay returns the existing task."""
        existing = self.find_task_by_reference(project_id=project_id, reference=reference)
        if existing:
            return OperationalTask(
                task_id=existing, title=title, status="existing", created=False
            )
        response = self.request(
            "POST",
            "/api/v1/tasks",
            json={
                "project_id": project_id,
                "title": title,
                "description": f"{description}\n\nreference: {reference}",
            },
            operation="create task",
        )
        body = json_body(response, service=self.service, operation="create_task")
        task_id = str(body.get("id") or "")
        if not task_id:
            raise PermanentError(self.service, "create_task", "response had no task id")
        log.info("operational task created", extra={"fuorix_task_id": task_id})
        return OperationalTask(
            task_id=task_id, title=title, status=str(body.get("status", "open")), created=True
        )

    def require_client(self, client_id: str) -> dict[str, Any]:
        try:
            return self.get_client(client_id)
        except NotFoundError as exc:
            raise PermanentError(
                self.service, "get_client", f"customer {client_id} not found in Fuorix"
            ) from exc
