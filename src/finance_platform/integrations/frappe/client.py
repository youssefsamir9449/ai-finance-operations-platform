"""One Frappe Site over its REST API.

Frappe CRM and the agency's ERPNext are apps on the same Site, so they share one transport, one
authentication scheme and one response contract. This module is that layer, and nothing above it
re-implements an HTTP call: the ERPNext client, the CRM client and the agency ERPNext operations all
inherit from it.

Authentication is a Frappe API key/secret pair belonging to a dedicated integration user
(`Authorization: token <api_key>:<api_secret>`). There is no session, no cookie and no browser
login: a machine credential is what the framework provides for this, and it is scoped by the roles
that user holds on that Site.

Authorization is a separate question from authentication, and this class enforces it: every method
that reads or writes a document authorizes the platform operation it performs against the
`OperationAuthorizer` it was composed with, before it builds a request. The default authorizer denies
everything, so a client that was constructed without an authorization dependency cannot read or write
anything. A subclass narrows the mapping (`READ_OPERATION`, `WRITE_OPERATION`, ...) to its own
boundary, and a subclass that sets `SUBMIT_OPERATION = None` has no submit path at all.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, ClassVar, Mapping, Sequence, cast
from urllib.parse import quote, unquote

from pydantic import SecretStr

from finance_platform.integrations.base import (
    AuthenticationError,
    CapabilityReason,
    ExternalServiceError,
    ForbiddenError,
    HttpAdapter,
    MalformedResponse,
    NotFoundError,
    PermanentError,
    TransientError,
    document_list,
    json_body,
)
from finance_platform.security.authorization import (
    AuthorizationBoundary,
    DenyAllAuthorizer,
    OperationAuthorizer,
)
from finance_platform.security.context import AuthorizationError

#: The only API versions the framework exposes. v2 is the current surface.
API_VERSIONS = ("v1", "v2")


class UnsupportedOperation(PermanentError):
    """This client has no such operation at all, by construction."""

    def __init__(self, service: str, operation: str, message: str) -> None:
        super().__init__(service, operation, message)


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def _json(value: Any) -> str:
    return json.dumps(value)


@dataclass(frozen=True)
class ResourceRoute:
    """What a Frappe resource path would do: the operation, the DocType, and the document it names."""

    operation: str
    doctype: str
    name: str = ""


def resource_route(method: str, path: str) -> ResourceRoute | None:
    """Parse a Frappe resource path, or None if it is not one of the routes below.

    Parsed rather than pattern-matched, because a boundary that reads a path loosely is a boundary
    that can be walked out of: a percent-encoded segment is decoded first, and only the exact shapes
    below are recognised. `/api/method/...` RPCs, the submit routes, a traversal and any other path
    shape return None.
    """
    verb = str(method or "").upper()
    segments = [segment for segment in unquote(path or "").strip().split("/") if segment]
    if len(segments) >= 3 and segments[0] == "api" and segments[1] == "resource":
        if len(segments) == 3:
            if verb == "GET":
                return ResourceRoute("list", segments[2])
            if verb == "POST":
                return ResourceRoute("create", segments[2])
        elif len(segments) == 4:
            if verb == "GET":
                return ResourceRoute("get", segments[2], segments[3])
            if verb == "PUT":
                return ResourceRoute("update", segments[2], segments[3])
        return None
    if (
        len(segments) == 5
        and segments[0] == "api"
        and segments[1] == "v2"
        and segments[2] == "doctype"
        and segments[4] == "count"
        and verb == "GET"
    ):
        return ResourceRoute("count", segments[3])
    return None


#: The platform operation each parsed route requires. This is the mapping both enforcing clients use
#: at the request boundary, so a caller who reaches the sending method directly is authorized exactly
#: as a typed call would be.
ROUTE_AUTHORIZATION: dict[str, str] = {
    "list": "read",
    "get": "read",
    "count": "read",
    "create": "write",
    "update": "write",
}


def _normalise_url(value: str) -> str:
    return (value or "").strip().rstrip("/").lower()


#: The JSON encoder and URL normaliser below are shared with the agency and CRM adapters, so they
#: are part of this module's public surface rather than private helpers.
json_parameter = _json
normalise_url = _normalise_url


@dataclass(frozen=True)
class DoctypeProbe:
    """One DocType, whether it is readable, and the reason when it is not."""

    doctype: str
    available: bool
    reason: CapabilityReason
    detail: str = ""


class FrappeClient(HttpAdapter):
    """A Frappe Site, addressed by DocType and document name.

    Every method here is deliberately generic and unopinionated: it knows the framework's routes and
    envelopes, and nothing about which DocTypes mean what. Domain meaning lives in the typed clients
    that subclass it.
    """

    service = "frappe"

    #: The platform operation each generic call requires. Subclasses override these to move the
    #: client onto another boundary (agency CRM, agency ERPNext, a customer's ERPNext).
    READ_OPERATION: ClassVar[str] = "erpnext.read_document"
    WRITE_OPERATION: ClassVar[str] = "erpnext.create_draft"
    GL_READ_OPERATION: ClassVar[str] = "erpnext.read_gl"
    #: `None` means this client exposes no submit path, which is how a draft-only adapter is built.
    SUBMIT_OPERATION: ClassVar[str | None] = "erpnext.submit_document"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: SecretStr | str,
        api_secret: SecretStr | str,
        timeout: float = 20.0,
        api_version: str = "v2",
        authorizer: OperationAuthorizer | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._api_key = _secret(api_key)
        self._api_secret = _secret(api_secret)
        if api_version not in API_VERSIONS:
            raise ValueError("api_version must be 'v1' or 'v2'")
        self._api_version = api_version
        self._authorizer: OperationAuthorizer = DenyAllAuthorizer(
            "this Frappe client was constructed without an authorization dependency"
        )
        if authorizer is not None:
            # Through the hook, so a subclass that only accepts its own boundary (the agency
            # transports) refuses a foreign authorizer at construction as well as on rebinding.
            self.ensure_authorizer(authorizer)

    def _default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"token {self._api_key}:{self._api_secret}",
        }

    # -- authorization ---------------------------------------------------
    @property
    def authorizer(self) -> OperationAuthorizer:
        """The boundary this client acts on. Read-only: it is not a way to change authority."""
        return self._authorizer

    @property
    def boundary(self) -> AuthorizationBoundary:
        return self._authorizer.boundary

    def _check_boundary_site(self, authorizer: OperationAuthorizer) -> None:
        """The authority must name the endpoint this client actually talks to.

        An authorizer is a statement about one Site. If it names a different one, the request would
        be authorized for one Site and sent to another, so it is refused before the first call.
        """
        expected = getattr(authorizer, "transport_base_url", "") or ""
        if not expected:
            return
        if _normalise_url(expected) != _normalise_url(self.base_url):
            raise AuthorizationError(
                "the authorization boundary names "
                f"{expected!r} but this client talks to {self.base_url!r}"
            )

    def bind_authorizer(self, authorizer: OperationAuthorizer) -> None:
        """Attach the boundary this client acts on, once, and never to a different authority.

        A transport is composed for one boundary. Rebinding it - to another Site, another Company,
        another customer or a more privileged principal - is refused, because a transport that can
        change hands is a transport whose authority is decided by whoever holds it last.
        """
        self.ensure_authorizer(authorizer, allow_same_authority=False)

    def ensure_authorizer(
        self, authorizer: OperationAuthorizer, *, allow_same_authority: bool = True
    ) -> None:
        """Bind an unbound client, accept the same authority again, refuse anything else."""
        current = self._authorizer
        if isinstance(current, DenyAllAuthorizer):
            self._check_boundary_site(authorizer)
            self._authorizer = authorizer
            return
        if allow_same_authority and _same_authority(current, authorizer):
            return
        raise AuthorizationError(
            "this client is already bound to an authorization boundary; it cannot be rebound to "
            "another authority"
        )

    def _authorize(self, operation: str | None) -> None:
        if operation is None:
            raise UnsupportedOperation(
                self.service,
                "authorize operation",
                "this client has no operation mapped to the requested route",
            )
        self._authorizer.authorize(operation)

    def _authorize_typed_operation(self, doctype: str, operation: str) -> None:
        """Authorize a typed helper; specialized clients may narrow by DocType."""
        authority_attribute = {
            "get": "READ_OPERATION",
            "list": "READ_OPERATION",
            "count": "GL_READ_OPERATION",
            "create": "WRITE_OPERATION",
            "update": "WRITE_OPERATION",
            "submit": "SUBMIT_OPERATION",
        }.get(operation)
        if authority_attribute is None:
            raise UnsupportedOperation(
                self.service, operation, f"no typed authorization mapping exists for {operation!r}"
            )
        self._authorize(getattr(self, authority_attribute))

    def authorize_route(self, route: ResourceRoute) -> None:
        """Authorize the platform operation a parsed route requires.

        The typed methods authorize before they build a request, and the clients that enforce a
        boundary call this at the request boundary as well, so a caller who reaches `request()`
        directly is authorized exactly as a typed call is - including when the authorizer denies
        everything. It is a second check of the same authority, never a weaker one.
        """
        kind = ROUTE_AUTHORIZATION[route.operation]
        self._authorize(self.READ_OPERATION if kind == "read" else self.WRITE_OPERATION)

    # -- reads -----------------------------------------------------------
    def get_document(self, doctype: str, name: str) -> dict[str, Any]:
        self._authorize_typed_operation(doctype, "get")
        path = f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
        response = self.request("GET", path, idempotent=True, operation=f"get {doctype}")
        body = json_body(response, service=self.service, operation="get_document")
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        if envelope is None or not isinstance(envelope.get("data"), Mapping):
            raise MalformedResponse(
                self.service,
                f"get {doctype}",
                f"the response had no document object for {doctype} {name!r}",
            )
        return dict(cast("Mapping[str, Any]", envelope["data"]))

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
        self._authorize_typed_operation(doctype, "list")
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
        self._authorize_typed_operation(doctype, "count")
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
        count = cast("Mapping[str, Any]", body)["data"]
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
        self._authorize_typed_operation(doctype, "create")
        path = f"/api/resource/{quote(doctype)}"
        response = self.request(
            "POST", path, json=dict(document), operation=f"create {doctype}"
        )
        body = json_body(response, service=self.service, operation="create_document")
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        if envelope is None or not isinstance(envelope.get("data"), Mapping):
            raise MalformedResponse(
                self.service,
                f"create {doctype}",
                f"the response had no created {doctype} document",
            )
        return dict(cast("Mapping[str, Any]", envelope["data"]))

    def update_document(
        self, doctype: str, name: str, document: Mapping[str, Any]
    ) -> dict[str, Any]:
        self._authorize_typed_operation(doctype, "update")
        path = f"/api/resource/{quote(doctype)}/{quote(name, safe='')}"
        response = self.request(
            "PUT", path, json=dict(document), operation=f"update {doctype}"
        )
        body = json_body(response, service=self.service, operation="update_document")
        envelope = cast("Mapping[str, Any]", body) if isinstance(body, Mapping) else None
        if envelope is None or not isinstance(envelope.get("data"), Mapping):
            raise MalformedResponse(
                self.service,
                f"update {doctype}",
                f"the response had no updated {doctype} document",
            )
        return dict(cast("Mapping[str, Any]", envelope["data"]))

    def submit_document(self, doctype: str, name: str) -> dict[str, Any]:
        """Submit the document the Site already holds.

        Two paths, chosen by configuration, because they are not equivalent upstream:

        * ``api_version="v2"`` (default): ``POST /api/v2/document/<doctype>/<name>/method/submit``.
          This is the route the framework's own deprecation notice points at.
        * ``api_version="v1"``: ``POST /api/method/frappe.client.submit`` with the document body.
          Frappe marks this RPC deprecated from 2026-12-03 and removes it in v18, so it is a
          compatibility path for Sites that do not expose v2, not the default.

        Neither path is trusted for a posting claim: the caller verifies by read-back.

        A client whose `SUBMIT_OPERATION` is `None` has no submit path: the agency's draft-only
        adapter is built that way, so submission is absent rather than merely unauthorised.
        """
        if self.SUBMIT_OPERATION is None:
            raise UnsupportedOperation(
                self.service,
                f"submit {doctype}",
                "this client exposes no submit operation; it creates drafts only",
            )
        self._authorize_typed_operation(doctype, "submit")
        if self._api_version == "v2":
            path = f"/api/v2/document/{quote(doctype)}/{quote(name, safe='')}/method/submit"
            response = self.request("POST", path, json={}, operation=f"submit {doctype}")
        else:
            response = self.request(
                "POST",
                "/api/method/frappe.client.submit",
                json={"doc": {"doctype": doctype, "name": name}},
                operation=f"submit {doctype}",
            )
        body = json_body(response, service=self.service, operation="submit_document")
        if isinstance(body, dict):
            envelope = cast("Mapping[str, Any]", body)
            return envelope.get("message") or envelope.get("data") or {}
        return {}

    # -- capability probe ------------------------------------------------
    def probe_doctype(self, doctype: str) -> "DoctypeProbe":
        """Whether this credential can read the DocType, and why not when it cannot.

        A 404 is a missing app, a 403 is a Site permission refusal, authentication failures and
        internal authorization-boundary failures propagate, and transient or malformed answers keep
        their own capability reasons.
        """
        path = f"/api/resource/{quote(doctype)}"
        try:
            response = self.request(
                "GET",
                path,
                params={"limit_page_length": 1, "fields": '["name"]'},
                idempotent=True,
                operation=f"probe {doctype}",
            )
        except AuthenticationError:
            # A rejected credential is the deployment's problem, not a fact about one DocType.
            raise
        except NotFoundError:
            return DoctypeProbe(
                doctype, False, CapabilityReason.NOT_INSTALLED,
                "the DocType is not installed on this Site",
            )
        except ForbiddenError:
            return DoctypeProbe(
                doctype, False, CapabilityReason.PERMISSION_DENIED,
                "this credential may not read the DocType",
            )
        except TransientError as exc:
            reason = (
                CapabilityReason.TIMEOUT
                if "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower()
                else CapabilityReason.SERVICE_UNAVAILABLE
            )
            return DoctypeProbe(doctype, False, reason, f"the Site did not answer: {exc}"[:300])
        except MalformedResponse as exc:
            return DoctypeProbe(
                doctype, False, CapabilityReason.MALFORMED,
                f"the answer was malformed: {exc}"[:300],
            )
        try:
            body = json_body(response, service=self.service, operation=f"probe {doctype}")
            document_list(body, service=self.service, operation=f"probe {doctype}")
        except MalformedResponse as exc:
            return DoctypeProbe(
                doctype, False, CapabilityReason.MALFORMED,
                f"the answer was malformed: {exc}"[:300],
            )
        return DoctypeProbe(doctype, True, CapabilityReason.AVAILABLE)

    def doctype_available(self, doctype: str) -> bool:
        """Whether this credential can read the DocType at all."""
        return self.probe_doctype(doctype).available

    def supports_field(self, doctype: str, fieldname: str) -> bool:
        """Whether this Site can return and filter on `fieldname` for `doctype`.

        Used for the custom fields the platform relies on for remote idempotency, opportunity identity
        and the customer's Organization identity. Three answers, not two: True when the probe
        succeeded, False only when the Site positively said the field is not on the DocType, and an
        exception when the probe could not be taken. The distinction matters because the two negative
        answers lead to different decisions - "the field is missing" lets a caller work without it, and
        "the probe failed" must stop the caller rather than let it proceed as if the field were absent.
        """
        try:
            self.find_documents(
                doctype, [], fields=["name", fieldname], limit=1, order_by="modified desc"
            )
        except ExternalServiceError as exc:
            if _names_a_missing_field(exc):
                return False
            raise
        return True


#: What a Site says when a query names a column the DocType's table does not have.
#:
#: Frappe does not check list fields against the DocType: the query reaches the database, and MariaDB
#: answers with error 1054, "Unknown column 'tabCustomer.field' in 'field list'", which Frappe returns
#: as an OperationalError - a 5xx, so it arrives here as a transient failure rather than a validation
#: one. Nothing else in the adapters' error mapping produces that text, and the other ways a probe can
#: fail do not: a missing DocType is a 404, a refused credential a 401 or 403, an unreadable answer a
#: MalformedResponse. That makes it the one signal a field-absence answer can be read from.
MISSING_FIELD_SIGNATURES: tuple[str, ...] = ("Unknown column", "1054")


def _names_a_missing_field(error: ExternalServiceError) -> bool:
    """Whether the Site positively said the queried field is not on the DocType."""
    if error.status_code == 404:
        # A 404 is the DocType missing, not the field. That is a different answer, and not one this
        # probe may read as "the field is absent".
        return False
    message = str(error)
    return any(signature in message for signature in MISSING_FIELD_SIGNATURES)


def _same_authority(left: OperationAuthorizer, right: OperationAuthorizer) -> bool:
    """Whether two authorizers describe the same boundary, Site and subject."""
    if left is right:
        return True
    if getattr(left, "boundary", None) != getattr(right, "boundary", None):
        return False
    if _normalise_url(getattr(left, "transport_base_url", "") or "") != _normalise_url(
        getattr(right, "transport_base_url", "") or ""
    ):
        return False
    for attribute in (
        "company",
        "company_currency",
        "legal_entity",
        "customer_id",
        "credential_ref",
    ):
        left_value = getattr(left, attribute, None)
        right_value = getattr(right, attribute, None)
        if left_value != right_value:
            return False
    return True


__all__ = ["API_VERSIONS", "DoctypeProbe", "FrappeClient", "UnsupportedOperation"]
