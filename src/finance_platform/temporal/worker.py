"""Worker entry point.

Not run in the bootstrap: no Temporal cluster is connected. The module exists so the composition
of settings → adapters → activities is written down and testable, and so the worker can be started
with one command once a cluster exists.
"""

from __future__ import annotations

import asyncio
from typing import Callable

from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker

from finance_platform.config import ConfigurationError, Settings, load_settings
from finance_platform.domain.approvals import ApprovalService, InMemoryApprovalStore
from finance_platform.domain.integration_mappings import InMemoryClientRegistry
from finance_platform.integrations.base import RetryPolicy
from finance_platform.integrations.erpnext.client import ErpNextClient
from finance_platform.integrations.euron.client import EuronClient
from finance_platform.integrations.openbao.client import OpenBaoClient
from finance_platform.logging import configure_logging, get_logger
from finance_platform.storage import ObjectStore
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from finance_platform.temporal.workflows.ap_invoice import SupplierInvoiceWorkflow

log = get_logger("finance_platform.worker")


class UnconfiguredStore(ObjectStore):
    """Fails loudly: object storage must be configured before a worker runs."""

    def put(self, key: str, data: bytes, *, content_type: str):  # type: ignore[override]
        raise ConfigurationError("object storage is not configured")

    def get(self, key: str) -> bytes:  # type: ignore[override]
        raise ConfigurationError("object storage is not configured")

    def exists(self, key: str) -> bool:  # type: ignore[override]
        raise ConfigurationError("object storage is not configured")


def build_activities(
    settings: Settings,
    *,
    registry: InMemoryClientRegistry | None = None,
    store: ObjectStore | None = None,
    extractor: object | None = None,
) -> APInvoiceActivities:
    """Compose the activity container from settings.

    Per-customer ERPNext credentials are read from OpenBao at call time; the factory below is the
    single place a Site client is created, which is what keeps one customer's writes out of
    another's Site.
    """
    if settings.euron.state().value != "configured":
        raise ConfigurationError("euron is not configured")
    if settings.openbao.state().value != "configured":
        raise ConfigurationError("openbao is not configured")

    openbao = OpenBaoClient(
        settings.openbao.base_url or "",
        token=settings.openbao.token or "",
        kv_mount=settings.openbao.kv_mount,
        timeout=settings.openbao.timeout_seconds,
    )
    def euron_for(customer_id: str) -> tuple[EuronClient, str]:
        """One Euron client per customer, bound to that customer's own project and agent.

        There is no shared default project: the customer's binding is the only source of both the
        project and the agent id, so an activity cannot accidentally act in another customer's
        project by falling back to a global setting.
        """
        record = registry.get(customer_id)
        if not record.euron.agent_ids:
            raise ConfigurationError(f"customer {customer_id} has no provisioned Euron agent")
        return (
            EuronClient(
                settings.euron.base_url or "",
                api_key=settings.euron.api_key or "",
                project_id=record.euron.project_id,
                timeout=settings.euron.timeout_seconds,
                retry_policy=RetryPolicy(max_attempts=3),
            ),
            record.euron.agent_ids[0],
        )

    def erpnext_for(binding) -> ErpNextClient:  # type: ignore[no-untyped-def]
        secret = openbao.read_kv(binding.secret_path)
        return ErpNextClient(
            binding.site_base_url,
            api_key=secret.get("api_key"),
            api_secret=secret.get("api_secret"),
            api_version=settings.erpnext.api_version,
            timeout=settings.erpnext.timeout_seconds,
        )

    registry = registry or InMemoryClientRegistry()
    return APInvoiceActivities(
        registry=registry,
        extractor=extractor or _unconfigured_extractor(),
        euron_factory=euron_for,
        erpnext_factory=erpnext_for,
        approvals=build_approval_service(),
        store=store or UnconfiguredStore(),
    )


def build_approval_service() -> ApprovalService:
    """Approval persistence and identity for a deployed worker.

    Two things are deliberately not satisfied here. There is no durable approval store: the
    in-memory store loses every approval on restart and coordinates nothing across processes, so a
    deployment must not post on it. And there is no identity provider, so the default verifier
    refuses every assertion. Both failures are fail-closed: with this composition an approval cannot
    be recorded and a submission cannot be authorized, which is the correct state until the durable
    store and the approval surface exist. Tests compose their own service with an explicit test
    verifier.
    """
    return ApprovalService(store=InMemoryApprovalStore())


def _unconfigured_extractor() -> Callable[..., object]:
    def convert(*args: object, **kwargs: object) -> object:
        raise ConfigurationError("the Docling conversion service is not configured")

    return convert


async def main() -> None:
    settings = load_settings()
    configure_logging(settings.service_name, settings.log_level)
    activities = build_activities(settings)
    client = await Client.connect(
        settings.temporal.host,
        namespace=settings.temporal.namespace,
        data_converter=pydantic_data_converter,
    )
    worker = Worker(
        client,
        task_queue=settings.temporal.task_queue,
        workflows=[SupplierInvoiceWorkflow],
        activities=[
            activities.resolve_binding,
            activities.extract_document,
            activities.analyse_with_agent,
            activities.validate_rules,
            activities.build_payload,
            activities.request_approval,
            activities.load_approval,
            activities.normalise_invoice,
            activities.verify_draft_matches_approval,
            activities.create_draft,
            activities.submit_document,
            activities.verify_posting,
            activities.record_evidence,
            activities.record_posting_evidence,
        ],
    )
    log.info("worker started", extra={"task_queue": settings.temporal.task_queue})
    await worker.run()


if __name__ == "__main__":  # pragma: no cover - operational entry point
    asyncio.run(main())
