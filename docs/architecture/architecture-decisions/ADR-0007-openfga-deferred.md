# ADR-0007: OpenFGA deferred until the authorization model demands it

- Status: accepted
- Date: 2026-12-11

## Context

The platform needs customer isolation, legal-entity authorization and role separation. A
relationship-based authorization service (OpenFGA) could model that, but it introduces a second
authorization source of truth alongside PostgreSQL row-level security and the platform's own role
table.

## Decision

Not now. Authorization starts as: an explicit actor model with a permission table
(`security/context.py`), `customer_id` scoping on every customer-scoped table, and PostgreSQL RLS
keyed to the tenant of the transaction. OpenFGA is adopted only if a demonstrated requirement
cannot be expressed without it (for example, delegated approval chains across customers and
entities, or per-document sharing with external auditors).

## Consequences

- One authorization source of truth today.
- If adopted later, OpenFGA becomes the decision point and the platform's role table becomes input
  to it, never a parallel authority.
