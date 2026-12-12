# ADR-0018: A supplier invoice identity is reserved by the Site's database

- **Status**: accepted, unverified on a real Site
- **Date**: 2026-12-12
- **Relates to**: [ADR-0010](ADR-0010-customer-direct-access-to-erpnext.md), [ADR-0016](ADR-0016-authorization-boundaries-and-durable-idempotency.md), [ADR-0017](ADR-0017-transport-bound-authority-and-tenant-scoped-reads.md)

## Context

The platform creates a Draft Purchase Invoice for a supplier invoice. The business identity of that
invoice is the exact tuple `(company, bill_no, supplier)`, scoped to one customer Site and one
Company. Two Purchase Invoices with the same tuple in the same Company are two accounting documents
for one supplier invoice, which is a reconciliation failure, not a duplicate to clean up later.

`ErpNextClient.ensure_draft()` proved the absence of a match with a complete read and then created the
invoice with a POST. ADR-0016's durable idempotency store makes one logical operation safe to retry,
and ADR-0017 bound the authority to the transport, but neither can arbitrate between two *different*
actors: another platform worker under a different key, a Desk user, a REST client, or a retry after a
lost response. Two HTTP requests are two decisions, and the platform only controls the first.

A complete List is not a completeness proof either: it applies the integration principal's
permissions and the Site's permission-query conditions, so a matching invoice hidden by a User
Permission is absent from a valid empty response.

## Decision

**The customer Site's database decides who owns an identity.**

1. A Frappe app in this repository (`site_extension/finance_platform_erpnext`) owns a DocType,
   `Finance Platform Purchase Invoice Identity`, whose primary key is the SHA-256 of the
   length-prefixed identity tuple. The primary key is the uniqueness primitive: two transactions both
   insert, one commits, one is rejected. No read-then-insert, no Python lock, no advisory lock.
2. A `Purchase Invoice` `validate` hook creates the reservation inside the same transaction as the
   invoice write. It runs for Desk, REST v1, REST v2 and the app's endpoint, because all of them run
   the document lifecycle; `validate` runs after naming and before the insert, which is what lets the
   reservation name the invoice.
3. The write path is one atomic endpoint, `finance_platform.api.ensure_purchase_invoice_draft`. It
   reserves, creates, or adopts in one transaction, and its response states `created` or `existing`.
4. The platform reports `DraftResult.created` from the Site's outcome, never from the fact that its
   own idempotency callback ran.
5. The capability is versioned and probed at readiness. A Site that cannot honour it is refused before
   a write is attempted, not discovered at write time.
6. Reservations are permanent. They are not released by submit, cancel or delete, and changing an
   invoice's identity keeps the old reservation.

## Consequences

- The guarantee lives where the data does, so it holds for every writer that goes through the
  document lifecycle - including the ones the platform does not control.
- A Site now has a hard dependency: without the app, `ensure_draft` refuses. That is deliberate; a
  fallback to match-then-create would restore the race silently.
- A Site with pre-existing duplicate identities cannot install the app: the backfill refuses and names
  the documents. An operator has to resolve them first, which is the correct place for that decision.
- Direct SQL writes and database restores bypass the lifecycle and therefore the reservation. They are
  documented as unsupported rather than papered over.
- The property is unproven until the gated concurrency tests run on the target Frappe version and
  database engine. Gate C14 stays open until they do.
