"""The authorization boundaries, exercised on the paths that actually run.

A policy object that is never consulted is not a control. Every test here drives the adapter or the
activity method that production calls, and asserts on the outbound requests the Site double received:
zero when the operation is not authorized, and the expected request when it is.
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal

import pytest
from temporalio.exceptions import ApplicationError

from finance_platform.config import Environment, Settings
from finance_platform.domain.finance_processes.ap_invoice import (
    APInvoiceRequest,
    DocumentReceipt,
    InvoiceLine,
)
from finance_platform.domain.idempotency import InMemoryIdempotencyStore
from finance_platform.integrations.erpnext.agency import (
    AgencyErpNext,
    AgencyRequestRefused,
    AgencySiteTransport,
)
from finance_platform.integrations.erpnext.client import ErpNextClient, ErpNextCompanyBinding
from finance_platform.integrations.frappe.client import UnsupportedOperation
from finance_platform.integrations.frappe_crm.client import (
    CRM_ORGANIZATION,
    CRM_REQUIRED_DOCTYPES,
    FrappeCrmClient,
)
from finance_platform.security.authorization import (
    AgencyAuthorizer,
    AgencyContext,
    CustomerAuthorizer,
    CustomerContext,
    DenyAllAuthorizer,
)
from finance_platform.security.context import (
    ActorContext,
    ActorKind,
    AuthorizationError,
    build_tool_scope,
)
from finance_platform.security.gateway import GatewayRequest, IntegrationGateway
from finance_platform.security.policy import OperationNotPermitted, authorize_operation
from finance_platform.storage import InMemoryObjectStore
from finance_platform.temporal.activities.ap_invoice import APInvoiceActivities
from tests.fakes import FakeErpNextSite, FakeEuron, FakeExtractor
from tests.frappe_fake import FakeFrappeSite
from tests.harness import (
    PREPARER_ASSERTION,
    REVIEWER_ASSERTION,
    agency_actor,
    posting_gateway,
    service,
)
from tests.slice_fixtures import DOCUMENT, registry, request

AGENCY_SITE = "https://agency.frappe.test"
AGENCY = "Agency Studio LLC"
READ = "erpnext.read_document"
DRAFT = "erpnext.create_draft"
GL = "erpnext.read_gl"
SUBMIT = "erpnext.submit_document"


# -- helpers -------------------------------------------------------------
def customer_scope(
    *,
    customer_id: str = "cust-a",
    site: str = "acme.frappe.test",
    legal_entity: str = "ATL",
    operations: tuple[str, ...] = (READ, DRAFT),
    registry_=None,
) -> tuple[IntegrationGateway, CustomerAuthorizer]:
    """A live scope for the client finance agent on one customer's Site."""
    from tests.harness import preparer_claims

    registry_ = registry_ or registry()
    claims = preparer_claims(
        customer_ids=(customer_id,), legal_entities=(legal_entity,)
    )
    actor = ActorContext(
        actor_id=claims.principal_id,
        kind=claims.kind,
        customer_ids=frozenset(claims.customer_ids),
        legal_entities=frozenset(claims.legal_entities),
    )
    gateway = IntegrationGateway(registry_)
    run_id = "run-tests"
    gateway.register_scope(
        build_tool_scope(
            actor,
            run_id=run_id,
            customer_id=customer_id,
            site=site,
            operations=operations,
        )
    )
    record = registry_.get(customer_id)
    authorizer = CustomerAuthorizer(
        CustomerContext(
            gateway=gateway,
            actor=actor,
            customer_id=customer_id,
            site=site,
            legal_entity=legal_entity,
            credential_ref=record.site.secret_path,
            run_id=run_id,
            site_base_url=record.site.base_url,
        )
    )
    return gateway, authorizer


def customer_erpnext(site: FakeErpNextSite, authorizer) -> ErpNextClient:
    company_binding = None
    if isinstance(authorizer, CustomerAuthorizer):
        company_binding = ErpNextCompanyBinding(
            customer_id=authorizer.customer_id,
            site=authorizer.site,
            site_base_url=authorizer.transport_base_url,
            secret_path=authorizer.credential_ref,
            legal_entity=authorizer.legal_entity,
            company=authorizer.company,
            currency=authorizer.company_currency,
        )
    return ErpNextClient(
        "https://erp.example.test",
        api_key="key",
        api_secret="secret",
        company_binding=company_binding,
        client=site.client(),
        sleep=lambda _s: None,
        authorizer=authorizer,
        idempotency=InMemoryIdempotencyStore(),
    )


