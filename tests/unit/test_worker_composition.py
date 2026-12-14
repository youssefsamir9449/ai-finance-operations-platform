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
from finance_platform.integrations.erpnext.credentials import CustomerCredentialError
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


@pytest.mark.parametrize("environment", [Environment.PRODUCTION, Environment.STAGING])
def test_deployed_worker_refuses_to_skip_the_agency_credential_separation_check(environment):
    deployed_settings = settings(
        environment,
        agency_frappe={
            "base_url": "https://agency.example.test",
            "company": "Agency Studio LLC",
            "integration_user": "finplat-agency@example.test",
        },
    )
    with pytest.raises(ConfigurationError) as exc:
        build_activities(deployed_settings, registry=registry())
    assert "explicit credential source" in str(exc.value)


@pytest.mark.parametrize("environment", [Environment.PRODUCTION, Environment.STAGING])
def test_deployed_worker_requires_the_designated_agency_integration_user(environment):
    deployed_settings = settings(
        environment,
        agency_frappe={
            "base_url": "https://agency.example.test",
            "secret_path": "platform/agency-frappe",
            "company": "Agency Studio LLC",
        },
    )
    with pytest.raises(ConfigurationError) as exc:
        build_activities(deployed_settings, registry=registry())
    assert "integration_user" in str(exc.value)


def test_deployed_worker_requires_explicit_direct_credential_policy(monkeypatch):
    from finance_platform.integrations.openbao.client import OpenBaoClient, SecretRecord
    from pydantic import SecretStr

    monkeypatch.setattr(
        OpenBaoClient,
        "read_kv",
        lambda self, path: SecretRecord(
            path=path,
            version=1,
            values={
                "api_key": SecretStr("customer-key"),
                "api_secret": SecretStr("customer-secret"),
            },
        ),
    )
    disallowed = settings(
        Environment.STAGING,
        agency_frappe={
            "base_url": "https://agency.example.test",
            "api_key": "agency-key",
            "api_secret": "agency-secret",
            "company": "Agency Studio LLC",
            "integration_user": "finplat-agency@example.test",
        },
    )
    with pytest.raises(ConfigurationError) as exc:
        build_activities(disallowed, registry=registry())
    assert "direct Agency credentials are disabled" in str(exc.value)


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


# -- the Agency Site boundary reaches the worker's real client construction -----------------


def agency_naming_registry(
    customer_url: str = "https://agency.example.test:443",
) -> InMemoryClientRegistry:
    """A customer binding whose Site URL can be set to an Agency Site alias."""
    return InMemoryClientRegistry(
        (
            CustomerRecord(
                customer_id="cust-a",
                site=ErpNextSiteBinding(
                    site_name="agency.frappe.test",
                    base_url=customer_url,
                    secret_path="customers/cust-a/erpnext",
                    legal_entities=(LegalEntity("ATL", "Acme Trading LLC", "AE", "USD"),),
                    company_currency="USD",
                ),
                euron=EuronBinding(project_id="proj-a", agent_ids=("client-finance-agent",)),
            ),
        )
    )


def test_the_worker_refuses_a_binding_that_names_the_agency_site_by_default_port() -> None:
    # The configured Agency URL reaches the credential resolver, so this is the complete worker
    # path, not only the private normalisation helper: the binding that names the Agency Site
    # through its explicit :443 is refused before any Site client is constructed against it.
    acts = build_activities(
        settings(Environment.LOCAL, agency_frappe={"base_url": "https://agency.example.test"}),
        registry=agency_naming_registry(),
    )
    binding = next_binding(acts)
    with pytest.raises(CustomerCredentialError) as exc:
        acts.erpnext_factory(binding)
    assert "names the Agency Site" in str(exc.value)


