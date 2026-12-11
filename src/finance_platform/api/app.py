"""The platform's HTTP surface.

In the bootstrap it exposes liveness, readiness and build metadata. The human approval interface
is a domain service today; its HTTP surface lands with the vertical slice (docs/roadmap.md).
"""

from __future__ import annotations

import uuid
from typing import Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from finance_platform import __version__
from finance_platform.config import Settings, load_settings
from finance_platform.integrations.readiness import CapabilityReport, deployment_readiness
from finance_platform.logging import (
    bind_correlation_id,
    configure_logging,
    get_logger,
    reset_correlation_id,
)
from finance_platform.observability import CORRELATION_HEADER

log = get_logger("finance_platform.api")


def create_app(
    settings: Settings | None = None,
    *,
    capabilities: Callable[[], CapabilityReport] | None = None,
) -> FastAPI:
    """Build the application.

    `capabilities` is the deployment's probe of the Sites it talks to. When it is supplied, `/readyz`
    reports a deployment as degraded if a required app or DocType is not readable, instead of only
    checking that credentials exist. When it is not supplied, readiness covers configuration only and
    says so by reporting no capabilities at all.
    """
    settings = settings or load_settings()
    configure_logging(settings.service_name, settings.log_level)

    app = FastAPI(
        title="AI Finance Operations Platform",
        version=__version__,
        description=(
            "Thin integration layer over Frappe CRM, ERPNext, Euron Open AgentOS, Frappe Press, "
            "Temporal, Docling and OpenBao. This service does not own accounting records."
        ),
    )
    app.state.settings = settings

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        incoming = request.headers.get(CORRELATION_HEADER)
        correlation_id = incoming or f"fin-{uuid.uuid4().hex}"
        token = bind_correlation_id(correlation_id)
        try:
            response: Response = await call_next(request)
        finally:
            reset_correlation_id(token)
        response.headers[CORRELATION_HEADER] = correlation_id
        return response

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        """Liveness only: the process is running and can answer."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"])
    def readyz() -> JSONResponse:
        """Readiness: is every dependency this deployment needs configured?

        In the bootstrap nothing is configured, so this reports `degraded` and names what is
        missing instead of pretending to be ready.
        """
        report = deployment_readiness(
            settings, capabilities() if capabilities is not None else None
        )
        return JSONResponse(
            status_code=200 if report.ready else 503,
            content=report.as_dict(),
        )

    @app.get("/version", tags=["ops"])
    def version() -> dict[str, object]:
        return {
            "service": settings.service_name,
            "version": __version__,
            "environment": settings.environment.value,
            "capabilities": {
                "live_integrations": False,
                "temporal_worker_running": False,
                "approval_http_interface": False,
            },
        }

    return app


app = create_app()
