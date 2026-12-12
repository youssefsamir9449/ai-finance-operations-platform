"""The Site the kit talks to, and the refusal when there is not one.

Everything the kit does against a Site goes through `SiteOperator`: a probe (what the Site is), a call
to one whitelisted Site-side method, and a read of a doctype. A test can supply its own; a run supplies
`HttpSiteOperator`, which reads its credentials from the environment at call time and never logs them.

`SiteUnavailable` is the one error the kit treats as "no evidence": it is never caught and turned into a
pass. A gate whose verification cannot reach its Site is `BLOCKED`, and that is the only honest answer.
"""

from __future__ import annotations

import os
import weakref
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, cast


_AUTHENTICATED_SITE_PROBES: "weakref.WeakKeyDictionary[object, SiteFacts]" = weakref.WeakKeyDictionary()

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
        for name, value in cast("Mapping[object, object]", payload).items():
            key = str(name)
            if isinstance(value, str):
                apps[key] = value
            elif isinstance(value, Mapping):
                version = _first_text(cast("Mapping[str, Any]", value), APP_VERSION_KEYS)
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
        for index, entry in enumerate(cast("Sequence[object]", payload)):
            if not isinstance(entry, Mapping):
                raise SiteUnavailable(
                    f"app entry {index} is {type(entry).__name__}, not an object"
                )
            entry_object = cast("Mapping[str, Any]", entry)
            name = _first_text(entry_object, APP_NAME_KEYS)
            version = _first_text(entry_object, APP_VERSION_KEYS)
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

    def read(
        self,
        doctype: str,
        *,
        filters: list[list[Any]],
        fields: list[str],
        limit: int = 100,
        limit_start: int = 0,
        order_by: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def count(self, doctype: str, *, filters: list[list[Any]]) -> int: ...


class SecretReader(Protocol):
    """What the kit needs to read a secret manager: one KV path, one record."""

    def read_kv(self, path: str) -> Any: ...


def credential_for(
    secret_ref: str,
    *,
    environ: Mapping[str, str] | None = None,
    openbao: SecretReader | None = None,
) -> str:
    """Resolve a reference the way the platform does: `env:NAME`, or `openbao:path#field`.

    An `openbao:` reference is read through the platform's own OpenBao client, not through a name this
    module derives from the path: a derived environment variable is a second secret path nobody
    declared, and a missing one of those looks like a missing credential rather than a missing
    configuration. A reference with no reader, or a record without the field, is a refusal naming what
    is missing - never a value, and never an empty string that would look like a credential.
    """
    env = os.environ if environ is None else environ
    if secret_ref.startswith("env:"):
        name = secret_ref[len("env:") :]
        value = env.get(name, "")
        if not value:
            raise SecretUnavailable(f"{name} is not set, so the credential is not available")
        return value
    if secret_ref.startswith("openbao:"):
        reference = secret_ref[len("openbao:") :]
        path, _, field = reference.partition("#")
        if not path:
            raise SecretUnavailable(f"{secret_ref!r} names no OpenBao path")
        if openbao is None:
            raise SecretUnavailable(
                f"{secret_ref} is an OpenBao reference and no OpenBao client is configured for this "
                "run, so the credential cannot be read"
            )
        try:
            record = openbao.read_kv(path)
        except Exception as exc:  # noqa: BLE001 - any failure to read is a refusal, never a value
            raise SecretUnavailable(
                f"the secret at {path} could not be read: {type(exc).__name__}"
            ) from exc
        if not field:
            raise SecretUnavailable(
                f"{secret_ref} does not name the field to read from {path}"
            )
        try:
            return str(record.get(field).get_secret_value())
        except Exception as exc:  # noqa: BLE001 - a missing field is a refusal
            raise SecretUnavailable(
                f"the secret at {path} does not carry the field {field!r}"
            ) from exc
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
        cls,
        base_url: str,
        *,
        key_ref: str,
        secret_ref: str,
        environ: Mapping[str, str] | None = None,
        openbao: SecretReader | None = None,
    ) -> "HttpSiteOperator":
        return cls(
            base_url,
            api_key=credential_for(key_ref, environ=environ, openbao=openbao),
            api_secret=credential_for(secret_ref, environ=environ, openbao=openbao),
        )

    # -- the operator protocol -------------------------------------------
    def probe(self) -> SiteFacts:
        # Keep proof outside the mutable operator object. A test double cannot set a flag or field
        # on the operator to claim a successful authenticated probe.
        _AUTHENTICATED_SITE_PROBES.pop(self, None)
        facts = parse_versions(
            self.call("frappe.utils.change_log.get_versions"), site=self._base_url
        )
        _AUTHENTICATED_SITE_PROBES[self] = facts
        return facts

    def call(self, method: str, *, params: Mapping[str, Any] | None = None) -> Any:
        if not method or not all(part.isidentifier() for part in method.split(".")):
            raise SiteUnavailable(f"{method!r} is not a Site method name")
        headers = {"Authorization": f"token {self._api_key}:{self._api_secret}"}
        try:
            response = self._request("POST", f"/api/method/{method}", json=dict(params or {}), headers=headers)
        except httpx.HTTPError as exc:
            raise SiteUnavailable(f"{method}: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            detail = ""
            try:
                error_body = response.json()
            except ValueError:
                error_body = None
            if isinstance(error_body, Mapping):
                error_body = cast("Mapping[str, Any]", error_body)
                error_type = error_body.get("exc_type")
                if isinstance(error_type, str) and error_type.isidentifier():
                    detail = error_type
                server_messages = error_body.get("_server_messages")
                if isinstance(server_messages, str):
                    try:
                        import json

                        parsed_messages = json.loads(server_messages)
                    except ValueError:
                        parsed_messages = []
                    if isinstance(parsed_messages, list):
                        messages: list[str] = []
                        for item in cast("list[object]", parsed_messages):
                            if not isinstance(item, str):
                                continue
                            try:
                                import json

                                decoded = json.loads(item)
                            except ValueError:
                                decoded = None
                            message_text = (
                                cast("Mapping[str, Any]", decoded).get("message")
                                if isinstance(decoded, Mapping)
                                else None
                            )
                            if isinstance(message_text, str) and message_text.strip():
                                messages.append(" ".join(message_text.split()))
                        if messages:
                            detail = "; ".join(([detail] if detail else []) + messages)[:1200]
            suffix = f": {detail}" if detail else ""
            raise SiteUnavailable(f"{method} answered {response.status_code}{suffix}")
        try:
            body = response.json()
        except ValueError as exc:
            raise SiteUnavailable(f"{method} answered with something that is not JSON") from exc
        if isinstance(body, Mapping) and "message" in body:
            return cast("Mapping[str, Any]", body)["message"]
        return cast("Any", body)

    def count(self, doctype: str, *, filters: list[list[Any]]) -> int:
        """How many rows match, from the Site's own count route."""
        _validate_filters(filters)
        headers = {"Authorization": f"token {self._api_key}:{self._api_secret}"}
        try:
            response = self._request(
                "GET",
                f"/api/v2/doctype/{doctype}/count",
                params={"filters": _json(filters)},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise SiteUnavailable(f"count {doctype}: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise SiteUnavailable(f"count {doctype} answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise SiteUnavailable(f"count {doctype} answered with something that is not JSON") from exc
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        data = envelope.get("data") if envelope is not None else None
        if isinstance(data, bool) or not isinstance(data, int) or data < 0:
            raise SiteUnavailable(f"count {doctype} answered {data!r}, which is not a row count")
        return data

    def read(
        self,
        doctype: str,
        *,
        filters: list[list[Any]],
        fields: list[str],
        limit: int = 100,
        limit_start: int = 0,
        order_by: str | None = None,
    ) -> list[dict[str, Any]]:
        _validate_filters(filters)
        if not fields or not all(
            isinstance(field, str) and field for field in cast("list[object]", fields)
        ):
            raise SiteUnavailable(f"read {doctype} requires a non-empty list of field names")
        if limit < 1 or limit_start < 0:
            raise SiteUnavailable("read limits must be positive and offsets cannot be negative")
        headers = {"Authorization": f"token {self._api_key}:{self._api_secret}"}
        params: dict[str, Any] = {
            "filters": _json(filters),
            "fields": _json(fields),
            "limit_page_length": limit,
            "limit_start": limit_start,
        }
        if order_by:
            params["order_by"] = order_by
        try:
            response = self._request(
                "GET", f"/api/resource/{doctype}", params=params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise SiteUnavailable(f"read {doctype}: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise SiteUnavailable(f"read {doctype} answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise SiteUnavailable(f"read {doctype} answered with something that is not JSON") from exc
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        data = envelope.get("data") if envelope is not None else None
        if not isinstance(data, list):
            raise SiteUnavailable(f"read {doctype} answered without a data list")
        rows = cast("list[object]", data)
        if not all(isinstance(row, Mapping) for row in rows):
            raise SiteUnavailable(f"read {doctype} returned a malformed row")
        return [dict(cast("Mapping[str, Any]", row)) for row in rows]

    # -- plumbing --------------------------------------------------------
    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        if self._client is not None:
            return self._client.request(method, self._base_url + path, timeout=self._timeout, **kw)
        with httpx.Client(timeout=self._timeout) as client:
            return client.request(method, self._base_url + path, **kw)


def _validate_filters(filters: list[list[Any]]) -> None:
    raw_filters = cast("object", filters)
    if not isinstance(raw_filters, list):
        raise SiteUnavailable("Site filters must be a list of [field, operator, value] triples")
    for item in cast("list[object]", raw_filters):
        if not isinstance(item, list) or len(cast("list[object]", item)) != 3:
            raise SiteUnavailable("Site filters must be a list of [field, operator, value] triples")


def is_authenticated_live_site(
    operator: SiteOperator | None,
    *,
    site_url: str,
    frappe_major: str,
    extension: str,
    extension_version: str,
) -> bool:
    """True only after the concrete HTTP operator has probed the configured Site successfully.

    Injected clients and subclasses are deliberately not eligible: they are test transports, not
    authenticated evidence from the Site's normal HTTPS transport.
    """
    if type(operator) is not HttpSiteOperator or operator._client is not None:
        return False
    facts = _AUTHENTICATED_SITE_PROBES.get(operator)
    return bool(
        facts
        and operator._base_url.rstrip("/") == site_url.rstrip("/")
        and facts.site.rstrip("/") == site_url.rstrip("/")
        and facts.major == frappe_major
        and facts.version_of(extension) == extension_version
    )


def _json(value: Any) -> str:
    import json

    return json.dumps(value)