def agency_transport(site: FakeFrappeSite, *, authorizer=None) -> AgencySiteTransport:
    return AgencySiteTransport(
        AGENCY_SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
        authorizer=authorizer,
    )


def agency_authorizer() -> AgencyAuthorizer:
    return AgencyAuthorizer(
        AgencyContext(actor=agency_actor(), site=AGENCY_SITE, company=AGENCY)
    )


def agency_site() -> FakeFrappeSite:
    site = FakeFrappeSite()
    for doctype in (*CRM_REQUIRED_DOCTYPES, "Customer", "Project", "Quotation"):
        site.rows.setdefault(doctype, [])
    return site


def crm(site: FakeFrappeSite) -> FrappeCrmClient:
    return FrappeCrmClient(
        AGENCY_SITE,
        api_key="integration-key",
        api_secret="integration-secret",
        client=site.client(),
        sleep=lambda _s: None,
        authorizer=agency_authorizer(),
        idempotency=InMemoryIdempotencyStore(),
    )


def activities(
    *,
    gateway=None,
    service_account=None,
    site: FakeErpNextSite | None = None,
) -> tuple[APInvoiceActivities, FakeErpNextSite]:
    site = site or FakeErpNextSite()
    store = InMemoryObjectStore()
    store.put("customers/cust-a/documents/x/inv.pdf", DOCUMENT, content_type="application/pdf")
    reg = registry()
    if gateway is None and service_account is None:
        gateway, service_account = posting_gateway(reg)
    acts = APInvoiceActivities(
        registry=reg,
        extractor=FakeExtractor(),
        euron_factory=lambda customer_id: (FakeEuron(), "client-finance-agent"),
        erpnext_factory=lambda binding: ErpNextClient(
            "https://erp.example.test",
            api_key="key",
            api_secret="secret",
            company_binding=ErpNextCompanyBinding.from_site_binding(binding),
            client=site.client(),
            sleep=lambda _s: None,
            idempotency=InMemoryIdempotencyStore(),
        ),
        approvals=service(),
        store=store,
        gateway=gateway,
        service_account=service_account,
    )
    return acts, site


def failure(call) -> ApplicationError:
    with pytest.raises(ApplicationError) as exc:
        call()
    return exc.value


# -- 1-3: the two boundaries are not interchangeable ---------------------
def test_a_customer_scope_cannot_perform_an_agency_crm_operation():
    _gateway, authorizer = customer_scope()
    for operation in ("crm.read_record", "crm.write_record", "agency_erpnext.create_draft"):
        with pytest.raises(AuthorizationError):
            authorizer.authorize(operation)


def test_an_agency_scope_cannot_reach_a_customer_site_operation():
    authorizer = agency_authorizer()
    for operation in (READ, DRAFT, GL, SUBMIT):
        with pytest.raises(OperationNotPermitted):
            authorizer.authorize(operation)


def test_one_customers_scope_cannot_reach_another_customers_site():
    gateway, authorizer = customer_scope(customer_id="cust-a", site="acme.frappe.test")
    record_b = registry().get("cust-a")
    with pytest.raises(AuthorizationError):
        CustomerAuthorizer(
            CustomerContext(
                gateway=gateway,
                actor=authorizer.context.actor,
                customer_id="cust-b",
                site="beta.frappe.test",
                legal_entity="ATL",
                credential_ref=record_b.site.secret_path,
                run_id="run-tests",
            )
        ).authorize(READ)


def test_a_scope_for_one_site_cannot_be_used_against_another_site():
    gateway, _authorizer = customer_scope(site="acme.frappe.test")
    actor = _authorizer.context.actor
    with pytest.raises(AuthorizationError):
        CustomerAuthorizer(
            CustomerContext(
                gateway=gateway,
                actor=actor,
                customer_id="cust-a",
                site="beta.frappe.test",
                legal_entity="ATL",
                credential_ref="customers/cust-a/erpnext",
                run_id="run-tests",
            )
        )


