# ADR-0001: Integrate mature systems; build only what is missing

- Status: accepted
- Date: 2026-12-11

> **Note (ADR-0015).** Fuorix is retired from the selected architecture. Where this record names
> it as part of the stack, read the native Frappe stack: Frappe CRM for the agency's sales CRM and
> the agency's own ERPNext for its operational and accounting records.

## Context

The previous implementation (`youssefsamir9449/ai-finance-operations-company`) attempted to build a
complete finance operations application: its own API, its own data model for clients, documents,
transactions, approvals and agents, and its own orchestration workers. That approach duplicates
capabilities that mature systems already provide and makes every one of them a maintenance burden
owned by one person.

## Decision

The platform is a thin integration layer. Fuorix, Euron, ERPNext, Frappe Press, Temporal, Docling
and OpenBao are adopted as complete systems, consumed over their published interfaces. This
repository contains only:

- finance process definitions and activities,
- deterministic finance rules,
- cross-system authorization and customer mapping,
- approval records and evidence,
- idempotency and posting verification,
- integration health and audit correlation.

## Consequences

- Every new capability request starts with "which system already does this?".
- The platform's own database is small and holds mappings, approvals, evidence metadata and
  idempotency records, not business records.
- The platform inherits each system's operational complexity (seven systems to run), which is
  accepted in exchange for not maintaining seven sets of features.
- A missing feature in an upstream system is documented as a gap, not silently rebuilt.
