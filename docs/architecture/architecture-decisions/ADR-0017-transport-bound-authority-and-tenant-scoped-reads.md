# ADR-0017: Authority is bound to the transport, and documents are read for one customer

- **Status**: accepted
- **Date**: 2026-12-11
- **Relates to**: [ADR-0016](ADR-0016-authorization-boundaries-and-durable-idempotency.md)

## Context

ADR-0016 separated the agency and customer boundaries and put every adapter call behind an
authorizer. The follow-up review found three gaps that the boundary objects alone did not close:

1. An authorizer described *who* may act, not *where* the request goes. A client bound to an agency
   authority could still be pointed at another URL, and a bound transport could be handed to a
   different principal.
2. The typed agency adapter checked the Company, but its generic transport could create and update
   documents without that check, and could reach any DocType at all.
3. A document was read with `store.get(request.document.object_key)`. The key convention was
   tenant-prefixed, but nothing at read time attributed the object to the requesting customer, and
   nothing proved the bytes were the document that had been received.

The same review found that an interrupted idempotency claim became permission to create again once its
claim expired, and that the production worker would happily start with an empty in-memory registry.

## Decision

**1. An authority names its endpoint.** Every authorizer exposes `transport_base_url`, and a Frappe
client refuses to be bound to an authority that names a different URL. A bound client cannot be
rebound: `bind_authorizer` succeeds only on an unbound client, and `ensure_authorizer` accepts the same
authority again (same boundary, Site, Company and customer) and nothing else. The agency transport
additionally accepts only an agency boundary.

**2. The agency transport is the boundary, not a convenience.** It restricts itself to the agency
DocTypes, refuses any Company-scoped write that does not name the agency's Company, and has no submit
operation at all. The typed adapter still validates its own Company; the transport check is what makes
a generic call unable to bypass it.

**3. A document is read for one customer.** `storage.read_document` attributes the key to a customer
and refuses anything that is not exactly the documented key shape, then verifies the bytes against the
receipt's digest. Every store implementation goes through it. `APInvoiceRequest` refuses a receipt that
names a different customer or process than the request, so the two identities cannot disagree in the
first place.

**4. An interrupted write stays closed.** An expired `pending` claim is not permission to create
again: reconciliation is attempted, and when it finds nothing the record moves to `uncertain` and the
write stays blocked. State changes are compare-and-set, so a stale attempt cannot overwrite a terminal
state.

**5. Composition fails closed.** A deployed worker refuses to start without a durable customer registry
rather than running on an implicit empty in-memory one, and the service account's bindings are re-read
per privileged call so they cannot go stale.

## Consequences

- A transport is now composed for exactly one boundary and one Site. Adapters that want to reuse one
  must build a new client, which is what the activity factories already do.
- The agency transport is narrower than the generic client: a new agency DocType needs to be added to
  its allowlist deliberately, and a new Company-scoped DocType needs its Company field named.
- A document read now costs one hash of the bytes. That is the price of proving the object is the one
  the receipt describes, and it happens before extraction rather than after.
- A blocked write is a visible, resolvable state rather than a silent retry. Operators will see
  `uncertain` records and must reconcile them, which is the honest cost of not duplicating an invoice.
- Deployments cannot start without a registry. That is a real prerequisite (Gate A19), not a
  configuration convenience.

## What this does not decide

It does not provide the durable customer registry, the identity provider or the durable approval store.
Those remain Gates A19, A13 and A12, and the affected operations stay refused until they exist.
