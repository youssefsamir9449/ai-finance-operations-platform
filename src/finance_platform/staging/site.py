"""The Site the kit talks to, and the refusal when there is not one.

Everything the kit does against a Site goes through `SiteOperator`: a probe (what the Site is), a call
to one whitelisted Site-side method, and a read of a doctype. A test can supply its own; a run supplies
`HttpSiteOperator`, which reads its credentials from the environment at call time and never logs them.

`SiteUnavailable` is the one error the kit treats as "no evidence": it is never caught and turned into a
pass. A gate whose verification cannot reach its Site is `BLOCKED`, and that is the only honest answer.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

import httpx

#: How long a probe or a Site-side call may take. A staging Site that cannot answer in this window is
#: not usable for a verification run.
DEFAULT_TIMEOUT = 20.0


class SiteUnavailable(Exception):
    """The Site could not be reached or refused the call, so no evidence could be taken."""


class SecretUnavailable(Exception):
    """A credential the configuration references is not present in this environment."""


@dataclass(frozen=True)
class SiteFacts:
    """What a probe established about the Site, before anything is changed."""

    site: str
    frappe_version: str
    app_versions: Mapping[str, str]

    @property
    def major(self) -> str:
        return self.frappe_version.split(".", 1)[0]


class SiteOperator(Protocol):
    """What the kit needs from a Site. A test supplies a double; a run supplies the HTTP client."""

    def probe(self) -> SiteFacts: ...

    def call(self, method: str, *, params: Mapping[str, Any] | None = None) -> Any: ...

    def read(self, doctype: str, *, filters: list[list[Any]], fields: list[str]) -> list[dict]: ...


def credential_for(secret_ref: str, *, environ: Mapping[str, str] | None = None) -> str:
    """Resolve a `env:NAME` reference. An `openbao:` reference is resolved by the deployment, not here.

    Nothing is read from a secret manager by this module: a staging run is given its credentials by the
    process it runs in, and a reference it cannot resolve is a refusal rather than a prompt.
    """
    env = os.environ if environ is None else environ
    if secret_ref.startswith("env:"):
        name = secret_ref[len("env:") :]
        value = env.get(name, "")
        if not value:
            raise SecretUnavailable(f"{name} is not set, so the credential is not available")
        return value
    if secret_ref.startswith("openbao:"):
        name = secret_ref[len("openbao:") :].replace("/", "_").upper()
        value = env.get(name, "")
        if not value:
            raise SecretUnavailable(
                f"the secret at {secret_ref} was not injected into this run; the deployment resolves "
                "it into the environment before the kit runs"
            )
        return value
    raise SecretUnavailable(f"{secret_ref!r} is not a reference this kit can resolve")


class HttpSiteOperator:
    """A Frappe Site over its REST API, with the credential pair the configuration references."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str,
        api_secret: str,
        timeout: float = DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._api_secret = api_secret
        self._timeout = timeout
        self._client = client

    @classmethod
    def from_references(
        cls, base_url: str, *, key_ref: str, secret_ref: str, environ: Mapping[str, str] | None = None
    ) -> "HttpSiteOperator":
        return cls(
            base_url,
            api_key=credential_for(key_ref, environ=environ),
            api_secret=credential_for(secret_ref, environ=environ),
        )

    # -- the operator protocol -------------------------------------------
    def probe(self) -> SiteFacts:
        versions = self.call("frappe.utils.change_log.get_versions")
        if not isinstance(versions, Mapping):
            raise SiteUnavailable("the Site answered the version probe with something that is not a map")
        frappe = str(versions.get("frappe") or "")
        if not frappe:
            raise SiteUnavailable("the Site did not report a Frappe version")
        apps = {
            str(name): str(version)
            for name, version in versions.items()
            if isinstance(version, str)
        }
        return SiteFacts(site=self._base_url, frappe_version=frappe, app_versions=apps)

    def call(self, method: str, *, params: Mapping[str, Any] | None = None) -> Any:
        if not method or not all(part.isidentifier() for part in method.split(".")):
            raise SiteUnavailable(f"{method!r} is not a Site method name")
        headers = {"Authorization": f"token {self._api_key}:{self._api_secret}"}
        try:
            response = self._request("POST", f"/api/method/{method}", json=dict(params or {}), headers=headers)
        except httpx.HTTPError as exc:
            raise SiteUnavailable(f"{method}: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise SiteUnavailable(f"{method} answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise SiteUnavailable(f"{method} answered with something that is not JSON") from exc
        if isinstance(body, Mapping) and "message" in body:
            return body["message"]
        return body

    def read(self, doctype: str, *, filters: list[list[Any]], fields: list[str]) -> list[dict]:
        headers = {"Authorization": f"token {self._api_key}:{self._api_secret}"}
        params = {"filters": _json(filters), "fields": _json(fields), "limit_page_length": 100}
        try:
            response = self._request(
                "GET", f"/api/resource/{doctype}", params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise SiteUnavailable(f"read {doctype}: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise SiteUnavailable(f"read {doctype} answered {response.status_code}")
        body = response.json()
        data = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(data, list):
            raise SiteUnavailable(f"read {doctype} answered without a data list")
        return [dict(row) for row in data if isinstance(row, Mapping)]

    # -- plumbing --------------------------------------------------------
    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        if self._client is not None:
            return self._client.request(method, self._base_url + path, timeout=self._timeout, **kw)
        with httpx.Client(timeout=self._timeout) as client:
            return client.request(method, self._base_url + path, **kw)


def _json(value: Any) -> str:
    import json

    return json.dumps(value)
