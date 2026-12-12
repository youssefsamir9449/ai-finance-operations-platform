-- The durable customer registry: who the platform may act for, and where.
--
-- The registry is the control that stops a correctly-scoped agent from writing into the wrong
-- customer's books. Every table is keyed by customer, because the customer is the unit of isolation:
-- a row that does not name one is not a row the registry can serve. A customer with no Site binding,
-- or a Site binding with no credential reference of its own, is refused when it is read.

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
