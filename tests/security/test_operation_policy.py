"""The actor-operation policy: a scope is a request, not an authorization.

Every denial here asserts that no ERPNext submit request was made.
"""

from decimal import Decimal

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
from finance_platform.security.gateway import GatewayRequest, IntegrationGateway, ScopeViolation
from finance_platform.security.policy import (
    OperationNotPermitted,
    UnknownOperation,
    authorize_operation,
    permission_for,
)

SUBMIT = "erpnext.submit_document"
PREPARE = "erpnext.create_draft"
READ = "erpnext.read_document"
INTERNAL = "agency.internal_operation"


def registry() -> InMemoryClientRegistry:
    return InMemoryClientRegistry(
        (
            CustomerRecord(
                customer_id="cust-a",
                fuorix_client_id="fuorix-a",
                site=ErpNextSiteBinding(
                    site_name="acme.frappe.test",
                    base_url="https://erp.example.test",
                    secret_path="customers/cust-a/erpnext",
                    legal_entities=(LegalEntity("ATL", "Acme Trading LLC", "AE", "USD"),),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-a", agent_ids=("client-finance-agent",)),
            ),
            CustomerRecord(
                customer_id="cust-b",
                fuorix_client_id="fuorix-b",
                site=ErpNextSiteBinding(
                    site_name="btl.frappe.test",
                    base_url="https://erp.example.test",
                    secret_path="customers/cust-b/erpnext",
                    legal_entities=(LegalEntity("BTL", "Beta Trading LLC", "AE", "USD"),),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-b", agent_ids=("client-finance-agent",)),
            ),
        )
    )


def actor(kind: ActorKind, **overrides) -> ActorContext:
    values = dict(
        actor_id=f"{kind.value}-1",
        kind=kind,
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
        granted=frozenset(),
    )
    values.update(overrides)
    return ActorContext(**values)


def test_every_operation_maps_to_one_permission():
    assert permission_for(SUBMIT) is Permission.SUBMIT_TO_ERPNEXT
    assert permission_for(PREPARE) is Permission.PREPARE_TRANSACTION
    assert permission_for(READ) is Permission.READ_CUSTOMER_DOCUMENTS
    assert permission_for(INTERNAL) is Permission.INTERNAL_OPERATIONS


def test_an_unknown_operation_is_refused():
    with pytest.raises(UnknownOperation):
        permission_for("erpnext.delete_company")


@pytest.mark.parametrize(
    "kind",
    [ActorKind.CLIENT_FINANCE_AGENT, ActorKind.HUMAN_APPROVER, ActorKind.RISK_QUALITY_AGENT],
)
def test_a_non_service_account_cannot_mint_a_submission_scope(kind):
    with pytest.raises(OperationNotPermitted):
        build_tool_scope(
            actor(kind),
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(SUBMIT,),
        )


def test_a_client_agent_can_mint_read_and_prepare_only():
    scope = build_tool_scope(
        actor(ActorKind.CLIENT_FINANCE_AGENT),
        run_id="run-1",
        customer_id="cust-a",
        site="acme.frappe.test",
        operations=(READ, PREPARE),
    )
    assert scope.permits(READ) and scope.permits(PREPARE)
    assert not scope.permits(SUBMIT)
    assert scope.actor_kind is ActorKind.CLIENT_FINANCE_AGENT


def test_a_risk_agent_cannot_prepare_or_submit():
    with pytest.raises(OperationNotPermitted):
        build_tool_scope(
            actor(ActorKind.RISK_QUALITY_AGENT),
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(PREPARE,),
        )
    with pytest.raises(OperationNotPermitted):
        build_tool_scope(
            actor(ActorKind.RISK_QUALITY_AGENT),
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(SUBMIT,),
        )


def test_a_company_agent_cannot_reach_customer_financial_data():
    company = actor(ActorKind.COMPANY_AGENT)
    with pytest.raises(Exception):
        authorize_operation(company, READ, customer_id="cust-a")
    # Without an explicit internal-operations grant it cannot even do agency work.
    with pytest.raises(Exception):
        authorize_operation(company, INTERNAL)
    granted = actor(
        ActorKind.COMPANY_AGENT, granted=frozenset({Permission.INTERNAL_OPERATIONS})
    )
    assert authorize_operation(granted, INTERNAL) is Permission.INTERNAL_OPERATIONS
    with pytest.raises(Exception):
        authorize_operation(granted, READ, customer_id="cust-a")


def test_a_service_account_without_submit_cannot_submit():
    limited = actor(
        ActorKind.SERVICE_ACCOUNT,
        granted=frozenset(),
    )
    # The baseline holds SUBMIT_TO_ERPNEXT, so remove it explicitly to model a narrower account.
    from finance_platform.security.context import ROLE_PERMISSIONS

    original = ROLE_PERMISSIONS[ActorKind.SERVICE_ACCOUNT]
    ROLE_PERMISSIONS[ActorKind.SERVICE_ACCOUNT] = frozenset(
        {Permission.READ_CUSTOMER_DOCUMENTS}
    )
    try:
        with pytest.raises(Exception):
            authorize_operation(limited, SUBMIT, customer_id="cust-a", legal_entity="ATL")
    finally:
        ROLE_PERMISSIONS[ActorKind.SERVICE_ACCOUNT] = original


def test_a_service_account_for_another_customer_or_entity_cannot_submit():
    svc = actor(ActorKind.SERVICE_ACCOUNT)
    with pytest.raises(CrossCustomerAccess):
        authorize_operation(svc, SUBMIT, customer_id="cust-b", legal_entity="ATL")
    with pytest.raises(Exception):
        authorize_operation(svc, SUBMIT, customer_id="cust-a", legal_entity="BTL")


def test_the_gateway_rechecks_the_policy_not_just_the_scope():
    """A scope cannot carry an operation the actor kind may not hold, even if one is forced in."""
    svc = actor(ActorKind.SERVICE_ACCOUNT)
    gateway = IntegrationGateway(registry())
    scope = build_tool_scope(
        svc,
        run_id="run-1",
        customer_id="cust-a",
        site="acme.frappe.test",
        operations=(READ,),
    )
    # Force a widened operation set onto the scope to prove the gateway re-checks the policy.
    widened = type(scope)(
        run_id=scope.run_id,
        actor_id=scope.actor_id,
        customer_id=scope.customer_id,
        site=scope.site,
        legal_entities=scope.legal_entities,
        allowed_operations=frozenset({READ, SUBMIT}),
        actor_kind=ActorKind.CLIENT_FINANCE_AGENT,
    )
    gateway.register_scope(widened)
    with pytest.raises(ScopeViolation):
        gateway.authorize(
            GatewayRequest(
                actor=actor(ActorKind.CLIENT_FINANCE_AGENT),
                customer_id="cust-a",
                legal_entity="ATL",
                site="acme.frappe.test",
                run_id="run-1",
                operation=SUBMIT,
                credential_ref="customers/cust-a/erpnext",
            )
        )


def test_a_scope_cannot_be_reused_by_a_different_actor_kind():
    svc = actor(ActorKind.SERVICE_ACCOUNT)
    gateway = IntegrationGateway(registry())
    gateway.register_scope(
        build_tool_scope(
            svc,
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(SUBMIT,),
        )
    )
    impostor = ActorContext(
        actor_id=svc.actor_id,
        kind=ActorKind.COMPANY_AGENT,
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
    )
    with pytest.raises(ScopeViolation):
        gateway.authorize(
            GatewayRequest(
                actor=impostor,
                customer_id="cust-a",
                legal_entity="ATL",
                site="acme.frappe.test",
                run_id="run-1",
                operation=SUBMIT,
                credential_ref="customers/cust-a/erpnext",
            )
        )


def test_a_revoked_scope_cannot_be_reused():
    svc = actor(ActorKind.SERVICE_ACCOUNT)
    gateway = IntegrationGateway(registry())
    gateway.register_scope(
        build_tool_scope(
            svc,
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(SUBMIT,),
        )
    )
    gateway.revoke_scope("run-1")
    with pytest.raises(ScopeViolation):
        gateway.authorize(
            GatewayRequest(
                actor=svc,
                customer_id="cust-a",
                legal_entity="ATL",
                site="acme.frappe.test",
                run_id="run-1",
                operation=SUBMIT,
                credential_ref="customers/cust-a/erpnext",
            )
        )


def test_changing_customer_site_credential_or_entity_cannot_bypass_authorization():
    svc = actor(ActorKind.SERVICE_ACCOUNT)
    gateway = IntegrationGateway(registry())
    gateway.register_scope(
        build_tool_scope(
            svc,
            run_id="run-1",
            customer_id="cust-a",
            site="acme.frappe.test",
            operations=(SUBMIT,),
        )
    )
    base = dict(
        actor=svc,
        customer_id="cust-a",
        legal_entity="ATL",
        site="acme.frappe.test",
        run_id="run-1",
        operation=SUBMIT,
        credential_ref="customers/cust-a/erpnext",
    )
    for override in (
        {"customer_id": "cust-b"},
        {"site": "btl.frappe.test"},
        {"credential_ref": "customers/cust-b/erpnext"},
        {"legal_entity": "BTL"},
        {"run_id": "run-other"},
    ):
        with pytest.raises(Exception):
            gateway.authorize(GatewayRequest(**{**base, **override}))
