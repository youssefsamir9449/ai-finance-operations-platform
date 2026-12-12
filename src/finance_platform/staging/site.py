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
from typing import Any, Mapping, Protocol, Sequence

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

    def version_of(self, app: str) -> str | None:
        return self.app_versions.get(app)


#: The keys a Frappe 15 app metadata object may carry the app's name under. Frappe reports versions as
#: objects, not as `name: version` strings, and a reader that assumes the string shape silently sees
#: every app as absent.
APP_NAME_KEYS = ("name", "app", "app_name")
APP_VERSION_KEYS = ("version", "app_version")


def parse_versions(payload: Any, *, site: str) -> SiteFacts:
    """Read what the Site reports about itself, in the shapes Frappe 15 and older actually send.

    Three shapes are understood: a mapping of app name to a version string, a mapping of app name to a
    metadata object carrying `version`, and a list of metadata objects carrying the app name and its
    version. Anything else - a string, a null, an object with no version, an app entry with no name -
    is refused rather than read as "that app is not installed", because those two answers lead to
    different operator actions.
    """
    apps: dict[str, str] = {}
    if isinstance(payload, Mapping):
        for name, value in payload.items():
            key = str(name)
            if isinstance(value, str):
                apps[key] = value
            elif isinstance(value, Mapping):
                version = _first_text(value, APP_VERSION_KEYS)
                if version is None:
                    raise SiteUnavailable(
                        f"the Site reported {key!r} without a version, so its installation cannot be "
                        "established"
                    )
                apps[key] = version
            else:
                raise SiteUnavailable(
                    f"the Site reported {key!r} as {type(value).__name__}, which is not an app entry"
                )
    elif isinstance(payload, (list, tuple)):
        for index, entry in enumerate(payload):
            if not isinstance(entry, Mapping):
                raise SiteUnavailable(
                    f"app entry {index} is {type(entry).__name__}, not an object"
                )
            name = _first_text(entry, APP_NAME_KEYS)
            version = _first_text(entry, APP_VERSION_KEYS)
            if name is None or version is None:
                raise SiteUnavailable(
                    f"app entry {index} does not carry both a name and a version"
                )
            apps[name] = version
    else:
        raise SiteUnavailable(
            f"the Site answered the version probe with {type(payload).__name__}, which is not a "
            "version report"
        )
    frappe_version = apps.get("frappe", "")
    if not frappe_version:
        raise SiteUnavailable("the Site did not report a Frappe version")
    return SiteFacts(site=site, frappe_version=frappe_version, app_versions=apps)


def _first_text(source: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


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
        return parse_versions(
            self.call("frappe.utils.change_log.get_versions"), site=self._base_url
        )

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
