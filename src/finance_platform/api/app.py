"""The platform's HTTP surface.

In the bootstrap it exposes liveness, readiness and build metadata. The human approval interface
is a domain service today; its HTTP surface lands with the vertical slice (docs/roadmap.md).
"""

from __future__ import annotations

import uuid
from typing import Callable, cast

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from finance_platform import __version__
from finance_platform.config import Settings, load_settings
from finance_platform.integrations.readiness import (
    CapabilityReport,
    TemporalProbe,
    deployment_capabilities,
    deployment_readiness,
)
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
    temporal_probe: TemporalProbe | None = None,
) -> FastAPI:
    """Build the application.

    The default `capabilities` provider is the real one: it probes the agency Site's DocTypes and
    Temporal connectivity from this deployment's own settings, at the moment readiness is evaluated.
    Nothing is probed at import, and nothing is probed for an integration the deployment has not
    configured, so importing the module cannot turn into a network call.

    `capabilities` and `temporal_probe` exist so a test can supply a deterministic provider instead of
    a live Site. Supplying neither is not a way to skip the checks: the default provider is what a
    deployed process uses, and a required integration it cannot probe is reported as not ready.
    """
    settings = settings or load_settings()
    configure_logging(settings.service_name, settings.log_level)
    probe: Callable[[], CapabilityReport] = capabilities or (
        lambda: deployment_capabilities(settings, temporal_probe=temporal_probe)
    )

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
            response: Response = cast("Response", await call_next(request))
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
        """Readiness: configuration, the capabilities the deployment depends on, and Temporal.

        A deployment with credentials but a Site missing an app is degraded, an unreachable Temporal
        is degraded, and a probe that could not be taken is reported as `not_probed` rather than as a
        pass. `unverified` names what this endpoint cannot prove.
        """
        report = deployment_readiness(settings, probe())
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
