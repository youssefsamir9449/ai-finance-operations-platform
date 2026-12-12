"""The durable customer registry: the bindings survive a restart, and isolation is the key.

The registry decides which Site a customer's document may be written to, so the properties that matter
are the ones an in-memory map cannot offer: the bindings are still there after a restart, every process
sees the same ones, a customer provisioned while the worker runs is visible without a restart, and a
customer the registry does not know is refused rather than defaulted to some other Site.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from finance_platform.config import ConfigurationError, Environment, Settings
from finance_platform.domain.integration_mappings import (
    AgencyReferences,
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    LegalEntity,
    MappingError,
    UnknownCustomer,
    UnknownLegalEntity,
    resolve_site,
)
from finance_platform.storage.sql_registry import RegistryUnavailable, SqlClientRegistry
from finance_platform.temporal.worker import customer_registry


def record(
    customer_id: str = "cust-a",
    *,
    site: str = "acme",
    secret: str = "secret/finplat/customers/acme",
    entities: tuple[LegalEntity, ...] | None = None,
    agents: tuple[str, ...] = ("agent-1",),
    project: str = "euron-project-a",
) -> CustomerRecord:
    return CustomerRecord(
        customer_id=customer_id,
        site=ErpNextSiteBinding(
            site_name=site,
            base_url=f"https://{site}.erp.example.test",
            secret_path=secret,
            legal_entities=entities
            or (
                LegalEntity(
                    code="ATL",
                    name="Acme Trading LLC",
                    country="US",
                    currency="USD",
                    payable_account="Creditors - ATL",
                    default_expense_account="Expenses - ATL",
                    default_cost_center="Main - ATL",
                ),
            ),
            company_currency="USD",
        ),
        euron=EuronBinding(project_id=project, agent_ids=agents),
        agency=AgencyReferences(
            crm_organization="Acme Org", erpnext_customer="CUST-0001", agency_project="PROJ-0001"
        ),
    )


@pytest.fixture()
def registry(tmp_path: Path) -> SqlClientRegistry:
    return SqlClientRegistry(tmp_path / "registry.sqlite3")


# -- the bindings are durable ------------------------------------------
def test_the_registry_declares_itself_durable_and_a_record_survives_reopening(tmp_path):
    path = tmp_path / "registry.sqlite3"
    first = SqlClientRegistry(path)
    assert first.durable is True
    first.add(record())
    reopened = SqlClientRegistry(path)
    restored = reopened.get("cust-a")
    assert restored.site.site_name == "acme"
    assert restored.site.base_url == "https://acme.erp.example.test"
    assert restored.site.secret_path == "secret/finplat/customers/acme"
    assert restored.euron.project_id == "euron-project-a"
    assert restored.euron.agent_ids == ("agent-1",)
    assert restored.agency.erpnext_customer == "CUST-0001"
    assert [entity.code for entity in restored.site.legal_entities] == ["ATL"]


def test_every_legal_entity_field_survives(registry):
    registry.add(record())
    entity = registry.get("cust-a").site.legal_entities[0]
    assert entity.payable_account == "Creditors - ATL"
    assert entity.default_expense_account == "Expenses - ATL"
    assert entity.default_cost_center == "Main - ATL"


def test_a_customer_provisioned_while_running_is_visible_without_a_restart(registry):
    registry.add(record("cust-a"))
    assert registry.customers() == ("cust-a",)
    registry.add(record("cust-b", site="beta", secret="secret/finplat/customers/beta"))
    assert registry.customers() == ("cust-a", "cust-b")
    assert registry.get("cust-b").site.site_name == "beta"


def test_a_removed_customer_stops_resolving(registry):
    registry.add(record())
    assert registry.remove("cust-a") is True
    assert registry.remove("cust-a") is False
    with pytest.raises(UnknownCustomer):
        registry.get("cust-a")
    assert registry.customers() == ()


def test_re_adding_a_customer_replaces_its_bindings_whole(registry):
    registry.add(record())
    registry.add(
        record(
            entities=(
                LegalEntity(code="ATL", name="Acme Trading LLC", country="US", currency="USD"),
                LegalEntity(code="ACME-EU", name="Acme Europe", country="DE", currency="EUR"),
            ),
            agents=("agent-2",),
            project="euron-project-b",
        )
    )
    restored = registry.get("cust-a")
    # Ordered by code, so the binding reads the same way on every load.
    assert [entity.code for entity in restored.site.legal_entities] == ["ACME-EU", "ATL"]
    assert restored.euron.agent_ids == ("agent-2",)
    assert restored.euron.project_id == "euron-project-b"


# -- there is no default Site -----------------------------------------
def test_an_unknown_customer_is_refused(registry):
    with pytest.raises(UnknownCustomer):
        registry.get("cust-unknown")


def test_a_customer_with_no_site_binding_is_a_refusal_not_a_default(registry):
    registry.add(record())
    connection = sqlite3.connect(registry.path)
    try:
        connection.execute("DELETE FROM registry_sites WHERE customer_id = 'cust-a'")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RegistryUnavailable):
        registry.get("cust-a")


def test_a_site_binding_without_its_own_secret_is_refused(registry):
    """A binding with no credential reference would invite a shared one, so it cannot be read."""
    registry.add(record())
    connection = sqlite3.connect(registry.path)
    try:
        connection.execute(
            "UPDATE registry_sites SET secret_path = '' WHERE customer_id = 'cust-a'"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MappingError):
        registry.get("cust-a")


def test_a_customer_with_no_legal_entity_is_refused(registry):
    registry.add(record())
    connection = sqlite3.connect(registry.path)
    try:
        connection.execute(
            "DELETE FROM registry_legal_entities WHERE customer_id = 'cust-a'"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MappingError):
        registry.get("cust-a")


# -- isolation between customers --------------------------------------
def test_two_customers_resolve_to_their_own_sites_and_entities(registry):
    registry.add(record("cust-a"))
    registry.add(
        record(
            "cust-b",
            site="beta",
            secret="secret/finplat/customers/beta",
            entities=(
                LegalEntity(code="BTL", name="Beta Logistics LLC", country="DE", currency="EUR"),
            ),
            agents=("agent-beta",),
            project="euron-project-beta",
        )
    )
    a_record, a_entity = resolve_site(registry, "cust-a", "ATL")
    b_record, b_entity = resolve_site(registry, "cust-b", "BTL")
    assert (a_record.site.site_name, a_entity.code) == ("acme", "ATL")
    assert (b_record.site.site_name, b_entity.code) == ("beta", "BTL")
    assert a_record.site.secret_path != b_record.site.secret_path


def test_one_customers_legal_entity_cannot_be_resolved_through_another(registry):
    registry.add(record("cust-a"))
    registry.add(record("cust-b", site="beta", entities=(
        LegalEntity(code="BTL", name="Beta Logistics LLC", country="DE", currency="EUR"),
    )))
    with pytest.raises(UnknownLegalEntity):
        resolve_site(registry, "cust-a", "BTL")


def test_the_same_entity_code_in_two_customers_stays_two_bindings(registry):
    shared = (LegalEntity(code="ATL", name="Acme Trading LLC", country="US", currency="USD"),)
    registry.add(record("cust-a", entities=shared))
    registry.add(record("cust-b", site="beta", entities=shared))
    assert registry.get("cust-a").site.site_name == "acme"
    assert registry.get("cust-b").site.site_name == "beta"


def test_agents_do_not_leak_between_customers(registry):
    registry.add(record("cust-a", agents=("agent-a",)))
    registry.add(record("cust-b", site="beta", agents=("agent-b",)))
    assert registry.get("cust-a").euron.agent_ids == ("agent-a",)
    assert registry.get("cust-b").euron.agent_ids == ("agent-b",)


# -- a registry that cannot answer ------------------------------------
def test_a_registry_that_cannot_be_opened_refuses(tmp_path):
    with pytest.raises(RegistryUnavailable):
        SqlClientRegistry(tmp_path / "nope" / "deeper" / "registry.sqlite3")


def test_a_read_that_fails_is_a_refusal_not_an_absence(registry):
    registry.add(record())
    Path(registry.path).unlink()
    with pytest.raises(RegistryUnavailable):
        registry.get("cust-a")


def test_the_shipped_migration_creates_the_same_schema(tmp_path):
    migration = Path(__file__).resolve().parents[2] / "migrations" / "0003_customer_registry.sql"
    assert migration.exists(), "the customer registry migration is missing"
    connection = sqlite3.connect(tmp_path / "migrated.sqlite3")
    try:
        connection.executescript(migration.read_text())
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert {
        "registry_customers",
        "registry_sites",
        "registry_legal_entities",
        "registry_euron_agents",
    } <= tables


# -- one snapshot per read --------------------------------------------
def _original_binding() -> CustomerRecord:
    return CustomerRecord(
        customer_id="cust-a",
        site=ErpNextSiteBinding(
            site_name="acme",
            base_url="https://acme.erp.example.test",
            secret_path="secret/finplat/customers/acme",
            legal_entities=(
                LegalEntity(
                    code="ATL",
                    name="Acme Trading LLC",
                    country="US",
                    currency="USD",
                    payable_account="Creditors - ATL",
                    default_tax_account="Tax - ATL",
                    default_expense_account="Expenses - ATL",
                    default_cost_center="Main - ATL",
                    default_project="PROJ-ATL",
                ),
            ),
            company_currency="USD",
        ),
        euron=EuronBinding(project_id="euron-project-a", agent_ids=("agent-1", "agent-2")),
        agency=AgencyReferences(
            crm_organization="Acme Org",
            crm_contact="Acme Contact",
            crm_deal="Acme Deal",
            erpnext_customer="CUST-0001",
            agency_project="PROJ-0001",
        ),
    )


def _replacement_binding() -> CustomerRecord:
    return CustomerRecord(
        customer_id="cust-a",
        site=ErpNextSiteBinding(
            site_name="beta",
            base_url="https://beta.erp.example.test",
            secret_path="secret/finplat/customers/beta",
            legal_entities=(
                LegalEntity(
                    code="BTL",
                    name="Beta Logistics LLC",
                    country="DE",
                    currency="EUR",
                    payable_account="Creditors - BTL",
                    default_tax_account="Tax - BTL",
                    default_expense_account="Expenses - BTL",
                    default_cost_center="Main - BTL",
                    default_project="PROJ-BTL",
                ),
            ),
            company_currency="EUR",
        ),
        euron=EuronBinding(project_id="euron-project-beta", agent_ids=("agent-beta",)),
        agency=AgencyReferences(
            crm_organization="Beta Org",
            crm_contact="Beta Contact",
            crm_deal="Beta Deal",
            erpnext_customer="CUST-0002",
            agency_project="PROJ-0002",
        ),
    )


def test_a_binding_is_read_from_one_snapshot_while_a_replacement_commits(tmp_path):
    """A replacement that commits between the SELECTs cannot yield a half-old, half-new record.

    WAL mode is what makes the race reachable: a writer may commit while a reader holds its
    snapshot. The reader here replaces the whole binding after it has read the customer row and
    before it reads the Site, the legal entities and the agents. If the four reads were separate
    transactions the record would mix the two bindings; inside one read transaction it is the
    original binding, whole.
    """
    path = tmp_path / "registry.sqlite3"
    original = _original_binding()
    SqlClientRegistry(path).add(original)
    setup = sqlite3.connect(path)
    try:
        assert setup.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        setup.close()

    writer = SqlClientRegistry(path)
    replaced: list[str] = []

    class InterleavedReader(SqlClientRegistry):
        """A reader whose competing replacement runs after the customer row has been read."""

        def _connect(self) -> sqlite3.Connection:
            connection = super()._connect()
            connection.set_trace_callback(self._before_the_site_read)
            return connection

        def _before_the_site_read(self, statement: str) -> None:
            if replaced or "FROM registry_sites" not in statement:
                return
            replaced.append(statement)
            writer.add(_replacement_binding())

    restored = InterleavedReader(path).get("cust-a")

    assert replaced, "the replacement never committed, so the interleaving was not exercised"
    assert restored.site.site_name == "acme"
    assert restored.site.base_url == "https://acme.erp.example.test"
    assert restored.site.secret_path == "secret/finplat/customers/acme"
    assert [entity.code for entity in restored.site.legal_entities] == ["ATL"]
    entity = restored.site.legal_entities[0]
    assert entity.payable_account == "Creditors - ATL"
    assert entity.default_tax_account == "Tax - ATL"
    assert entity.default_expense_account == "Expenses - ATL"
    assert entity.default_cost_center == "Main - ATL"
    assert entity.default_project == "PROJ-ATL"
    assert restored.euron.project_id == "euron-project-a"
    assert restored.euron.agent_ids == ("agent-1", "agent-2")
    assert restored.agency.crm_organization == "Acme Org"
    assert restored.agency.crm_contact == "Acme Contact"
    assert restored.agency.crm_deal == "Acme Deal"
    assert restored.agency.erpnext_customer == "CUST-0001"
    assert restored.agency.agency_project == "PROJ-0001"
    assert restored == original
    # The writer really committed, so a later read sees the replacement.
    assert SqlClientRegistry(path).get("cust-a") == _replacement_binding()


# -- composition ------------------------------------------------------
def test_staging_without_a_registry_refuses_to_compose():
    with pytest.raises(ConfigurationError):
        customer_registry(Settings(environment=Environment.STAGING))


def test_staging_with_a_registry_reads_the_durable_one(tmp_path):
    path = tmp_path / "registry.sqlite3"
    registry = customer_registry(
        Settings(environment=Environment.STAGING, registry_db_path=str(path))
    )
    assert isinstance(registry, SqlClientRegistry)
    assert registry.durable is True


def test_local_may_compose_the_in_memory_registry_and_it_says_it_is_not_durable():
    registry = customer_registry(Settings(environment=Environment.LOCAL))
    assert registry.durable is False
    assert registry.customers() == ()
