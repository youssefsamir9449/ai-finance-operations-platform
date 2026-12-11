import pytest

from finance_platform.domain.integration_mappings import (
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    InMemoryClientRegistry,
    LegalEntity,
    UnknownCustomer,
    UnknownLegalEntity,
    resolve_site,
)
from finance_platform.security.context import (
    ActorContext,
    ActorKind,
    AuthorizationError,
    CrossCustomerAccess,
    Permission,
    authorize,
    build_tool_scope,
)


def registry() -> InMemoryClientRegistry:
    return InMemoryClientRegistry(
        (
            CustomerRecord(
                customer_id="cust-a",
                fuorix_client_id="fuorix-a",
                site=ErpNextSiteBinding(
                    site_name="acme.frappe.test",
                    base_url="https://acme.frappe.test",
                    secret_path="customers/cust-a/erpnext",
                    legal_entities=(
                        LegalEntity("ATL", "Acme Trading LLC", "AE", "USD"),
                        LegalEntity("AFL", "Acme Foods LLC", "AE", "USD"),
                    ),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-a", agent_ids=("agent-a",)),
            ),
            CustomerRecord(
                customer_id="cust-b",
                fuorix_client_id="fuorix-b",
                site=ErpNextSiteBinding(
                    site_name="beta.frappe.test",
                    base_url="https://beta.frappe.test",
                    secret_path="customers/cust-b/erpnext",
                    legal_entities=(LegalEntity("BTL", "Beta Trading LLC", "EG", "EGP"),),
                    company_currency="EGP",
                ),
                euron=EuronBinding(project_id="proj-b", agent_ids=("agent-b",)),
            ),
        )
    )


def client_agent(customer: str = "cust-a", entities=("ATL",)) -> ActorContext:
    return ActorContext(
        actor_id="client-finance-agent",
        kind=ActorKind.CLIENT_FINANCE_AGENT,
        customer_ids=frozenset({customer}),
        legal_entities=frozenset(entities),
    )


def test_agent_bound_to_one_customer_cannot_touch_another():
    actor = client_agent()
    with pytest.raises(CrossCustomerAccess):
        authorize(actor, Permission.READ_CUSTOMER_DOCUMENTS, customer_id="cust-b")


def test_agent_cannot_submit_or_approve():
    actor = client_agent()
    with pytest.raises(AuthorizationError):
        authorize(actor, Permission.SUBMIT_TO_ERPNEXT, customer_id="cust-a")
    with pytest.raises(AuthorizationError):
        authorize(actor, Permission.APPROVE_TRANSACTION, customer_id="cust-a")


def test_risk_and_quality_cannot_prepare_or_post():
    reviewer = ActorContext(
        actor_id="rq-agent",
        kind=ActorKind.RISK_QUALITY_AGENT,
        customer_ids=frozenset({"cust-a", "cust-b"}),
        legal_entities=frozenset({"ATL", "BTL"}),
    )
    authorize(reviewer, Permission.REVIEW_EVIDENCE, customer_id="cust-a")
    with pytest.raises(AuthorizationError):
        authorize(reviewer, Permission.PREPARE_TRANSACTION, customer_id="cust-a")
    with pytest.raises(AuthorizationError):
        authorize(reviewer, Permission.SUBMIT_TO_ERPNEXT, customer_id="cust-a")


def test_company_agent_has_no_raw_customer_data_by_default():
    actor = ActorContext(
        actor_id="company-agent",
        kind=ActorKind.COMPANY_AGENT,
        customer_ids=frozenset({"cust-a"}),
        legal_entities=frozenset({"ATL"}),
    )
    with pytest.raises(AuthorizationError):
        authorize(actor, Permission.READ_CUSTOMER_DOCUMENTS, customer_id="cust-a")


def test_legal_entity_must_be_assigned():
    actor = client_agent(entities=("ATL",))
    authorize(actor, Permission.PREPARE_TRANSACTION, customer_id="cust-a", legal_entity="ATL")
    with pytest.raises(AuthorizationError):
        authorize(actor, Permission.PREPARE_TRANSACTION, customer_id="cust-a", legal_entity="AFL")


def test_mapping_fails_closed():
    reg = registry()
    record, entity = resolve_site(reg, "cust-a", "ATL")
    assert record.site.site_name == "acme.frappe.test"
    assert entity.currency == "USD"
    with pytest.raises(UnknownCustomer):
        resolve_site(reg, "cust-z", "ATL")
    with pytest.raises(UnknownLegalEntity):
        resolve_site(reg, "cust-a", "BTL")


def test_tool_scope_is_explicit_and_operation_limited():
    scope = build_tool_scope(
        client_agent(),
        run_id="run-1",
        customer_id="cust-a",
        site="acme.frappe.test",
        operations=("erpnext.read_document", "fuorix.read_client"),
    )
    assert scope.permits("erpnext.read_document")
    assert not scope.permits("erpnext.submit_document")
    assert scope.legal_entities == frozenset({"ATL"})


def test_tool_scope_cannot_be_minted_for_an_unbound_customer():
    with pytest.raises(CrossCustomerAccess):
        build_tool_scope(
            client_agent(),
            run_id="run-1",
            customer_id="cust-b",
            site="beta.frappe.test",
            operations=("erpnext.read_document",),
        )
