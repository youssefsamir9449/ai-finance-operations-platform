"""Shared HTTP adapter behaviour: errors, retries, timeouts, correlation."""

from __future__ import annotations

from enum import Enum

import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, cast

import httpx

from finance_platform.logging import get_logger
from finance_platform.observability import correlation_headers

log = get_logger("finance_platform.integrations")


class ExternalServiceError(Exception):
    """A call to an external system failed. Carries what a caller needs to decide."""

    def __init__(
        self,
        service: str,
        operation: str,
        message: str,
        *,
        retryable: bool,
        status_code: int | None = None,
        code: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        super().__init__(f"{service}.{operation}: {message}")
        self.service = service
        self.operation = operation
        self.message = message
        self.retryable = retryable
        self.status_code = status_code
        self.code = code
        self.correlation_id = correlation_id


class TransientError(ExternalServiceError):
    def __init__(self, service: str, operation: str, message: str, **kw: Any) -> None:
        super().__init__(service, operation, message, retryable=True, **kw)


class PermanentError(ExternalServiceError):
    def __init__(self, service: str, operation: str, message: str, **kw: Any) -> None:
        super().__init__(service, operation, message, retryable=False, **kw)


class AuthenticationError(PermanentError):
    """Credentials were rejected. One re-authentication attempt is allowed."""


class ForbiddenError(PermanentError):
    """Credentials are valid but the identity lacks the permission. Never retried."""


class NotFoundError(PermanentError):
    pass


class ConflictError(PermanentError):
    pass


class CapabilityReason(str, Enum):
    """Why a capability probe answered the way it did.

    "Not available" is not one fact. A DocType the app does not ship, a credential the Site will not
    let read it, an authorization that could not be established, a malformed answer, a timeout and a
    question nobody asked are six different situations with six different remedies, and collapsing
    them into one boolean is what made an operator unable to tell which one they had.
    """

    AVAILABLE = "available"
    NOT_INSTALLED = "not_installed"
    PERMISSION_DENIED = "permission_denied"
    AUTHORIZATION_UNAVAILABLE = "authorization_unavailable"
    MALFORMED = "malformed_response"
    TIMEOUT = "timeout"
    SERVICE_UNAVAILABLE = "service_unavailable"
    NOT_ESTABLISHED = "not_established"
    NOT_PROBED = "not_probed"


class VerificationError(RuntimeError):
    """A write succeeded by response but the read-back does not confirm the effect."""


class MalformedResponse(PermanentError):
    """A response arrived but does not have the shape the contract requires.

    Distinct from an empty result on purpose: an empty list is a fact, a null, a missing key or a
    string where a list belongs is a broken answer, and treating the second as the first is how an
    incomplete read becomes a successful one.
    """

    def __init__(self, service: str, operation: str, message: str, **kw: Any) -> None:
        super().__init__(service, operation, message, **kw)


def document_list(
    body: object, *, service: str, operation: str, where: str = "data"
) -> list[Mapping[str, Any]]:
    """Validate a Frappe resource-list envelope and return its rows.

    The only valid empty result is an actual empty list. A missing property, null, a dictionary, a
    string, a number or a row that is not an object is refused rather than read as "no rows".
    """
    if not isinstance(body, Mapping):
        raise MalformedResponse(
            service, operation, f"the response was {type(body).__name__}, not an object"
        )
    envelope = cast("Mapping[str, object]", body)
    if where not in envelope:
        raise MalformedResponse(
            service, operation, f"the response has no {where!r} property"
        )
    rows = envelope[where]
    if not isinstance(rows, list):
        raise MalformedResponse(
            service,
            operation,
            f"{where!r} was {type(rows).__name__}, not a list",
        )
    for index, row in enumerate(cast("list[object]", rows)):
        if not isinstance(row, Mapping):
            raise MalformedResponse(
                service,
                operation,
                f"{where}[{index}] was {type(row).__name__}, not an object",
            )
    return cast("list[Mapping[str, Any]]", rows)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.2
    max_delay: float = 2.0
    retry_status: frozenset[int] = frozenset({408, 425, 429, 500, 502, 503, 504})

    def delay_for(self, attempt: int) -> float:
        return min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))


