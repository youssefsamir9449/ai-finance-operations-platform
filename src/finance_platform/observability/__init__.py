"""Correlation propagation and the OpenTelemetry attachment point.

The correlation id is the platform's own identifier, deliberately separate from a trace id: it
survives trace retention because evidence records carry it. OpenTelemetry exporters attach to
`configure_logging` output and to the adapters' request hooks; no exporter is configured in the
bootstrap.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from finance_platform.logging import current_correlation_id

CORRELATION_HEADER = "X-Correlation-ID"

_request_count: ContextVar[int] = ContextVar("request_count", default=0)


def correlation_headers(correlation_id: str | None = None) -> dict[str, str]:
    """Headers every outbound call carries so a trace can be joined across systems."""
    value = correlation_id or current_correlation_id()
    return {CORRELATION_HEADER: value} if value else {}


@contextmanager
def span(name: str, **attributes: object) -> Generator[dict[str, object], None, None]:
    """Placeholder-free tracing seam: records the span on the active logger.

    When an OpenTelemetry tracer is configured this context manager is where it attaches; the
    bootstrap logs the span so correlation is observable today without an exporter.
    """
    from finance_platform.logging import get_logger

    log = get_logger("finance_platform.observability")
    log.debug("span.start", extra={"span": name, "attributes": attributes})
    carrier: dict[str, object] = {"name": name, **attributes}
    try:
        yield carrier
    finally:
        log.debug("span.end", extra={"span": name})
