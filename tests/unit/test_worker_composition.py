"""Worker composition: no silent empty registry, and bindings that are read when they are needed.

The production worker must not start with an in-memory registry that happens to be empty: it would
run with no customer bindings and a service account that can authorize nothing, while looking healthy.
Local development keeps its convenience, named as one.
"""

from __future__ import annotations

import pytest

from finance_platform.config import ConfigurationError, Environment, Settings
from finance_platform.domain.integration_mappings import (
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    InMemoryClientRegistry,
    LegalEntity,
)
from finance_platform.security.context import ActorKind
from finance_platform.temporal.worker import build_activities
from tests.slice_fixtures import registry


def settings(environment: Environment, **overrides) -> Settings:  # type: ignore[no-untyped-def]
    values = dict(
        environment=environment,
        idempotency_db_path="/tmp/finplat-worker-composition.db",
        euron={"base_url": "https://euron.test", "api_key": "k", "project_id": "p"},
        openbao={"base_url": "https://bao.test", "token": "t"},
        temporal={"host": "temporal.internal:7233"},
    )
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("environment", [Environment.PRODUCTION, Environment.STAGING])
def test_a_deployment_cannot_start_with_an_implicit_empty_registry(environment):
    with pytest.raises(ConfigurationError) as exc:
        build_activities(settings(environment))
    assert "durable customer registry" in str(exc.value)


@pytest.mark.parametrize("environment", [Environment.LOCAL, Environment.CI])
def test_local_and_ci_may_compose_an_in_memory_registry(environment):
    acts = build_activities(settings(environment))
    assert acts.gateway is not None
    assert acts.service_account_resolver is not None
    # An empty local registry yields a service account with no bindings, so nothing can be posted.
    assert acts.service_account_resolver().customer_ids == frozenset()


def test_an_explicit_registry_is_used_and_its_bindings_are_re_read():
    acts = build_activities(settings(Environment.LOCAL), registry=registry())
    actor = acts.service_account_resolver()
    assert actor.kind is ActorKind.SERVICE_ACCOUNT
    assert actor.customer_ids == frozenset({"cust-a"})
    assert actor.legal_entities == frozenset({"ATL"})

    # A customer provisioned after the worker started is visible without a restart, because the
    # resolver asks the registry rather than replaying a snapshot taken at construction.
    reg = registry()
    acts = build_activities(settings(Environment.LOCAL), registry=reg)
    reg.add(
        CustomerRecord(
            customer_id="cust-b",
            site=ErpNextSiteBinding(
                site_name="beta.frappe.test",
                base_url="https://beta.example.test",
                secret_path="customers/cust-b/erpnext",
                legal_entities=(LegalEntity("BTL", "Beta Trading LLC", "AE", "USD"),),
                company_currency="USD",
            ),
            euron=EuronBinding(project_id="proj-b", agent_ids=("client-finance-agent",)),
        )
    )
    assert acts.service_account_resolver().customer_ids == frozenset({"cust-a", "cust-b"})


def test_a_registry_that_cannot_answer_denies_the_privileged_operation():
    class Broken(InMemoryClientRegistry):
        def customers(self):  # type: ignore[no-untyped-def]
            raise RuntimeError("the registry is unreachable")

    acts = build_activities(settings(Environment.LOCAL), registry=Broken())
    assert acts._service_account_actor() is None