# -- 4-5: identity comes from the verifier, never from the payload -------
def test_a_request_without_an_assertion_is_refused_before_any_request():
    acts, site = activities()
    payload = __import__("tests.slice_fixtures", fromlist=["payload_for"]).payload_for(
        acts, request()
    )
    unauthenticated = request(prepared_by_assertion=None, prepared_by="human-approver")
    error = failure(lambda: acts.create_draft(unauthenticated, payload))
    assert error.type == "IdentityUnavailable"
    assert site.requests == []


def test_a_caller_supplied_actor_name_grants_nothing():
    acts, _site = activities()
    payload = __import__("tests.slice_fixtures", fromlist=["payload_for"]).payload_for(
        acts, request()
    )
    # The label claims a human approver; the authenticated principal is still the finance agent.
    spoofed = request(prepared_by="human-approver", prepared_by_assertion=PREPARER_ASSERTION)
    acts.create_draft(spoofed, payload)
    info = acts.request_approval(spoofed, payload, "wf-1")
    state = acts.approvals.get(info.approval_id)
    assert state.request.requested_by == "client-finance-agent"


def test_an_unknown_assertion_is_refused():
    acts, site = activities()
    payload = __import__("tests.slice_fixtures", fromlist=["payload_for"]).payload_for(
        acts, request()
    )
    error = failure(
        lambda: acts.create_draft(
            request(prepared_by_assertion="forged:someone-else"), payload
        )
    )
    assert error.type == "AuthenticationRejected"
    assert site.requests == []


def test_an_agent_cannot_approve_or_post_on_behalf_of_a_human():
    from tests.harness import preparer_claims, reviewer_claims

    for claims in (preparer_claims(), reviewer_claims()):
        actor = ActorContext(
            actor_id=claims.principal_id,
            kind=claims.kind,
            customer_ids=frozenset(claims.customer_ids),
            legal_entities=frozenset(claims.legal_entities),
        )
        with pytest.raises(AuthorizationError):
            authorize_operation(
                actor, "approval.record_decision", customer_id="cust-a", legal_entity="ATL"
            )
        with pytest.raises(AuthorizationError):
            authorize_operation(actor, SUBMIT, customer_id="cust-a", legal_entity="ATL")


# -- 6, 8: missing dependencies and unauthorized operations send nothing --
def test_activities_without_a_gateway_refuse_before_any_request():
    acts, site = activities(gateway=None, service_account=None)
    acts.gateway = None
    payload = __import__("tests.slice_fixtures", fromlist=["payload_for"]).payload_for(
        acts, request()
    )
    error = failure(lambda: acts.create_draft(request(), payload))
    assert error.type == "ScopeViolation"
    assert site.requests == []


def test_an_unauthorized_customer_read_and_draft_issue_zero_requests():
    site = FakeErpNextSite()
    denied = customer_erpnext(site, DenyAllAuthorizer())
    with pytest.raises(AuthorizationError):
        denied.get_document("Purchase Invoice", "PI-1")
    with pytest.raises(AuthorizationError):
        denied.ensure_draft(
            "Purchase Invoice", {"supplier": "SUP-1"}, match_filters=[], idempotency_key="k"
        )
    with pytest.raises(AuthorizationError):
        denied.gl_entries("PI-1", company="Acme Trading LLC")
    assert site.requests == []


def test_an_unauthorized_gl_readback_issues_zero_requests():
    """The reviewer's scope covers reads and GL; without REVIEW_EVIDENCE the GL read is refused."""
    from tests.harness import preparer_claims

    site = FakeErpNextSite()
    claims = preparer_claims()
    actor = ActorContext(
        actor_id=claims.principal_id,
        kind=claims.kind,
        customer_ids=frozenset(claims.customer_ids),
        legal_entities=frozenset(claims.legal_entities),
    )
    reg = registry()
    gateway = IntegrationGateway(reg)
    gateway.register_scope(
        build_tool_scope(
            actor,
            run_id="run-gl",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(READ,),
        )
    )
    authorizer = CustomerAuthorizer(
        CustomerContext(
            gateway=gateway,
            actor=actor,
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            credential_ref=reg.get("cust-a").site.secret_path,
            run_id="run-gl",
            site_base_url=reg.get("cust-a").site.base_url,
        )
    )
    client = customer_erpnext(site, authorizer)
    with pytest.raises(AuthorizationError):
        client.gl_entries("PI-1", company="Acme Trading LLC")
    assert site.requests == []


