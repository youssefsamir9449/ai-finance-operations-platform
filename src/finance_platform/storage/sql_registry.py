"""The durable customer registry: who the platform may act for, read from a database.

The registry is the control that stops a correctly-scoped agent from writing into the wrong customer's
books. An in-memory map cannot be that control in a deployment: it is empty after a restart, it is
different in every process, and a customer provisioned while the worker runs is invisible until the
worker is restarted. This is the durable one, with the same shape the in-memory registry exposes.

Two properties matter more than the storage:

* **there is no default Site.** A customer the registry does not know raises `UnknownCustomer`; it
  never falls back to a global Site, an agency Site, or an empty binding.
* **a binding is complete or it is refused.** A Site binding without its own credential reference, or a
  customer without a legal entity, is refused when it is read rather than when it is first used.

Reads are per call, so a customer provisioned while the worker is running becomes available without a
restart, and a removed one stops being authorized.

This is a SQLite implementation: one database file, shared only by the processes that open that same
file. There is no PostgreSQL adapter and no row-level security policy here.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

from finance_platform.domain.integration_mappings import (
    AgencyReferences,
    CustomerRecord,
    ErpNextSiteBinding,
    EuronBinding,
    LegalEntity,
    MappingError,
    UnknownCustomer,
)

#: The schema, kept in step with migrations/0003_customer_registry.sql. Each table is keyed by
#: customer, because the customer is the unit of isolation: a row that does not name one is not a row
#: this registry can serve.
SCHEMA = """
CREATE TABLE IF NOT EXISTS registry_customers (
    customer_id TEXT PRIMARY KEY,
    euron_project_id TEXT NOT NULL DEFAULT '',
    crm_organization TEXT NOT NULL DEFAULT '',
    crm_contact TEXT NOT NULL DEFAULT '',
    crm_deal TEXT NOT NULL DEFAULT '',
    erpnext_customer TEXT NOT NULL DEFAULT '',
    agency_project TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS registry_sites (
    customer_id TEXT PRIMARY KEY REFERENCES registry_customers (customer_id) ON DELETE CASCADE,
    site_name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    secret_path TEXT NOT NULL,
    company_currency TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS registry_legal_entities (
    customer_id TEXT NOT NULL REFERENCES registry_customers (customer_id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    country TEXT NOT NULL,
    currency TEXT NOT NULL,
    payable_account TEXT NOT NULL DEFAULT '',
    default_tax_account TEXT NOT NULL DEFAULT '',
    default_expense_account TEXT NOT NULL DEFAULT '',
    default_cost_center TEXT NOT NULL DEFAULT '',
    default_project TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (customer_id, code)
);

CREATE TABLE IF NOT EXISTS registry_euron_agents (
    customer_id TEXT NOT NULL REFERENCES registry_customers (customer_id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (customer_id, agent_id)
);
"""


class RegistryUnavailable(MappingError):
    """The registry could not answer, so nothing may be authorized.

    Distinct from `UnknownCustomer`: a customer the registry has never heard of is a refusal, and a
    registry that cannot be read is a refusal too - but they are different problems, and reporting the
    second as the first would hide a broken deployment behind a plausible answer.
    """


class SqlClientRegistry:
    """Durable customer bindings in one SQLite database file. SQLite only, no PostgreSQL adapter."""

    durable = True

    def __init__(self, path: str | Path, *, timeout: float = 5.0) -> None:
        self.path = str(path)
        self._timeout = timeout
        self._initialise()

    # -- plumbing --------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=self._timeout, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialise(self) -> None:
        try:
            with self._connect() as connection:
                connection.executescript(SCHEMA)
        except sqlite3.Error as exc:  # pragma: no cover - a broken filesystem
            raise RegistryUnavailable(f"the customer registry could not be opened: {exc}")

    # -- the ClientRegistry contract -------------------------------------
    def get(self, customer_id: str) -> CustomerRecord:
        connection = self._connect()
        try:
            # One explicit read transaction, so all four queries below observe the same database
            # snapshot. In autocommit mode each SELECT is its own implicit transaction, and a
            # concurrent `add()` that commits a replacement between them would let this method
            # return a binding that is half the old one and half the new one.
            connection.execute("BEGIN")
            row = connection.execute(
                "SELECT * FROM registry_customers WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            if row is None:
                raise UnknownCustomer(f"no Site binding for customer {customer_id}")
            site = connection.execute(
                "SELECT * FROM registry_sites WHERE customer_id = ?", (customer_id,)
            ).fetchone()
            entities = connection.execute(
                "SELECT * FROM registry_legal_entities WHERE customer_id = ? ORDER BY code",
                (customer_id,),
            ).fetchall()
            agents = connection.execute(
                "SELECT agent_id FROM registry_euron_agents WHERE customer_id = ? "
                "ORDER BY position, agent_id",
                (customer_id,),
            ).fetchall()
            connection.execute("COMMIT")
        except UnknownCustomer:
            _rollback(connection)
            raise
        except sqlite3.Error as exc:
            _rollback(connection)
            raise RegistryUnavailable(
                f"the binding for customer {customer_id} could not be read: {exc}"
            ) from exc
        finally:
            connection.close()
        if site is None:
            raise RegistryUnavailable(
                f"customer {customer_id} has no Site binding; the registry is incomplete for it"
            )
        return CustomerRecord(
            customer_id=str(row["customer_id"]),
            site=ErpNextSiteBinding(
                site_name=str(site["site_name"]),
                base_url=str(site["base_url"]),
                secret_path=str(site["secret_path"]),
                legal_entities=tuple(_entity(entity) for entity in entities),
                company_currency=str(site["company_currency"]),
            ),
            euron=EuronBinding(
                project_id=str(row["euron_project_id"]),
                agent_ids=tuple(str(agent["agent_id"]) for agent in agents),
            ),
            agency=AgencyReferences(
                crm_organization=str(row["crm_organization"]),
                crm_contact=str(row["crm_contact"]),
                crm_deal=str(row["crm_deal"]),
                erpnext_customer=str(row["erpnext_customer"]),
                agency_project=str(row["agency_project"]),
            ),
        )

    def customers(self) -> tuple[str, ...]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT customer_id FROM registry_customers ORDER BY customer_id"
            ).fetchall()
        except sqlite3.Error as exc:
            raise RegistryUnavailable(f"the customer list could not be read: {exc}") from exc
        finally:
            connection.close()
        return tuple(str(row["customer_id"]) for row in rows)

    # -- provisioning ----------------------------------------------------
    def add(self, record: CustomerRecord) -> CustomerRecord:
        """Store one binding, replacing any previous one for that customer, in one transaction."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO registry_customers ("
                "customer_id, euron_project_id, crm_organization, crm_contact, crm_deal, "
                "erpnext_customer, agency_project, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now')) "
                "ON CONFLICT(customer_id) DO UPDATE SET "
                "euron_project_id = excluded.euron_project_id, "
                "crm_organization = excluded.crm_organization, "
                "crm_contact = excluded.crm_contact, crm_deal = excluded.crm_deal, "
                "erpnext_customer = excluded.erpnext_customer, "
                "agency_project = excluded.agency_project, updated_at = excluded.updated_at",
                (
                    record.customer_id,
                    record.euron.project_id,
                    record.agency.crm_organization,
                    record.agency.crm_contact,
                    record.agency.crm_deal,
                    record.agency.erpnext_customer,
                    record.agency.agency_project,
                ),
            )
            connection.execute(
                "INSERT INTO registry_sites ("
                "customer_id, site_name, base_url, secret_path, company_currency"
                ") VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(customer_id) DO UPDATE SET "
                "site_name = excluded.site_name, base_url = excluded.base_url, "
                "secret_path = excluded.secret_path, "
                "company_currency = excluded.company_currency",
                (
                    record.customer_id,
                    record.site.site_name,
                    record.site.base_url,
                    record.site.secret_path,
                    record.site.company_currency,
                ),
            )
            connection.execute(
                "DELETE FROM registry_legal_entities WHERE customer_id = ?",
                (record.customer_id,),
            )
            connection.executemany(
                "INSERT INTO registry_legal_entities ("
                "customer_id, code, name, country, currency, payable_account, default_tax_account, "
                "default_expense_account, default_cost_center, default_project"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        record.customer_id,
                        entity.code,
                        entity.name,
                        entity.country,
                        entity.currency,
                        entity.payable_account,
                        entity.default_tax_account,
                        entity.default_expense_account,
                        entity.default_cost_center,
                        entity.default_project,
                    )
                    for entity in record.site.legal_entities
                ],
            )
            connection.execute(
                "DELETE FROM registry_euron_agents WHERE customer_id = ?", (record.customer_id,)
            )
            connection.executemany(
                "INSERT INTO registry_euron_agents (customer_id, agent_id, position) VALUES (?, ?, ?)",
                [
                    (record.customer_id, agent_id, position)
                    for position, agent_id in enumerate(record.euron.agent_ids)
                ],
            )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            raise RegistryUnavailable(
                f"the binding for customer {record.customer_id} could not be stored: {exc}"
            ) from exc
        finally:
            connection.close()
        return record

    def add_all(self, records: Iterable[CustomerRecord]) -> None:
        for record in records:
            self.add(record)

    def remove(self, customer_id: str) -> bool:
        """Remove one customer's bindings. Returns whether there was one."""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM registry_customers WHERE customer_id = ?", (customer_id,)
            )
            connection.execute("COMMIT")
        except sqlite3.Error as exc:
            raise RegistryUnavailable(
                f"the binding for customer {customer_id} could not be removed: {exc}"
            ) from exc
        finally:
            connection.close()
        return cursor.rowcount > 0


def _rollback(connection: sqlite3.Connection) -> None:
    """End a read transaction without masking the reason for leaving it."""
    if not connection.in_transaction:
        return
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:  # pragma: no cover - a dead connection has nothing left to undo
        pass


def _entity(row: sqlite3.Row) -> LegalEntity:
    return LegalEntity(
        code=str(row["code"]),
        name=str(row["name"]),
        country=str(row["country"]),
        currency=str(row["currency"]),
        payable_account=str(row["payable_account"]),
        default_tax_account=str(row["default_tax_account"]),
        default_expense_account=str(row["default_expense_account"]),
        default_cost_center=str(row["default_cost_center"]),
        default_project=str(row["default_project"]),
    )


__all__ = ["SCHEMA", "RegistryUnavailable", "SqlClientRegistry"]
