"""The gateway is the enforcement point for a scoped agent call."""

import pytest

from finance_platform.domain.integration_mappings import (
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    InMemoryClientRegistry,
    LegalEntity,
)
from finance_platform.security.context import (
    ActorContext,
    ActorKind,
    CrossCustomerAccess,
    Permission,
    build_tool_scope,
)
from finance_platform.security.policy import OperationNotPermitted
from finance_platform.security.gateway import (
    GatewayRequest,
    IntegrationGateway,
    ScopeViolation,
)


def registry() -> InMemoryClientRegistry:
    def record(customer: str, site: str, secret: str, entity: str, project: str) -> CustomerRecord:
        return CustomerRecord(
            customer_id=customer,
            fuorix_client_id=f"fuorix-{customer}",
            site=ErpNextSiteBinding(
                site_name=site,
                base_url=f"https://{site}",
                secret_path=secret,
                legal_entities=(LegalEntity(entity, f"{entity} Ltd", "AE", "USD"),),
                company_currency="USD",
            ),
            euron=EuronBinding(project_id=project, agent_ids=(f"agent-{customer}",)),
        )

    return InMemoryClientRegistry(
        (
            record("cust-a", "acme.frappe.test", "customers/cust-a/erpnext", "ATL", "proj-a"),
            record("cust-b", "beta.frappe.test", "customers/cust-b/erpnext", "BTL", "proj-b"),
        )
    )


def agent(customer: str = "cust-a", entity: str = "ATL") -> ActorContext:
    return ActorContext(
        actor_id="client-finance-agent",
        kind=ActorKind.CLIENT_FINANCE_AGENT,
        customer_ids=frozenset({customer}),
        legal_entities=frozenset({entity}),
    )


def gateway_with_scope(actor: ActorContext, **scope_kw) -> IntegrationGateway:
    gw = IntegrationGateway(registry())
    scope = build_tool_scope(
        actor,
        run_id="run-a",
        customer_id=scope_kw.get("customer_id", "cust-a"),
        site=scope_kw.get("site", "acme.frappe.test"),
        operations=scope_kw.get("operations", ("erpnext.read_document", "fuorix.read_client")),
    )
    gw.register_scope(scope)
    return gw


def request(**kw) -> GatewayRequest:
    base = dict(
        actor=agent(),
        customer_id="cust-a",
        legal_entity="ATL",
        site="acme.frappe.test",
        run_id="run-a",
        operation="erpnext.read_document",
        credential_ref="customers/cust-a/erpnext",
    )
    base.update(kw)
    return GatewayRequest(**base)


def test_a_scoped_call_is_allowed():
    gw = gateway_with_scope(agent())
    assert gw.authorize(request()).customer_id == "cust-a"


def test_an_operation_outside_the_scope_is_denied():
    gw = gateway_with_scope(agent())
    with pytest.raises(ScopeViolation):
        gw.authorize(request(operation="erpnext.create_draft"))


def test_a_scope_cannot_be_widened_by_the_caller():
    gw = gateway_with_scope(agent())
    with pytest.raises(ScopeViolation):
        gw.authorize(request(operation="erpnext.create_draft", run_id="run-a"))
    # a client agent cannot mint a submission scope at all, and cannot mint one for another customer
    with pytest.raises(OperationNotPermitted):
        build_tool_scope(
            agent(), run_id="run-z", customer_id="cust-a", site="acme.frappe.test",
            operations=("erpnext.submit_document",),
        )
    with pytest.raises(CrossCustomerAccess):
        build_tool_scope(
            agent(), run_id="run-z", customer_id="cust-b", site="beta.frappe.test",
            operations=("erpnext.read_document",),
        )


def test_customer_b_credentials_cannot_be_used_by_customer_a():
    gw = gateway_with_scope(agent())
    with pytest.raises(ScopeViolation):
        gw.authorize(request(site="beta.frappe.test"))
    with pytest.raises(ScopeViolation):
        gw.authorize(request(credential_ref="customers/cust-b/erpnext"))


def test_an_unassigned_legal_entity_is_denied():
    gw = gateway_with_scope(agent())
    with pytest.raises(ScopeViolation):
        gw.authorize(request(legal_entity="BTL"))


def test_a_revoked_scope_cannot_be_used():
    gw = gateway_with_scope(agent())
    gw.revoke_scope("run-a")
    with pytest.raises(ScopeViolation):
        gw.authorize(request())


def test_a_scope_belongs_to_one_actor():
    gw = gateway_with_scope(agent())
    other = ActorContext(
        actor_id="another-agent",
        kind=ActorKind.CLIENT_FINANCE_AGENT,
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
    )
    with pytest.raises(ScopeViolation):
        gw.authorize(request(actor=other))
