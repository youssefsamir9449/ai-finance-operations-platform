"""Worker entry point.

Not run in the bootstrap: no Temporal cluster is connected. The module exists so the composition of
settings → adapters → activities is written down and testable, and so the worker can be started with
one command once a cluster exists.

The composition is also where the security dependencies are decided, which is why it is strict: an
activity container is never built without an integration gateway, a service account, a durable
idempotency store and a per-customer credential resolver. If one of those is missing the worker
refuses to start, rather than starting with a container whose privileged activities would fail open.
"""

from __future__ import annotations

import asyncio
from typing import Any

from finance_platform.domain.finance_processes.ap_invoice import ExtractedDocument

from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker

from finance_platform.config import (
    ConfigurationError,
    Environment,
    IntegrationState,
    Settings,
    load_settings,
)
from finance_platform.domain.approvals import (
    ApprovalService,
    ApprovalStore,
    InMemoryApprovalStore,
)
from finance_platform.domain.idempotency import IdempotencyStore
from finance_platform.domain.integration_mappings import ClientRegistry, InMemoryClientRegistry
from finance_platform.integrations.base import RetryPolicy
from finance_platform.integrations.erpnext.client import ErpNextClient, ErpNextCompanyBinding
from finance_platform.integrations.erpnext.credentials import (
    assert_not_the_agency_credential,
    resolve_customer_credentials,
)
from finance_platform.integrations.euron.client import EuronClient
from finance_platform.integrations.openbao.client import OpenBaoClient
from finance_platform.logging import configure_logging, get_logger
from finance_platform.security.context import ActorContext, ActorKind
from finance_platform.security.gateway import IntegrationGateway
from finance_platform.storage import ObjectStore
from finance_platform.storage.sql_approvals import SqlApprovalStore
from finance_platform.storage.sql_idempotency import SqlIdempotencyStore
from finance_platform.storage.sql_registry import SqlClientRegistry
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities, Extractor
from finance_platform.temporal.workflows.ap_invoice import SupplierInvoiceWorkflow

log = get_logger("finance_platform.worker")

SERVICE_ACCOUNT_ID = "finance-platform-service-account"


class UnconfiguredStore(ObjectStore):
    """Fails loudly: object storage must be configured before a worker runs."""

    def put(self, key: str, data: bytes, *, content_type: str):  # type: ignore[override]
        raise ConfigurationError("object storage is not configured")

    def get(self, key: str) -> bytes:  # type: ignore[override]
        raise ConfigurationError("object storage is not configured")

    def exists(self, key: str) -> bool:  # type: ignore[override]
        raise ConfigurationError("object storage is not configured")


def idempotency_store(settings: Settings) -> IdempotencyStore:
    """The durable record every external write is claimed in.

    There is no in-memory fallback: a process-local dictionary is not idempotency, and a worker that
    silently used one would produce duplicate remote documents on the first restart.
    """
    path = settings.idempotency_db_path
    if not path:
        raise ConfigurationError(
            "no durable idempotency store is configured (FINPLAT_IDEMPOTENCY_DB_PATH); external "
            "writes are refused rather than performed without a record"
        )
    return SqlIdempotencyStore(path)


def customer_registry(settings: Settings) -> ClientRegistry:
    """The customer bindings this deployment reads, or a refusal.

    Staging and Production read them from the durable registry: an in-memory map there would be empty
    after a restart, different in every process, and blind to a customer provisioned while the worker
    runs. Local and CI use the in-memory registry, which says in its own name that it is a
    development convenience.
    """
    path = settings.registry_db_path
    if path:
        return SqlClientRegistry(path)
    if settings.environment in (Environment.LOCAL, Environment.CI):
        return InMemoryClientRegistry()
    raise ConfigurationError(
        "no durable customer registry is configured (FINPLAT_REGISTRY_DB_PATH): this deployment "
        "would run with no customer bindings and a service account that could authorize nothing"
    )