def test_unauthorized_agency_operations_issue_zero_requests():
    site = agency_site()
    unbound = AgencyErpNext(
        agency_transport(site),
        company=AGENCY,
        site=AGENCY_SITE,
        idempotency=InMemoryIdempotencyStore(),
    )
    with pytest.raises(AuthorizationError):
        unbound.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert site.requests == []

    denied_crm = FrappeCrmClient(
        AGENCY_SITE,
        api_key="k",
        api_secret="s",
        client=site.client(),
        sleep=lambda _s: None,
        idempotency=InMemoryIdempotencyStore(),
    )
    with pytest.raises(AuthorizationError):
        denied_crm.ensure_organization("Acme Trading LLC")
    assert site.requests == []


# -- 11: authorized operations still work --------------------------------
def test_an_authorized_draft_is_created_through_the_gateway():
    acts, site = activities()
    payload = __import__("tests.slice_fixtures", fromlist=["payload_for"]).payload_for(
        acts, request()
    )
    draft = acts.create_draft(request(), payload)
    assert draft.created is True
    assert any(method == "POST" for method, _path in site.requests)


def test_an_authorized_agency_write_reaches_the_agency_site():
    site = agency_site()
    adapter = AgencyErpNext(
        agency_transport(site, authorizer=agency_authorizer()),
        company=AGENCY,
        site=AGENCY_SITE,
        authorizer=agency_authorizer(),
        idempotency=InMemoryIdempotencyStore(),
    )
    record = adapter.ensure_customer("Acme Trading LLC", crm_organization="CRM-ORG-0001")
    assert record.created is True
    assert site.created("Customer")


def test_the_reviewer_principal_can_read_gl_and_the_preparer_cannot():
    site = FakeErpNextSite()
    from tests.harness import reviewer_claims

    claims = reviewer_claims()
    actor = ActorContext(
        actor_id=claims.principal_id,
        kind=claims.kind,
        customer_ids=frozenset(claims.customer_ids),
        legal_entities=frozenset(claims.legal_entities),
    )
    reg = registry()
    gateway = IntegrationGateway(reg)
    gateway.register_scope(
        build_tool_scope(
            actor,
            run_id="run-review",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(READ, GL),
        )
    )
    authorizer = CustomerAuthorizer(
        CustomerContext(
            gateway=gateway,
            actor=actor,
            customer_id="cust-a",
            site="acme.frappe.test",
            legal_entity="ATL",
            credential_ref=reg.get("cust-a").site.secret_path,
            run_id="run-review",
            site_base_url=reg.get("cust-a").site.base_url,
        )
    )
    client = customer_erpnext(site, authorizer)
    assert client.gl_entries("PI-1", company="Acme Trading LLC") == []


# -- 12: the worker cannot compose a container that skips the controls ---
def test_the_worker_refuses_to_build_activities_without_its_security_dependencies():
    from finance_platform.config import ConfigurationError
    from finance_platform.temporal.worker import build_activities

    with pytest.raises(ConfigurationError):
        build_activities(Settings(environment=Environment.LOCAL))


def test_the_worker_composes_a_gateway_and_a_service_account():
    from finance_platform.temporal.worker import build_activities

    settings = Settings(
        environment=Environment.LOCAL,
        idempotency_db_path="/tmp/finplat-worker-test.db",
        euron={"base_url": "https://euron.test", "api_key": "k", "project_id": "p"},  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "t"},  # type: ignore[arg-type]
        temporal={"host": "temporal.internal:7233"},  # type: ignore[arg-type]
    )
    acts = build_activities(settings)
    assert acts.gateway is not None
    # The bindings are re-read at call time rather than frozen at construction, and the resolved
    # actor is a service account that may submit and may never approve.
    assert acts.service_account_resolver is not None
    actor = acts.service_account_resolver()
    assert actor.kind is ActorKind.SERVICE_ACCOUNT
    from finance_platform.security.context import Permission

    assert not actor.can(Permission.APPROVE_TRANSACTION)
    assert actor.can(Permission.SUBMIT_TO_ERPNEXT)


