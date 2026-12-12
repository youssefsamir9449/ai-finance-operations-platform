# The customer registry: A19

The registry answers one question per customer: which Site may this customer's document be written to,
with which credential, and under which legal entity. It is the control that stops a correctly-scoped
agent from writing into the wrong customer's books, so it has to be durable, shared by every process,
and editable while the worker runs.

**Status: `IMPLEMENTED_NOT_VERIFIED`.** The durable registry exists and is tested; it has not been
configured in a staging environment, and the Postgres deployment has not been run with row-level
security.

## What it stores

| Table | What it holds |
| --- | --- |
| `registry_customers` | the customer, its Euron project, and the agency references (CRM org/contact/deal, ERPNext customer, agency project) |
| `registry_sites` | that customer's Site name, URL, **its own** OpenBao secret path, and the company currency |
| `registry_legal_entities` | the legal entities of that Site, with the accounts each posting resolves to |
| `registry_euron_agents` | the Euron agents provisioned for that customer |

Every table is keyed by customer. A row that does not name one is not a row the registry can serve.

## The three refusals that make it a control

1. **An unknown customer raises.** There is no default Site, no fallback to the agency's Site, and no
   empty binding: `get()` on a customer the registry does not know raises `UnknownCustomer`.
2. **A Site binding without its own secret path is refused when it is read.** A binding that could not
   name a credential would invite a shared one, which is the failure this exists to prevent.
3. **A customer with no legal entity is refused.** A binding with no entity would resolve no accounts,
   and inventing defaults for it would be the platform deciding where money posts.

A registry that cannot be read raises `RegistryUnavailable`, which is a different refusal from
`UnknownCustomer` on purpose: a broken deployment should not look like a customer that was never
onboarded.

## Reads are per call

`get()` reads the database every time, so a customer provisioned while the worker runs becomes
available without a restart, and a customer removed stops being authorized immediately. The service
account's bindings are derived from `customers()`, which is why the same property holds for privileged
activities.

## Composition and configuration

- `FINPLAT_REGISTRY_DB_PATH` names the database. Staging and Production refuse to compose without it
  (`temporal/worker.py:customer_registry`), and settings validation reports the same gap.
- Local and CI compose `InMemoryClientRegistry`, which declares `durable = False` in its own class so a
  reader cannot mistake it for the real thing.
- `migrations/0003_customer_registry.sql` is the DDL. The SQLite reference implementation and the
  Postgres DDL are kept in step by hand, as with the other stores.

## Provisioning

`SqlClientRegistry.add(record)` writes one customer's whole binding in a single transaction: the
customer row, the Site row, every legal entity and every agent, replacing whatever was there. A partial
update is not offered, because a half-written binding is a customer whose next invoice posts somewhere
nobody chose.

## What would close A19

| Evidence | Proves |
| --- | --- |
| the registry configured in staging, read by a worker, with a customer provisioned while it runs and a document processed for it | the worker reads the durable registry, not a startup snapshot |
| the same customer removed, and its next document refused | removal is immediate and fails closed |
| two customers with the same legal-entity code, each posting to its own Site | isolation is by customer, not by entity code |
| a Site binding with its secret path removed, and the read refused | the registry refuses an incomplete binding rather than defaulting |
| the Postgres deployment with row-level security enabled, and a query as one customer that cannot see another's rows | tenant isolation is the database's, not only the query's |

None of that exists here. The tests use SQLite and the in-memory composition; they prove the code's
refusals, not the deployment's isolation.