def service_account_for(registry: ClientRegistry) -> ActorContext:
    """The identity privileged activities execute as.

    It holds the submit permission and the customer bindings the registry knows about, and nothing
    else: it never prepares, never approves and never reviews.
    """
    customer_ids: set[str] = set()
    legal_entities: set[str] = set()
    for customer_id in getattr(registry, "customers", lambda: ())():
        record = registry.get(customer_id)
        customer_ids.add(customer_id)
        legal_entities.update(entity.code for entity in record.site.legal_entities)
    return ActorContext(
        actor_id=SERVICE_ACCOUNT_ID,
        kind=ActorKind.SERVICE_ACCOUNT,
        customer_ids=frozenset(customer_ids),
        legal_entities=frozenset(legal_entities),
    )


def build_activities(
    settings: Settings,
    *,
    registry: ClientRegistry | None = None,
    store: ObjectStore | None = None,
    extractor: Extractor | None = None,
    idempotency: IdempotencyStore | None = None,
    gateway: IntegrationGateway | None = None,
    service_account: ActorContext | None = None,
) -> APInvoiceActivities:
    """Compose the activity container from settings.

    Per-customer ERPNext credentials are resolved from that customer's own OpenBao reference at call
    time; the factory below is the single place a Site client is created, which is what keeps one
    customer's writes out of another's Site.
    """
    if settings.euron.state() is not IntegrationState.CONFIGURED:
        raise ConfigurationError("euron is not configured")
    if settings.openbao.state() is not IntegrationState.CONFIGURED:
        raise ConfigurationError("openbao is not configured")
    if settings.temporal.state() is not IntegrationState.CONFIGURED:
        raise ConfigurationError(
            "temporal is not configured: the worker has no process engine to serve"
        )

    if registry is None:
        registry = customer_registry(settings)

    openbao = OpenBaoClient(
        settings.openbao.base_url or "",
        token=settings.openbao.token or "",
        kv_mount=settings.openbao.kv_mount,
        timeout=settings.openbao.timeout_seconds,
    )
    idempotency = idempotency or idempotency_store(settings)

    # The Agency Site's own credential is the separation boundary for every customer Site.
    # In Staging and Production this guard is mandatory: configuration without an Agency pair or
    # designated identity is not enough to start a worker that resolves customer credentials.
    _agency_section = settings.agency_frappe
    deployed = settings.environment in (Environment.STAGING, Environment.PRODUCTION)
    agency_policy_error = _agency_section.credential_source_error(deployed=deployed)
    if deployed and agency_policy_error:
        raise ConfigurationError(agency_policy_error)
    if deployed and not (_agency_section.integration_user or "").strip():
        raise ConfigurationError(
            "the deployed Agency connection requires its designated integration_user so the "
            "authenticated Site identity can be verified independently"
        )
    if deployed and _agency_section.state() is not IntegrationState.CONFIGURED:
        raise ConfigurationError(
            "the deployed Agency connection requires a configured base URL and Company"
        )
    if deployed and (_agency_section.secret_path or "").strip() and (
        settings.openbao.state() is not IntegrationState.CONFIGURED
    ):
        raise ConfigurationError(
            "the Agency OpenBao secret path is configured but the platform OpenBao connection "
            "is not configured"
        )

    _agency_has_direct = bool(
        (_agency_section.api_key and _agency_section.api_key.get_secret_value().strip())
        or (_agency_section.api_secret and _agency_section.api_secret.get_secret_value().strip())
    )
    if not (_agency_section.secret_path or "").strip() and not _agency_has_direct:
        if deployed:
            # Defensive duplicate of the policy gate above: never allow agency_pair=None to
            # silently disable the key-separation check in a deployed process.
            raise ConfigurationError(
                "the deployed worker cannot skip the Agency/customer credential separation check"
            )
        agency_pair = None
    else:
        from finance_platform.integrations.erpnext.agency_connection import (
            AgencyConnectionSpecError,
            resolve_agency_credentials,
        )

        try:
            agency_pair = resolve_agency_credentials(
                secret_path=_agency_section.secret_path,
                api_key=_agency_section.api_key,
                api_secret=_agency_section.api_secret,
                reader=openbao,
            )
        except AgencyConnectionSpecError as exc:
            # An ambiguous or partial Agency credential is a configuration problem in the
            # worker's own error vocabulary, never an unchecked continuation.
            raise ConfigurationError(exc.message) from exc
    if deployed and agency_pair is None:
        raise ConfigurationError(
            "the deployed worker did not resolve the Agency credential required for separation"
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

    def erpnext_for(binding: Any) -> ErpNextClient:
        """One customer's Site client, with that customer's own credential.

        The credential comes from the binding's OpenBao path, never from a global setting and never
        from the agency's section. The client is left unbound to an authorizer: the activity that
        uses it binds the authenticated principal's scope for that call.
        """
        credentials = resolve_customer_credentials(
            registry,
            openbao,
            binding.customer_id,
            require_https=settings.environment not in (Environment.LOCAL, Environment.CI),
            agency_base_url=settings.agency_frappe.base_url,
        )
        assert_not_the_agency_credential(
            credentials, agency_api_key=agency_pair.api_key if agency_pair else None
        )
        if credentials.base_url.rstrip("/") != binding.site_base_url.rstrip("/"):
            raise ConfigurationError(
                f"the credential for customer {binding.customer_id} belongs to "
                f"{credentials.site_name}, not to the Site the binding names"
            )
        return ErpNextClient(
            credentials.base_url,
            api_key=credentials.api_key,
            api_secret=credentials.api_secret,
            api_version=settings.frappe_client.api_version,
            timeout=settings.frappe_client.timeout_seconds,
            company_binding=ErpNextCompanyBinding.from_site_binding(binding),
            idempotency=idempotency,
        )

    gateway = gateway or IntegrationGateway(registry)
    return APInvoiceActivities(
        registry=registry,
        extractor=extractor or _unconfigured_extractor(),
        euron_factory=euron_for,
        erpnext_factory=erpnext_for,
        approvals=build_approval_service(settings),
        store=store or UnconfiguredStore(),
        gateway=gateway,
        service_account=service_account,
        # Without an explicit actor, the bindings are re-read from the registry on every privileged
        # call, so a newly provisioned customer becomes available and a removed one stops being
        # authorized without a restart.
        service_account_resolver=(
            None if service_account is not None else lambda: service_account_for(registry)
        ),
    )


def approval_store(settings: Settings) -> ApprovalStore:
    """The durable approval store this deployment writes to, or a refusal.

    An approval is the authorization for money leaving an account. A store that loses it on restart
    cannot authorize a payment twice, but it can lose the record of the one that happened, so a
    deployment that can post must have a durable store. Local development and CI use the in-memory
    store, which says in its own name that it is not durable.
    """
    path = settings.approvals_db_path
    if not path:
        if settings.environment in (Environment.LOCAL, Environment.CI):
            return InMemoryApprovalStore()
        raise ConfigurationError(
            "no durable approval store is configured (FINPLAT_APPROVALS_DB_PATH); an approval "
            "cannot be recorded and a submission cannot be authorized"
        )
    return SqlApprovalStore(path)


def build_approval_service(settings: Settings | None = None) -> ApprovalService:
    """Approval persistence and identity for a deployed worker.

    The store is the durable one when the deployment is configured with one, and a deployment
    outside local development without one refuses to compose at all (`approval_store`). Identity is
    the other half: there is no identity provider configured here, so the default verifier refuses
    every assertion, and a submission cannot be authorized. That refusal is the correct state until
    a provider is configured; `security/oidc.py` is the verifier a deployment composes when it has
    one, and it refuses to construct without an issuer, an audience and trusted keys.

    The same gap is why no posting scope is registered here: a posting scope is minted from a
    recorded human approval, and the surface that records one is not implemented yet. Until it is,
    `submit_document` refuses every posting, which is the honest state of this deployment.
    """
    if settings is None:
        settings = load_settings()
    return ApprovalService(store=approval_store(settings))


class _UnconfiguredExtractor:
    def convert(self, data: bytes, *, filename: str) -> ExtractedDocument:
        raise ConfigurationError("the Docling conversion service is not configured")


def _unconfigured_extractor() -> Extractor:
    return _UnconfiguredExtractor()


async def main() -> None:
    settings = load_settings()
    configure_logging(settings.service_name, settings.log_level)
    activities = build_activities(settings)
    client = await Client.connect(
        settings.temporal.host or "",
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
