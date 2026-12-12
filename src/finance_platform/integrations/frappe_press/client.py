"""Frappe Press over `/api/method/press.api.*`.

Press owns Site infrastructure. The platform asks for a Site and follows the job; it does not
manage benches, servers or databases, and it never treats Press state as its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, cast

from pydantic import SecretStr

from finance_platform.integrations.base import HttpAdapter, PermanentError, json_body
from finance_platform.logging import get_logger

log = get_logger("finance_platform.integrations.frappe_press")


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


@dataclass(frozen=True)
class SiteJob:
    site: str
    job_id: str | None
    status: str


class FrappePressClient(HttpAdapter):
    service = "frappe_press"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | str,
        api_secret: SecretStr | str,
        timeout: float = 30.0,
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._api_key = _secret(api_key)
        self._api_secret = _secret(api_secret)

    def _default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"token {self._api_key}:{self._api_secret}",
        }

    def create_site(self, site: str) -> SiteJob:
        """Request a new Site. Press provisions asynchronously and returns a job."""
        response = self.request(
            "POST",
            "/api/method/press.api.site.new",
            json={"site": site},
            operation="create site",
        )
        body = json_body(response, service=self.service, operation="create_site")
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        message: object = envelope.get("message", envelope) if envelope is not None else {}
        job_id = None
        if isinstance(message, Mapping):
            job_id = cast("Mapping[str, Any]", message).get("job") or cast(
                "Mapping[str, Any]", message
            ).get("name")
        log.info("site provisioning requested", extra={"site": site, "job": job_id})
        return SiteJob(site=site, job_id=str(job_id) if job_id else None, status="requested")

    def get_site(self, site: str) -> dict[str, Any]:
        response = self.request(
            "GET",
            f"/api/resource/Site/{site}",
            idempotent=True,
            operation="get site",
        )
        return json_body(response, service=self.service, operation="get_site")["data"]

    def get_job(self, job: str) -> dict[str, Any]:
        response = self.request(
            "POST",
            "/api/method/press.api.site.job",
            json={"job": job},
            idempotent=True,
            operation="get job",
        )
        body = json_body(response, service=self.service, operation="get_job")
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        message: object = envelope.get("message", envelope) if envelope is not None else {}
        if not isinstance(message, Mapping):
            raise PermanentError(self.service, "get_job", "unexpected job payload")
        return dict(cast("Mapping[str, Any]", message))

    def backup_history(self, site: str) -> list[dict[str, Any]]:
        response = self.request(
            "POST",
            "/api/method/press.api.site.backup_history",
            json={"name": site},
            idempotent=True,
            operation="backup history",
        )
        body = json_body(response, service=self.service, operation="backup_history")
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        message: object = envelope.get("message", envelope) if envelope is not None else []
        return list(cast("list[Any]", message)) if isinstance(message, list) else []
