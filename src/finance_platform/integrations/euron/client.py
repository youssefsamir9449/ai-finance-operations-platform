"""Euron Open AgentOS over its HTTP API.

The platform starts a run, waits for or polls it, and reads a structured result. Euron owns the run;
the platform owns what the run was allowed to touch and what its output may influence.

Response models are provisional: they were written from the routers and models at the pinned
commit and have not been exercised against a running instance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, cast

from pydantic import SecretStr

from finance_platform.integrations.base import (
    HttpAdapter,
    PermanentError,
    json_body,
)

TERMINAL = frozenset({"completed", "failed", "cancelled", "budget_exceeded", "timed_out"})


class RunBudgetExceeded(PermanentError):
    """The run stopped because it hit its budget. Never retried."""


class RunRefused(PermanentError):
    """Euron refused the run (policy, scope or quota). Never retried."""


@dataclass(frozen=True)
class AgentRun:
    run_id: str
    status: str
    output: Mapping[str, Any] | None = None
    error: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict[str, Any])

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL

    @property
    def succeeded(self) -> bool:
        return self.status == "completed"


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


class EuronClient(HttpAdapter):
    service = "euron"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | str,
        project_id: str,
        timeout: float = 30.0,
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._api_key = _secret(api_key)
        self._project_id = project_id

    def _default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
            "x-project-id": self._project_id,
        }

    def start_agent_run(
        self,
        agent_id: str,
        *,
        task: str,
        idempotency_key: str,
        input_payload: Mapping[str, Any] | None = None,
        wait_seconds: int = 0,
    ) -> AgentRun:
        """Start a run. The idempotency key makes a retry return the original run."""
        body: dict[str, Any] = {"task": task, "idempotency_key": idempotency_key}
        if input_payload is not None:
            body["input"] = dict(input_payload)
        params = {"wait": wait_seconds} if wait_seconds else None
        response = self.request(
            "POST",
            f"/api/v1/agents/{agent_id}/runs",
            json=body,
            params=params,
            headers={"Idempotency-Key": idempotency_key},
            idempotent=True,
            operation="start agent run",
        )
        return self._run_from(
            json_body(response, service=self.service, operation="start_agent_run")
        )

    def get_run(self, run_id: str) -> AgentRun:
        response = self.request(
            "GET", f"/api/v1/runs/{run_id}", idempotent=True, operation="get run"
        )
        return self._run_from(json_body(response, service=self.service, operation="get_run"))

    def cancel_run(self, run_id: str) -> AgentRun:
        response = self.request(
            "POST",
            f"/api/v1/runs/{run_id}/cancel",
            json={},
            idempotent=True,
            operation="cancel run",
        )
        return self._run_from(
            json_body(response, service=self.service, operation="cancel_run")
        )

    def _run_from(self, payload: Mapping[str, Any]) -> AgentRun:
        data = cast("Mapping[str, Any]", payload.get("data", payload))
        run_id = str(data.get("id") or data.get("run_id") or "")
        if not run_id:
            raise PermanentError(self.service, "start_agent_run", "response had no run id")
        status = str(data.get("status") or "unknown")
        output = data.get("output") or data.get("result")
        error = data.get("error")
        run = AgentRun(
            run_id=run_id,
            status=status,
            output=cast("Mapping[str, Any]", output) if isinstance(output, Mapping) else None,
            error=str(error) if error else None,
            raw=dict(data),
        )
        if status == "budget_exceeded":
            raise RunBudgetExceeded(
                self.service, "agent run", f"run {run_id} exceeded its budget"
            )
        return run
