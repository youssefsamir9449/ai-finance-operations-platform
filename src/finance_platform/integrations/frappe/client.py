"""One Frappe Site over its REST API.

Frappe CRM and the agency's ERPNext are apps on the same Site, so they share one transport, one
authentication scheme and one response contract. This module is that layer, and nothing above it
re-implements an HTTP call: the ERPNext client, the CRM client and the agency ERPNext operations all
inherit from it.

Authentication is a Frappe API key/secret pair belonging to a dedicated integration user
(`Authorization: token <api_key>:<api_secret>`). There is no session, no cookie and no browser
login: a machine credential is what the framework provides for this, and it is scoped by the roles
that user holds on that Site.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from pydantic import SecretStr

from finance_platform.integrations.base import (
    ForbiddenError,
    HttpAdapter,
    MalformedResponse,
    NotFoundError,
    document_list,
    json_body,
)

#: The only API versions the framework exposes. v2 is the current surface.
API_VERSIONS = ("v1", "v2")


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _json(value: Any) -> str:
    return json.dumps(value)


class FrappeClient(HttpAdapter):
    """A Frappe Site, addressed by DocType and document name.

    Every method here is deliberately generic and unopinionated: it knows the framework's routes and
    envelopes, and nothing about which DocTypes mean what. Domain meaning lives in the typed clients
    that subclass it.
    """

    service = "frappe"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | str,
        api_secret: SecretStr | str,
        timeout: float = 20.0,
        api_version: str = "v2",
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._api_key = _secret(api_key)
        self._api_secret = _secret(api_secret)
        if api_version not in API_VERSIONS:
            raise ValueError("api_version must be 'v1' or 'v2'")
        self._api_version = api_version

    def _default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"token {self._api_key}:{self._api_secret}",
        }

    # -- reads -----------------------------------------------------------
    def get_document(self, doctype: str, name: str) -> dict[str, Any]:
        path = f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
        response = self.request("GET", path, idempotent=True, operation=f"get {doctype}")
        body = json_body(response, service=self.service, operation="get_document")
        if not isinstance(body, Mapping) or not isinstance(body.get("data"), Mapping):
            raise MalformedResponse(
                self.service,
                f"get {doctype}",
                f"the response had no document object for {doctype} {name!r}",
            )
        return dict(body["data"])

    def find_documents(
        self,
        doctype: str,
        filters: Sequence[Sequence[Any]],
        *,
        fields: Sequence[str] | None = None,
        limit: int = 20,
        limit_start: int = 0,
        order_by: str | None = None,
    ) -> list[Mapping[str, Any]]:
        """Read rows matching the filters, with the list envelope validated strictly."""
        params: dict[str, Any] = {"filters": _json(filters), "limit_page_length": limit}
        if fields:
            params["fields"] = _json(list(fields))
        if limit_start:
            params["limit_start"] = limit_start
        if order_by:
            params["order_by"] = order_by
        path = f"/api/resource/{quote(doctype)}"
        response = self.request(
            "GET", path, params=params, idempotent=True, operation=f"list {doctype}"
        )
        body = json_body(response, service=self.service, operation=f"list {doctype}")
        return document_list(body, service=self.service, operation=f"list {doctype}")

    def count_documents(self, doctype: str, filters: Sequence[Sequence[Any]]) -> int:
        """How many rows the Site says match, from the supported v2 count route.

        The v1 `frappe.client.get_count` RPC is deprecated upstream and is not used, not even as a
        fallback. The v2 handler wraps its return value as `{"data": <count>}`.
        """
        path = f"/api/v2/doctype/{quote(doctype)}/count"
        response = self.request(
            "GET",
            path,
            params={"filters": _json(filters)},
            idempotent=True,
            operation=f"count {doctype}",
        )
        body = json_body(response, service=self.service, operation="count_documents")
        if not isinstance(body, Mapping) or "data" not in body:
            raise MalformedResponse(
                self.service,
                f"count {doctype}",
                f"the Site did not answer the v2 count for {doctype} with a data envelope, so "
                "completeness of a paged read cannot be established",
            )
        count = body["data"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise MalformedResponse(
                self.service,
                f"count {doctype}",
                f"the Site reported {count!r} as the {doctype} row count, which is not a "
                "non-negative integer",
            )
        return count

    # -- writes ----------------------------------------------------------
    def create_document(self, doctype: str, document: Mapping[str, Any]) -> dict[str, Any]:
        path = f"/api/resource/{quote(doctype)}"
        response = self.request(
            "POST", path, json=dict(document), operation=f"create {doctype}"
        )
        body = json_body(response, service=self.service, operation="create_document")
        if not isinstance(body, Mapping) or not isinstance(body.get("data"), Mapping):
            raise MalformedResponse(
                self.service,
                f"create {doctype}",
                f"the response had no created {doctype} document",
            )
        return dict(body["data"])

    def update_document(
        self, doctype: str, name: str, document: Mapping[str, Any]
    ) -> dict[str, Any]:
        path = f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
        response = self.request(
            "PUT", path, json=dict(document), operation=f"update {doctype}"
        )
        body = json_body(response, service=self.service, operation="update_document")
        if not isinstance(body, Mapping) or not isinstance(body.get("data"), Mapping):
            raise MalformedResponse(
                self.service,
                f"update {doctype}",
                f"the response had no updated {doctype} document",
            )
        return dict(body["data"])

    def submit_document(self, doctype: str, name: str) -> dict[str, Any]:
        """Submit the document the Site already holds.

        Two paths, chosen by configuration, because they are not equivalent upstream:

        * ``api_version="v2"`` (default): ``POST /api/v2/document/<doctype>/<name>/method/submit``.
          This is the route the framework's own deprecation notice points at.
        * ``api_version="v1"``: ``POST /api/method/frappe.client.submit`` with the document body.
          Frappe marks this RPC deprecated from 2026-12-03 and removes it in v18, so it is a
          compatibility path for Sites that do not expose v2, not the default.

        Neither path is trusted for a posting claim: the caller verifies by read-back.
        """
        if self._api_version == "v2":
            path = f"/api/v2/document/{quote(doctype)}/{quote(name, safe='')}/method/submit"
            response = self.request("POST", path, json={}, operation=f"submit {doctype}")
        else:
            document = self.get_document(doctype, name)
            response = self.request(
                "POST",
                "/api/method/frappe.client.submit",
                json={"doc": document},
                operation=f"submit {doctype}",
            )
        body = json_body(response, service=self.service, operation="submit_document")
        if isinstance(body, dict):
            return body.get("message") or body.get("data") or {}
        return {}

    # -- capability probe ------------------------------------------------
    def doctype_available(self, doctype: str) -> bool:
        """Whether this credential can read the DocType at all.

        A 404 means the DocType, or the app that ships it, is not installed on this Site. A 403
        means the credential cannot read it, which is the same answer for readiness: the capability
        is not available to this integration. Everything else propagates, because a timeout or a
        rejected credential is "could not tell", and that must never read as either answer.
        """
        path = f"/api/resource/{quote(doctype)}"
        try:
            self.request(
                "GET",
                path,
                params={"limit_page_length": 1, "fields": '["name"]'},
                idempotent=True,
                operation=f"probe {doctype}",
            )
        except (NotFoundError, ForbiddenError):
            return False
        return True


__all__ = ["API_VERSIONS", "FrappeClient"]