def test_worker_customer_factory_copies_the_registry_binding_to_the_client(monkeypatch):
    from pydantic import SecretStr
    from finance_platform.integrations.erpnext.client import ErpNextCompanyBinding
    from finance_platform.integrations.erpnext.credentials import CustomerCredentials
    from finance_platform.temporal.worker import build_activities

    reg = registry()

    def credentials_for_customer(
        registry_, reader, customer_id, *, require_https=True, agency_base_url=None
    ):
        record = registry_.get(customer_id)
        return CustomerCredentials(
            customer_id=customer_id,
            site_name=record.site.site_name,
            base_url=record.site.base_url,
            secret_path=record.site.secret_path,
            api_key=SecretStr("customer-key"),
            api_secret=SecretStr("customer-secret"),
        )

    monkeypatch.setattr(
        "finance_platform.temporal.worker.resolve_customer_credentials",
        credentials_for_customer,
    )
    settings = Settings(
        environment=Environment.LOCAL,
        idempotency_db_path="/tmp/finplat-worker-company-binding.db",
        euron={"base_url": "https://euron.test", "api_key": "k", "project_id": "p"},  # type: ignore[arg-type]
        openbao={"base_url": "https://bao.test", "token": "t"},  # type: ignore[arg-type]
        temporal={"host": "temporal.internal:7233"},  # type: ignore[arg-type]
    )
    acts = build_activities(
        settings, registry=reg, idempotency=InMemoryIdempotencyStore(),
        gateway=IntegrationGateway(reg),
    )
    site_binding = acts._binding(request())
    client = acts.erpnext_factory(site_binding)
    assert client.company_binding == ErpNextCompanyBinding.from_site_binding(site_binding)
    assert client.company_binding is not None
    assert client.company_binding.customer_id == "cust-a"
    assert client.company_binding.site == "acme.frappe.test"
    assert client.company_binding.site_base_url == "https://erp.example.test"
    assert client.company_binding.secret_path == "customers/cust-a/erpnext"
    assert client.company_binding.legal_entity == "ATL"
    assert client.company_binding.company == "Acme Trading LLC"
    assert client.company_binding.currency == "USD"



# -- 7: no public raw-client escape from the draft-only adapter ----------
def test_the_agency_adapter_exposes_no_raw_client_and_no_submit_path():
    site = agency_site()
    transport = agency_transport(site, authorizer=agency_authorizer())
    adapter = AgencyErpNext(
        transport,
        company=AGENCY,
        site=AGENCY_SITE,
        authorizer=agency_authorizer(),
        idempotency=InMemoryIdempotencyStore(),
    )
    assert not hasattr(adapter, "client")
    assert not hasattr(adapter, "_client")
    assert not hasattr(adapter, "submit_document")
    # The transport itself no longer offers a submit method, which is the stronger form of the same
    # rule: submission is absent rather than refused.
    assert not hasattr(transport, "submit_document")
    assert not hasattr(transport, "request")
    with pytest.raises(AttributeError):
        transport.submit_document("Sales Invoice", "SINV-0001")  # type: ignore[attr-defined]
    assert site.requests == []


def test_the_crm_client_has_no_submit_path_either():
    site = agency_site()
    with pytest.raises(UnsupportedOperation):
        crm(site).submit_document("CRM Deal", "CRM-DEAL-0001")
    assert site.requests == []


def test_an_agency_transport_bound_to_a_customer_boundary_is_refused():
    site = agency_site()
    _gateway, customer_authorizer = customer_scope()
    with pytest.raises(AgencyRequestRefused):
        AgencyErpNext(
            agency_transport(site, authorizer=customer_authorizer),
            company=AGENCY,
            site=AGENCY_SITE,
            authorizer=customer_authorizer,
            idempotency=InMemoryIdempotencyStore(),
        )
