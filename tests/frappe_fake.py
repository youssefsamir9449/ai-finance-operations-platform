"""A Frappe Site double: the DocType routes, envelopes and failures the adapters must survive.

It is deliberately dumb about business rules. It answers the framework's routes, applies the filters
it understands, and can be told to answer with a missing app, a permission failure, a validation
failure, a timeout or a malformed envelope. What it never does is guess a default the real Site would
apply, so a test cannot pass because the double filled in a field the adapter forgot to send.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote

import httpx

#: The Site-side conditional update the agency transport sends. The fake answers it the way the
#: staging extension documents: lock the document, check its Company, refuse a reassignment, apply the
#: allowlisted change and answer with the Company that was validated. It is a double for the client's
#: handling of that contract, not evidence that the extension works: Gate A18 needs a real Site.
CONDITIONAL_UPDATE_PATH = "/api/method/finance_platform_staging.company_update.conditional_update"
COMPLETE_READ_PATH = "/api/method/finance_platform_staging.agency_reads.complete_read"
#: The Site-side origin claim. The fake applies it under one lock, the way the documented endpoint
#: does inside one row-locked transaction: the field is written only when the locked row holds no
#: origin, and the answer is the persisted value whichever request won. It is a contract double,
#: not proof of live MariaDB row-lock behaviour.
CUSTOMER_ORIGIN_CLAIM_PATH = (
    "/api/method/finance_platform_staging.customer_origin.claim_origin"
)
COMPANY_SCOPED_DOCTYPES = {"Quotation", "Project", "Timesheet", "Sales Invoice", "Payment Entry"}


def frappe_metadata_missing_field_response(
    fieldname: str,
    *,
    include_exception: bool = False,
    message: str | None = None,
) -> httpx.Response:
    """Build the Frappe 16 REST v1 DataError response for metadata field validation."""
    error_message = message if message is not None else f"Field not permitted in query: {fieldname}"
    message_log_entry: dict[str, Any] = {
        "message": error_message,
        "title": "Message",
        "indicator": "red",
        "raise_exception": 1,
        "__frappe_exc_id": "missing-field-contract",
    }
    body: dict[str, Any] = {
        "exc_type": "DataError",
        "_server_messages": json.dumps([json.dumps(message_log_entry)]),
    }
    if include_exception:
        body["exception"] = f"frappe.exceptions.DataError: {error_message}"
    return httpx.Response(417, json=body)



@dataclass
class FakeFrappeSite:
    """One Site, several DocTypes, and the failures a Site can produce."""

    #: DocType -> rows. A row carries whatever the test put there.
    rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: DocTypes whose app is not installed: the route answers 404.
    missing: set[str] = field(default_factory=set)
    #: DocTypes this credential may not read: the route answers 403.
    forbidden: set[str] = field(default_factory=set)
    #: Override a whole route by path suffix, for one-off failures.
    overrides: dict[str, Callable[[httpx.Request], httpx.Response]] = field(default_factory=dict)
    #: Status code the Site answers a create with, to simulate a validation failure.
    create_status: int | None = None
    create_error: str = ""
    #: When set, every request raises a timeout instead of answering.
    timeout: bool = False
    #: When set, the Site-side conditional update answers with this status instead of applying.
    conditional_update_status: int | None = None
    #: Status returned by the Site-side complete-read endpoint, for refusal-path contract tests.
    complete_read_status: int | None = None
    #: Status returned by the Site-side origin claim instead of answering, for failure injection.
    #: `404` stands for a Site without the staging extension: the unknown-method answer that
    #: carries no `DoesNotExistError` document refusal.
    customer_origin_claim_status: int | None = None
    #: When set, the Site-side origin claim enforces the 0.5.0 endpoint contract for Deals: a
    #: claim naming a Deal outside this set is refused with a `DoesNotExistError` 404, exactly
    #: as the real endpoint refuses an origin pointing at a Deal that does not exist.
    customer_origin_known_deals: set[str] | None = None
    #: Recorded (method, path, params, json) tuples, in order.
    requests: list[tuple[str, str, dict[str, Any], Any]] = field(default_factory=list)
    _counter: int = 0
    #: The stand-in for the endpoint's row lock: a claim's read-decide-write is atomic under it,
    #: which is what the real Site's `for update` transaction guarantees and a plain PUT does not.
    _claim_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # -- wiring ----------------------------------------------------------
    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://agency.frappe.test",
            transport=httpx.MockTransport(self.handle),
        )

    # -- request handling ------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        payload: Any = None
        if request.content:
            try:
                payload = json.loads(request.content)
            except ValueError:
                payload = None
        self.requests.append((request.method, request.url.path, params, payload))
        if self.timeout:
            raise httpx.TimeoutException("timed out", request=request)

        for suffix, responder in self.overrides.items():
            if request.url.path.endswith(suffix):
                return responder(request)

        path = request.url.path
        if path == CONDITIONAL_UPDATE_PATH:
            return self._conditional_update(payload or {})
        if path == COMPLETE_READ_PATH:
            return self._complete_read(payload or {})
        if path == CUSTOMER_ORIGIN_CLAIM_PATH:
            return self._customer_origin_claim(payload or {})

        if path.startswith("/api/v2/doctype/") and path.endswith("/count"):
            doctype = unquote(path.split("/")[4])
            guard = self._guard(doctype)
            if guard is not None:
                return guard
            return httpx.Response(
                200, json={"data": len(self._matching(doctype, params.get("filters")))}
            )

        if path.startswith("/api/resource/"):
            parts = [unquote(part) for part in path[len("/api/resource/") :].split("/") if part]
            doctype = parts[0]
            guard = self._guard(doctype)
            if guard is not None:
                return guard
            if request.method == "GET" and len(parts) == 1:
                return httpx.Response(200, json={"data": self._list(doctype, params)})
            if request.method == "POST" and len(parts) == 1:
                return self._create(doctype, payload or {})
            if request.method == "GET" and len(parts) == 2:
                return self._get(doctype, parts[1])
            if request.method == "PUT" and len(parts) == 2:
                return self._update(doctype, parts[1], payload or {})
        return httpx.Response(404, json={"exc_type": "NotFound", "message": path})

    # -- helpers ---------------------------------------------------------
    def _guard(self, doctype: str) -> httpx.Response | None:
        if doctype in self.missing:
            return httpx.Response(
                404,
                json={
                    "exc_type": "DoesNotExistError",
                    "exception": f"DocType {doctype} not found",
                },
            )
        if doctype in self.forbidden:
            return httpx.Response(
                403,
                json={"exc_type": "PermissionError", "exception": f"No permission for {doctype}"},
            )
        return None

    def _matching(self, doctype: str, raw: Any) -> list[dict[str, Any]]:
        """The rows the Site would answer with, with the filters it understands applied."""
        rows = list(self.rows.get(doctype, []))
        if raw:
            filters = json.loads(raw) if isinstance(raw, str) else raw
            for condition in filters:
                fieldname, operator, value = condition[0], condition[1], condition[2]
                if operator == "=":
                    rows = [row for row in rows if str(row.get(fieldname, "")) == str(value)]
                elif operator == "like":
                    needle = str(value).strip("%")
                    rows = [row for row in rows if needle in str(row.get(fieldname, ""))]
                else:  # pragma: no cover - the adapters only use = and like
                    raise AssertionError(f"the fake does not implement {operator}")
        return rows

    def _list(self, doctype: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = self._matching(doctype, params.get("filters"))
        limit = int(params.get("limit_page_length", 20) or 20)
        start = int(params.get("limit_start", 0) or 0)
        return rows[start : start + limit]

    def _create(self, doctype: str, payload: dict[str, Any]) -> httpx.Response:
        if self.create_status is not None:
            return httpx.Response(
                self.create_status,
                json={
                    "_server_messages": json.dumps([json.dumps({"message": self.create_error})]),
                    "exc_type": "ValidationError",
                },
            )
        self._counter += 1
        name = str(payload.get("name") or f"{doctype.replace(' ', '-').upper()}-{self._counter:04d}")
        document = {**payload, "name": name}
        self.rows.setdefault(doctype, []).append(document)
        return httpx.Response(200, json={"data": document})

    def _get(self, doctype: str, name: str) -> httpx.Response:
        for row in self.rows.get(doctype, []):
            if str(row.get("name")) == name:
                return httpx.Response(200, json={"data": row})
        return httpx.Response(
            404, json={"exc_type": "DoesNotExistError", "exception": f"{doctype} {name} not found"}
        )

    def _update(self, doctype: str, name: str, payload: dict[str, Any]) -> httpx.Response:
        for row in self.rows.get(doctype, []):
            if str(row.get("name")) == name:
                row.update(payload)
                return httpx.Response(200, json={"data": row})
        return httpx.Response(
            404, json={"exc_type": "DoesNotExistError", "exception": f"{doctype} {name} not found"}
        )

    def _conditional_update(self, payload: dict[str, Any]) -> httpx.Response:
        """One locked, Company-checked update of an allowlisted field set."""
        doctype = str(payload.get("doctype") or "")
        name = str(payload.get("name") or "")
        values = payload.get("values") or {}
        company = str(payload.get("company") or "")
        if not doctype or not name:
            return httpx.Response(
                400, json={"exc_type": "ValidationError", "exception": "doctype and name are required"}
            )
        if "company" in values:
            return httpx.Response(
                417,
                json={
                    "exc_type": "ValidationError",
                    "exception": "a conditional update does not reassign a document",
                },
            )
        for row in self.rows.get(doctype, []):
            if str(row.get("name")) != name:
                continue
            held = str(row.get("company") or "")
            if not held or held != company:
                return httpx.Response(
                    403,
                    json={
                        "exc_type": "PermissionError",
                        "exception": f"{doctype} {name} is not in Company {company}",
                    },
                )
            if self.conditional_update_status is not None:
                return httpx.Response(
                    self.conditional_update_status,
                    json={"exc_type": "ValidationError", "exception": "refused"},
                )
            row.update(values)
            return httpx.Response(
                200,
                json={
                    "message": {
                        "updated": True,
                        "company": held,
                        "changed": sorted(values),
                        "doctype": doctype,
                        "name": name,
                    }
                },
            )
        return httpx.Response(
            404, json={"exc_type": "DoesNotExistError", "exception": f"{doctype} {name} not found"}
        )

    def _customer_origin_claim(self, payload: dict[str, Any]) -> httpx.Response:
        """One row-locked conditional assignment of a Customer's originating Deal.

        The real endpoint locks the Customer row, writes `crm_deal` only when it is empty and
        answers with the persisted value; this double does the same under one lock, so two
        concurrent claims serialise exactly as they would against one InnoDB row. It is a contract
        double for the client and the lifecycle, not proof of live MariaDB locking.
        """
        if self.customer_origin_claim_status is not None:
            status = self.customer_origin_claim_status
            if status == 404:
                # Frappe answers an unknown whitelisted method with a bare 404, no exc_type.
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                status, json={"exc_type": "ValidationError", "exception": "claim refused"}
            )
        if not isinstance(payload, dict) or set(payload) != {"customer", "deal"}:
            return httpx.Response(
                400, json={"exc_type": "ValidationError", "exception": "malformed claim"}
            )
        customer = str(payload.get("customer") or "")
        deal = str(payload.get("deal") or "")
        if not customer or not deal:
            return httpx.Response(
                400, json={"exc_type": "ValidationError", "exception": "malformed claim"}
            )
        if self.customer_origin_known_deals is not None and deal not in self.customer_origin_known_deals:
            return httpx.Response(
                404,
                json={
                    "exc_type": "DoesNotExistError",
                    "exception": f"CRM Deal {deal} not found",
                },
            )
        with self._claim_lock:
            for row in self.rows.get("Customer", []):
                if str(row.get("name")) != customer:
                    continue
                held = str(row.get("crm_deal") or "")
                if held:
                    return httpx.Response(
                        200,
                        json={
                            "message": {
                                "claimed": False,
                                "crm_deal": held,
                                "customer": customer,
                            }
                        },
                    )
                row["crm_deal"] = deal
                return httpx.Response(
                    200,
                    json={"message": {"claimed": True, "crm_deal": deal, "customer": customer}},
                )
        return httpx.Response(
            404,
            json={
                "exc_type": "DoesNotExistError",
                "exception": f"Customer {customer} not found",
            },
        )

    def _complete_read(self, payload: dict[str, Any]) -> httpx.Response:
        """Contract double for one bounded Site read, not a live permission or DB simulation."""
        if self.complete_read_status is not None:
            return httpx.Response(
                self.complete_read_status,
                json={"exc_type": "ValidationError", "exception": "complete read refused"},
            )
        doctype = str(payload.get("doctype") or "")
        fields = payload.get("fields")
        filters = payload.get("filters")
        company = payload.get("company")
        if (
            not doctype
            or set(payload) != {"doctype", "filters", "fields", "company"}
            or not isinstance(fields, list)
            or not isinstance(filters, list)
        ):
            return httpx.Response(
                400, json={"exc_type": "ValidationError", "exception": "malformed complete read"}
            )
        if doctype in COMPANY_SCOPED_DOCTYPES:
            if not company or ["company", "=", company] not in filters:
                return httpx.Response(
                    403, json={"exc_type": "PermissionError", "exception": "Company boundary missing"}
                )
        elif company not in (None, ""):
            return httpx.Response(
                400, json={"exc_type": "ValidationError", "exception": "unexpected Company authority"}
            )

        guard = self._guard(doctype)
        if guard is not None:
            return guard
        matched = sorted(
            self._matching(doctype, filters),
            key=lambda row: str(row.get("name") or ""),
        )
        if len(matched) > 500:
            return httpx.Response(
                417, json={"exc_type": "ValidationError", "exception": "complete read exceeds maximum"}
            )
        result = [{field: row[field] for field in fields if field in row} for row in matched]
        return httpx.Response(
            200,
            json={
                "message": {
                    "doctype": doctype,
                    "company": company if doctype in COMPANY_SCOPED_DOCTYPES else None,
                    "rows": result,
                    "read_consistency": "single-permission-aware-query",
                }
            },
        )

    # -- assertions ------------------------------------------------------
    def paths(self) -> list[str]:
        return [path for _method, path, _params, _payload in self.requests]

    def writes(self) -> list[tuple[str, str, Any]]:
        return [
            (method, path, payload)
            for method, path, _params, payload in self.requests
            if method in {"POST", "PUT", "DELETE"} and path != COMPLETE_READ_PATH
        ]

    def created(self, doctype: str) -> list[dict[str, Any]]:
        return [
            payload
            for method, path, payload in self.writes()
            if method == "POST" and path.endswith("/api/resource/" + doctype)
        ]
