# ADR-0003: One ERPNext Site and database per customer

- Status: accepted
- Date: 2026-12-11
- Extended by: ADR-0010 (customers use their own Site directly; the one-Site-per-customer rule is unchanged)

## Context

Multi-tenancy inside a single ERPNext Site would rely on permission rules, company-level separation
and careful query scoping, and would put every customer's ledger in one database. The company's
promise is that a customer's accounting environment is theirs.

## Decision

Every external customer gets an independently provisioned ERPNext Site: its own database, its own
credentials, its own accounting configuration, its own backup policy and its own permissions. A
Site may contain several legal Companies for that customer. The agency itself has its own separate
Site.

The platform keeps the client-to-Site mapping and nothing else about the Site.

## Consequences

- Provisioning is a real, auditable operation coordinated through Press, not a row insert.
- Cross-customer reporting is a deliberate aggregation across Sites, not a query.
- The platform must never hold a "default" Site: an unmapped customer is an error.
- Backup, restore and upgrade are per-Site operations with per-customer evidence.
