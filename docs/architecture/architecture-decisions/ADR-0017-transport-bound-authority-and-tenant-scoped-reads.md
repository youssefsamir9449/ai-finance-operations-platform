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

**2. The agency transport is the boundary, and it is one choke point, not a window.** The object that
sends is a private client whose `request()` decides everything: the route (parsed, not pattern-matched:
no RPC, no submit route, no other DocType, no traversal), the DocType, the Company filter, the query
parameters it will accept (an `or_filters` parameter is a filter dialect the Company check never sees,
so it is refused), the Company on a written document, and the Company on every returned record. That
enforcement does not depend on the caller, on a flag or on a name, so reaching the client directly is
no better than calling a typed method. The public `AgencySiteTransport` is a facade whose supported API
has no `request`, no submit and no scope-opening operation at all. An earlier version of this decision
gated the path and required a typed caller through a context manager; that was a hole, because the
gate was reachable on the object, and it is recorded here rather than quietly replaced. It refuses any
Company-scoped write that does not name the agency's Company, and it scopes its **reads** the same way:
lists and counts carry the agency's Company, a caller Company filter is checked rather than trusted,
and every returned Company-scoped record is checked against the agency's Company, because a filter is
what the platform asked for and the answer is what it got. It has no submit operation at all. The typed
adapter still validates its own Company; the transport check is what makes a generic call unable to
bypass it.

**2a. Authorization is decided where the request is built.** All three clients authorize the platform
operation their parsed route requires inside `request()`, not only in the typed methods above it: the two
agency clients, and the customer `ErpNextClient`, whose route list, submit route (tied to the configured
API version), precision method and metadata probe are named explicitly. Each boundary also declares its
own route parameter policy - one dictionary shared between boundaries meant a parameter added for one
widened the other - and a route with no declared parameters is refused. A
caller who reaches the sending method directly is decided by the same authority: a boundary that grants
nothing sends nothing, and a read grant does not authorize a write. The typed methods keep their own
authorization as the first check; the boundary check is the same authority, never a weaker one.

**2b. An update must establish ownership, and the limit of that is stated.** A Company-scoped update
reads the target document through the authorized, Company-checked path before the `PUT` and refuses a
document belonging to another Company, naming none, or unreadable; the response's Company is validated
afterwards. This is a precondition, not a lock: Frappe's REST surface has no conditional update on a
field value, so a change between the read and the write is closed only by the Site's own role
permissions (Gate A18, never inspected) and the network policy. The platform does not claim atomicity
it does not have, and an update needs read authority as well as write authority.

**3. A document is read for one customer.** `storage.read_document` attributes the key to a customer
and refuses anything that is not exactly the documented key shape, then verifies the bytes against the
receipt's digest. Every store implementation goes through it. `APInvoiceRequest` refuses a receipt that
names a different customer or process than the request, so the two identities cannot disagree in the
first place.

**4. An interrupted write stays closed, and every transition is compare-and-set.** An expired
`pending` claim is not permission to create again: reconciliation is attempted, and when it finds
nothing the record moves to `uncertain` and the write stays blocked. `complete`, `fail`,
`mark_uncertain` and `transition` all name the states they may move from, in both stores, and the writer
settles every outcome through them. Losing the race is explicit: a success whose recorded reference
matches this attempt's is returned, and anything else is refused rather than reporting a reference the
record does not hold.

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
