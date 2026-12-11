# ADR-0004: Integrations are typed HTTP adapters, never database access

- Status: accepted
- Date: 2026-12-11

> **Note (ADR-0015).** Fuorix is retired from the selected architecture. Where this record names
> it as part of the stack, read the native Frappe stack: Frappe CRM for the agency's sales CRM and
> the agency's own ERPNext for its operational and accounting records.

## Context

Every upstream system is reachable at the database level. Doing so would couple the platform to
their schema, bypass their authorization and business rules, and make an upgrade a rewrite.

## Decision

Every integration is an HTTP adapter with a typed request and response model, an explicit error
taxonomy, timeouts, and a retry policy that only retries idempotent operations. No adapter opens a
database connection to an upstream system. No migration in this repository targets another system's
schema.

## Consequences

- Upstream business rules (ERPNext's `validate`/`on_submit`, Fuorix's RBAC, Euron's budgets) apply
  unchanged, because we call their interfaces.
- The platform pays HTTP latency and must handle partial failure explicitly.
- Where an upstream API lacks idempotency (ERPNext has no idempotency header), the platform
  compensates with a pre-write existence check plus a local idempotency record, and documents the
  residual race.
