# Security policy

## Reporting

Report a vulnerability privately to the repository owner. Do not open a public issue. Do not
include customer data, credentials or document contents in a report; describe the class of issue
and how to reproduce it with synthetic data.

## Non-negotiables in this codebase

- **Customer isolation.** Every customer-scoped record carries a `customer_id`. Cross-customer
  access is a defect, not a configuration option. Platform storage is designed for PostgreSQL
  row-level security with the tenant set per transaction.
- **Explicit client-to-Site mapping.** A customer's accounting writes only ever target the ERPNext
  Site bound to that customer in the client-site registry. There is no default Site.
- **Legal-entity authorization.** An agent bound to a customer is not thereby bound to all of that
  customer's legal entities; the entity list is explicit.
- **Per-customer credentials.** Integration credentials are scoped to one customer and one system.
  They are read from OpenBao at call time, never cached to disk, never placed in an agent prompt.
- **No direct database access from agents.** Agents reach systems through platform-controlled tools
  and the integration gateway.
- **No unrestricted ERPNext credentials inside Euron.** Agent tool scopes are minted per run, for
  one Site and one document type set.
- **Approval and execution are separate.** A preparer cannot approve their own payload; approval
  binds to the payload hash and is invalidated when a material field changes.
- **Independent review.** Risk & Quality actors hold review permissions that exclude preparation
  and posting.
- **Evidence.** Every external operation records a correlation id, the request payload hash, the
  response reference and the read-back verification result.

## Secrets

Secrets are supplied through the environment for local development only. In every deployed
environment they come from OpenBao. `SecretStr` is used at the boundary; logging redacts keys
matching `token`, `secret`, `password`, `authorization`, `api_key`, `private_key` and `credential`
at any depth.

## Supported versions

Pre-release. Only the tip of `main` is supported.