class HttpAdapter:
    """Base class for every integration client."""

    service: str = "external"

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        retry_policy: RetryPolicy | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)
        self._owns_client = client is None
        self._retry = retry_policy or RetryPolicy()
        self._sleep = sleep

    # -- overridable -----------------------------------------------------
    def _default_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _reauth(self) -> bool:
        """Refresh credentials after a 401. Returns True when a retry should be attempted.

        Base adapters have nothing to refresh. Adapters that hold a session override this. A 401
        means the request was rejected before it was processed, so replaying it once after a
        successful re-authentication cannot double-execute the operation; it is deliberately not
        gated on the idempotent flag, unlike retries for transient failures.
        """
        return False

    def _safe_operation_for_log(self, operation: str) -> str:
        """Return a non-sensitive operation label for structured logs."""
        return "redacted"

    # -- request path ----------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
        headers: Mapping[str, str] | None = None,
        idempotent: bool = False,
        operation: str | None = None,
        allow_reauth: bool = True,
    ) -> httpx.Response:
        operation = operation or f"{method.upper()} {path}"
        attempt = 1
        reauthenticated = False
        while True:
            error: ExternalServiceError
            # Headers are rebuilt on every attempt. An adapter that re-authenticates mid-call
            # updates its own credentials, so a retry must carry the token the adapter holds
            # *now*, not the one it held when the call started.
            attempt_headers = {
                **self._default_headers(),
                **correlation_headers(),
                **dict(headers or {}),
            }
            try:
                response = self._client.request(
                    method, path, params=params, json=json, headers=attempt_headers
                )
            except httpx.TimeoutException:
                error = TransientError(self.service, operation, "request timed out")
            except httpx.HTTPError as exc:
                error = TransientError(self.service, operation, f"transport failure: {exc}")
            else:
                if response.status_code < 400:
                    return response
                error = self._error_for(response, operation)

            if (
                isinstance(error, AuthenticationError)
                and allow_reauth
                and not reauthenticated
            ):
                if self._reauth():
                    reauthenticated = True
                    log.info(
                        "credentials refreshed after 401",
                        extra={
                            "service": self.service,
                            "operation": self._safe_operation_for_log(operation),
                        },
                    )
                    continue

            if error.retryable and idempotent and attempt < self._retry.max_attempts:
                delay = self._retry.delay_for(attempt)
                log.warning(
                    "external call failed; retrying",
                    extra={
                        "service": self.service,
                        "operation": self._safe_operation_for_log(operation),
                        "attempt": attempt,
                        "delay_seconds": delay,
                        "status_code": error.status_code,
                    },
                )
                self._sleep(delay)
                attempt += 1
                continue
            raise error

    def _error_for(self, response: httpx.Response, operation: str) -> ExternalServiceError:
        status = response.status_code
        code = None
        message = response.text[:200] if response.text else response.reason_phrase
        try:
            body = response.json()
            if isinstance(body, dict):
                payload = cast("Mapping[str, object]", body)
                code = str(payload.get("exc_type") or payload.get("error") or "")[:80] or None
                message = str(
                    payload.get("exception")
                    or payload.get("message")
                    or payload.get("error_description")
                    or _first_server_message(payload)
                    or message
                )[:300]
        except ValueError:
            pass

        kwargs: dict[str, Any] = {"status_code": status, "code": code}
        if status == 401:
            return AuthenticationError(
                self.service, operation, f"authentication rejected ({status})", **kwargs
            )
        if status == 403:
            return ForbiddenError(
                self.service, operation, f"permission denied ({status}): {message}", **kwargs
            )
        if status == 404:
            return NotFoundError(self.service, operation, f"not found: {message}", **kwargs)
        if status == 409:
            return ConflictError(self.service, operation, f"conflict: {message}", **kwargs)
        if status in self._retry.retry_status:
            return TransientError(self.service, operation, f"{status}: {message}", **kwargs)
        return PermanentError(self.service, operation, f"{status}: {message}", **kwargs)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "HttpAdapter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _first_server_message(body: Mapping[str, object]) -> str | None:
    """Frappe reports validation failures in `_server_messages` as a JSON string of objects."""
    raw = body.get("_server_messages")
    if not raw:
        return None
    try:
        import json

        messages = json.loads(raw) if isinstance(raw, str) else raw
        sequence = cast("list[object]", messages) if isinstance(messages, list) else []
        first = sequence[0] if sequence else None
        if isinstance(first, str):
            parsed = json.loads(first)
            return str(cast("Mapping[str, object]", parsed).get("message") or first)
        if isinstance(first, dict):
            return str(cast("Mapping[str, object]", first).get("message") or "")
    except (ValueError, TypeError, IndexError):
        return None
    return None


def json_body(response: httpx.Response, *, service: str, operation: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise PermanentError(
            service, operation, "response was not JSON", status_code=response.status_code
        ) from exc
