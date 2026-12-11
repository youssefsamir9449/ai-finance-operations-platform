"""Fuorix over `/api/v1`.

Read-mostly by design. The only write the platform performs is creating an operational task for a
human. Fuorix keeps its own accounting-shaped records; the platform never writes them and never
treats them as a ledger.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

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


def _secret(value: SecretStr | str | None) -> str | None:
    if value is None:
        return None
    return value.get_secret_value() if isinstance(value, SecretStr) else value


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
        token: SecretStr | str | None = None,
        timeout: float = 10.0,
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._token = _secret(token)

    def _default_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def authenticate(self, *, email: str, password: SecretStr | str) -> None:
        """Exchange a service user's credentials for a short-lived access token.

        Fuorix exposes a user login, not a machine credential: see the gap recorded in
        docs/integrations/fuorix.md.
        """
        response = self.request(
            "POST",
            "/api/v1/auth/login",
            json={"email": email, "password": _secret(password)},
            operation="login",
        )
        body = json_body(response, service=self.service, operation="login")
        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            raise AuthenticationError(self.service, "login", "no access token in response")
        self._token = str(token)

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
