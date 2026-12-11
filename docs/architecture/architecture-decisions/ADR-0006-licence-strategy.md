# ADR-0006: API-first consumption, no copyleft code in this repository

- Status: accepted
- Date: 2026-12-11

> **Note (ADR-0015).** Fuorix is retired from the selected architecture. Where this record names
> it as part of the stack, read the native Frappe stack: Frappe CRM for the agency's sales CRM and
> the agency's own ERPNext for its operational and accounting records.

## Context

The selected systems carry different licences: GPL-3.0 (ERPNext, Fuorix), AGPL-3.0 (Press),
MPL-2.0 (OpenBao), MIT (Euron, Temporal, Docling, Moneyhelper, Ledgic), Apache-2.0 (SeaweedFS), and
a mixed MIT-plus-enterprise-directory licence (Langfuse). Copying code across those boundaries
creates obligations that are hard to unwind later, and a language port does not remove them.

## Decision

- Every GPL-3.0, AGPL-3.0 and MPL-2.0 system is consumed **over its network API** and deployed
  unmodified. No source code from those projects enters this repository.
- MIT and Apache-2.0 projects may be reused with attribution; each reuse is recorded in
  `docs/reuse/reuse-decisions.md` with repository, commit, file and licence.
- The bootstrap copies no upstream code at all. Patterns are re-implemented from documented
  behaviour, which creates no licence obligation.

## Consequences

- API-only integration means the platform inherits upstream API stability risk instead of source
  coupling; that is preferred.
- If Press is offered to customers as a UI, AGPL section 13 obligations must be reviewed before
  that happens. Recorded as an open item.
- Any future code reuse needs a licence review before the copy, not after.