@pytest.mark.parametrize(
    ("customer_url", "agency_url"),
    [
        ("https://127.1", "https://127.0.0.1"),
        ("https://2130706433", "https://127.0.0.1"),
        ("https://0x7f000001", "https://127.0.0.1"),
        ("https://10.1", "https://10.0.0.1"),
    ],
)
def test_the_worker_refuses_legacy_ipv4_aliases_of_the_agency_site(
    customer_url: str, agency_url: str
) -> None:
    # Go through the real ERPNext factory, which resolves the customer's binding and compares it
    # with the configured Agency Site before any customer credential or HTTP client is used.
    acts = build_activities(
        settings(Environment.LOCAL, agency_frappe={"base_url": agency_url}),
        registry=agency_naming_registry(customer_url),
    )
    with pytest.raises(CustomerCredentialError) as exc:
        acts.erpnext_factory(next_binding(acts))
    assert "names the Agency Site" in str(exc.value)


def test_the_worker_still_builds_a_customer_client_for_a_different_site(monkeypatch) -> None:
    # The same worker, the same configured Agency Site, a customer binding on another host: the
    # boundary refuses only the Agency Site, not every customer.
    from pydantic import SecretStr

    from finance_platform.integrations.openbao.client import OpenBaoClient, SecretRecord

    monkeypatch.setattr(
        OpenBaoClient,
        "read_kv",
        lambda self, path: SecretRecord(
            path=path,
            version=1,
            values={
                "api_key": SecretStr("customer-key"),
                "api_secret": SecretStr("customer-secret"),
            },
        ),
    )
    acts = build_activities(
        settings(Environment.LOCAL, agency_frappe={"base_url": "https://agency.example.test"}),
        registry=registry(),
    )
    client = acts.erpnext_factory(next_binding(acts))
    assert client is not None


def test_the_worker_resolves_the_agency_credential_from_openbao_for_the_separation_check(
    monkeypatch,
) -> None:
    # The agency's own key, resolved once through the worker's OpenBao client, is what the
    # separation check compares every customer credential against: a customer whose secret holds
    # the agency's own key is refused on the real construction path.
    from pydantic import SecretStr

    from finance_platform.integrations.openbao.client import OpenBaoClient, SecretRecord

    read_paths: list[str] = []

    def read_kv(self, path):
        read_paths.append(path)
        if path == "platform/agency-frappe":
            return SecretRecord(
                path=path,
                version=7,
                values={
                    "api_key": SecretStr("the-agency-key"),
                    "api_secret": SecretStr("the-agency-secret"),
                },
            )
        return SecretRecord(
            path=path,
            version=1,
            values={
                "api_key": SecretStr("the-agency-key"),  # the customer holds the agency's key
                "api_secret": SecretStr("customer-secret"),
            },
        )

    monkeypatch.setattr(OpenBaoClient, "read_kv", read_kv)
    acts = build_activities(
        settings(
            Environment.LOCAL,
            agency_frappe={
                "base_url": "https://agency.example.test",
                "secret_path": "platform/agency-frappe",
                "company": "Agency Studio LLC",
            },
        ),
        registry=registry(),
    )
    assert read_paths == ["platform/agency-frappe"]  # resolved once, not per customer
    with pytest.raises(CustomerCredentialError) as exc:
        acts.erpnext_factory(next_binding(acts))
    assert "must stay separate" in str(exc.value)


def test_an_ambiguous_agency_credential_source_refuses_to_build_the_worker() -> None:
    with pytest.raises(ConfigurationError) as exc:
        build_activities(
            settings(
                Environment.LOCAL,
                agency_frappe={
                    "base_url": "https://agency.example.test",
                    "secret_path": "platform/agency-frappe",
                    "api_key": "direct-key",
                    "api_secret": "direct-secret",
                },
            ),
            registry=registry(),
        )
    assert "exactly one authoritative source" in str(exc.value)


def next_binding(acts):  # type: ignore[no-untyped-def]
    from finance_platform.domain.finance_processes.ap_invoice import SiteBindingInfo

    return SiteBindingInfo(
        customer_id="cust-a",
        site="acme.frappe.test",
        site_base_url="https://erp.example.test",
        secret_path="customers/cust-a/erpnext",
        legal_entity="ATL",
        company="Acme Trading LLC",
        company_currency="USD",
    )
