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
For customer `GL Entry`, this includes individual resource GETs as well as list, count and the
one-name completeness probe: each is a GL read at the request boundary. Non-GL document reads and
the non-GL metadata probe require document-read. A GL-read grant never substitutes for submit.

**2b. An update establishes ownership inside the write, not before it.** The first version of this
decision read the target document before the `PUT` and stated the residual: a read is a precondition,
not a lock, and a Company change in between was closed only by the Site's role permissions. That is
true and it is not good enough, so the path changed. A Company-scoped document is no longer written
through the resource routes: the transport refuses that route and sends one named Site-side method,
which loads it first with Frappe 15's `frappe.get_doc(doctype, name, for_update=True)`,
checks Company and document-level write permission against that same locked object, applies only the
existing allowlisted fields and saves normally. It verifies the saved Company with a locking/current
read while the row lock is still held. It does not check permission by name before locking, load a
second ordinary document, bypass permissions or commit manually. The client validates the Company in
the answer. A Site without the method refuses the update - fail closed - rather than falling back.
The implementation verifies MariaDB and InnoDB; whether the Site actually provides the lock is Gate
A18, which needs a real Site and is `BLOCKED`.

**2c. The customer Company is derived from the registry, not the invoice.** The activity resolves
the requested customer and legal-entity code through `ClientRegistry` to a `SiteBindingInfo` with
customer, Site, URL, credential reference, legal entity, Company and currency. The worker factory
copies those values into a frozen `ErpNextCompanyBinding`; the activity compares the factory result
with the independently resolved binding before using it. The `CustomerAuthorizer` and the gateway
must describe the same customer, Site, endpoint, credential reference, legal entity, Company and
currency. A mismatch or absent binding refuses the Company-scoped call. The invoice payload,
workflow signal and agent output cannot provide or override any of those values. The initial explicit
Company-scoped DocTypes are `Purchase Invoice` and `GL Entry`, not every DocType in ERPNext.

**2d. A probe is not a list, and a GL response has three distinct failure classes.** The metadata
probe is exactly one `name` field and a one-row limit; its request receives the bound Company filter,
but neither an added Company response column nor a Company field in the one-column result is
required. The GL completeness probe is a filtered one-row `GL Entry` request with the same
name-only contract and an offset, used only to detect rows beyond the count. Normal GL pages still
request and validate Company attribution. Malformed response shapes remain `GLResponseMalformed`;
a readable row with missing or foreign Company attribution is an isolation refusal surfaced as
`GLResultIncomplete`; count/page disagreement and extra rows are also incomplete results. No
malformed or unreadable response is converted to an empty set.

**2e. A complete agency pre-read is one bounded Frappe permission evaluation, not a page walk.**
The agency `list_complete`, its identity pre-reads and operation-key reconciliation call only the named
POST operation `finance_platform_staging.agency_reads.complete_read`. The Site validates its
DocType, filters and fields, then calls permission-aware `frappe.get_list()` exactly once with
`start=0`, `page_length=501` and deterministic `name asc` ordering. It accepts 0–500 visible rows
and refuses immediately when the 501st row is returned. There is no OFFSET loop, page accumulation,
second COUNT or overflow query.

Frappe 15's `DatabaseQuery.execute()` checks read permission, builds role/User Permission,
ownership/share and permission-query conditions, applies field-level read permissions and executes
the list query within this single call. This prevents those effective conditions from being rebuilt
between pages. It does not make Redis cache values, invalidations or arbitrary hook state part of the
MariaDB transaction snapshot. The existing MariaDB, autocommit-off, active request transaction,
session `REPEATABLE READ` and InnoDB prerequisites remain enforced, but they do not snapshot Redis.

Company-scoped reads also require the Site-side
`finance_platform_staging_agency_company` setting to match the transport Company. Missing or
duplicate identities, missing requested fields, foreign Company rows, malformed output, or an
unverifiable prerequisite refuse the whole operation. These are enforced code requirements, not live
evidence: A18 remains `BLOCKED` until the endpoint's actual Frappe permissions and result boundaries
are exercised on a real Frappe 15 / MariaDB Site.

Submit routes are bound to the client's configured API version. V2 uses only the v2 document submit
route and accepts no caller-supplied document body. V1 uses only `frappe.client.submit` with a
doctype/name reference. Both paths read the current Site document and validate Company ownership
before submitting; v1 discards caller-supplied document fields in favour of the read-back document.
Submission requires read/ownership plus submit authority, and a client with `SUBMIT_OPERATION =
None` has no direct or typed submit path.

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
- The customer Company binding is defense in depth derived from the trusted registry; it does not
  replace ERPNext's own role permissions, User Permissions or network controls. Company-scoped
  reads, create, update and submit are checked in the customer request boundary, but read-before-write
  is not an atomic lock. Gate A18 and real-Site/staging verification remain open.
- The metadata and GL completeness probes deliberately request only `name`; their Company filter is
  constructed from the immutable binding, not from caller data. Normal GL rows still need an explicit
  matching Company before they can reach posting verification.
- A document read now costs one hash of the bytes. That is the price of proving the object is the one
  the receipt describes, and it happens before extraction rather than after.
- A blocked write is a visible, resolvable state rather than a silent retry. Operators will see
  `uncertain` records and must reconcile them, which is the honest cost of not duplicating an invoice.
- Deployments cannot start without a registry. That is a real prerequisite (Gate A19), not a
  configuration convenience.

## What this does not decide

It does not provide the durable customer registry, the identity provider or the durable approval store.
Those remain Gates A19, A13 and A12, and the affected operations stay refused until they exist.
**2e. Customer DocTypes and operations are allowlisted, not inferred from routes.** The customer
`ErpNextClient` has one immutable `CUSTOMER_DOCTYPE_POLICY` registry. Its only initial entries are
`Purchase Invoice` and `GL Entry`; each entry names the allowed operations, required platform
authority, Company-scope flag and response/ownership checks. An unknown DocType or an operation
missing from its entry is refused before transport. A resource URL that Frappe happens to serve is
not an allowlist entry. The derived compatibility sets are views of this registry, not independent
policy sources.

`Purchase Invoice` list, GET, metadata probe and the dedicated complete-match capability use document-read; create and update use draft-write;
submit uses submit plus a Site-read ownership check. Update checks ownership before PUT and checks the
returned identity and Company afterwards. `GL Entry` list, GET, count and both name-only probe
contracts use GL-read and are read-only. GL writes and submit remain refused even if the authorizer
grants write or submit. Company attribution remains mandatory for normal GL rows; both probe
contracts retain their distinct name-only request shapes.

Typed methods call a narrow authorization hook. The customer override resolves the DocType and typed
operation through the same policy as the actual request boundary, so typed GL reads need GL-read only,
not an unrelated document-read grant. The default hook preserves generic Frappe behavior for agency
and CRM subclasses.

A future DocType needs a separately reviewed business workflow and a complete policy entry covering
operations, authorities, Company binding, response/ownership validation, and submit semantics. Neither
endpoint availability nor a grant for another DocType is sufficient. Unit tests against mocked
transports do not prove ERPNext Site permissions, User Permissions or production tenant isolation.
Gate A18 and the staging-dependent gates remain open pending real-Site verification.
**2f. Purchase Invoice create/update are Draft-only, even if the Site API user can submit.** The
customer policy uses distinct response-check entries for Draft creation and Draft update. The
boundary recursively rejects any caller docstatus key in either payload, including child rows and
even when the caller sets the value to zero. Create must return an explicit integer docstatus == 0
and the bound Company. Update first reads the current document through the same client, verifies
identity and Company, and requires the existing status to be exactly integer zero before PUT. The
PUT response must again prove identity, Company and integer Draft status. Python booleans, floats,
strings, missing values and nonzero states are not Draft.

This is required because Frappe's v15/v16 REST v1 create handlers pass request fields to
frappe.new_doc(...).insert(), while update handlers pass fields through doc.update(...) and
doc.save(). Frappe v15 REST v2 exposes its document create/update routes as well. Frappe's upstream
Document lifecycle explicitly recognises Draft-to-Submitted as a submit transition and checks Site
Submit permission. The platform boundary does not treat that Site check as a substitute for
preventing a generic WRITE operation from selecting lifecycle state. See the upstream
[Frappe v15 REST v1 handler](https://github.com/frappe/frappe/blob/version-15/frappe/api/v1.py#L40-L59),
[Frappe v16 REST v1 handler](https://github.com/frappe/frappe/blob/version-16/frappe/api/v1.py#L40-L59),
[Frappe v15 Document transitions](https://github.com/frappe/frappe/blob/version-15/frappe/model/document.py#L789-L853),
and [Frappe v16 Document transitions](https://github.com/frappe/frappe/blob/version-16/frappe/model/document.py#L1005-L1068).

The dedicated submit operation remains the only customer-platform route to request submission and
retains its submit authority and read-before-submit ownership check. The update ownership read and
PUT are still separate requests, not an atomic platform transaction. Post-response status
validation is a refusal condition, not a rollback. Site roles, User Permissions, custom hooks,
TOCTOU controls and staging gates remain unverified pending a real Site.



**2g. A permission-filtered Purchase Invoice List is not a complete duplicate search.** Frappe v15
and v16 `frappe.get_list` applies the authenticated user's permissions, and its query path also
applies configured `permission_query_conditions` hooks and permission-query Server Scripts. The
REST List endpoint uses that permission-aware path. Consequently, an empty response can mean that a
matching invoice is hidden from the integration principal, not that the Company contains no match.
Adding the immutable Company filter, asking for extra columns, requesting another List page or
asking for a List count does not establish visibility beyond those same filters. `frappe.get_all`
explicitly bypasses normal permission checks and is not an acceptable generic replacement.

The platform therefore chooses the mandatory Site-capability direction. `ErpNextClient` supports
only the narrow `finance_platform.api.find_purchase_invoice_matches` contract, bound to the
registry-derived Company and exact Supplier invoice number/Supplier identity. The platform allowlist
adds one `Purchase Invoice` match operation under document-read; it does not enable another
DocType or generic RPC. The Site method must independently authorize the exact integration principal
and a dedicated role, enforce a Site-configured Company allowlist, query only the matching
`Purchase Invoice` identity, and return only its name, Company and lifecycle status with a versioned,
explicit complete-result attestation. The detailed Site app and response contract are in
[the Purchase Invoice match extension specification](../../integrations/erpnext-purchase-invoice-match-extension.md).

The repository does **not** contain that Frappe app, and no customer Site has been contacted or
verified. The platform's adapter contract and fake-Site tests do not install or attest the capability.
When the endpoint is absent, denied, unprobed, unsupported, incomplete or malformed, the lookup
refuses and no new Purchase Invoice POST is sent. A complete no-match response is the only result
that reaches the existing durable idempotent create path. An existing candidate is still re-read via
the same authorized client and must prove identity, Company and exact integer Draft status; multiple
matches or any non-Draft result refuse. A refused lookup settles a newly claimed idempotency record as
failed; an existing uncertain operation cannot be blindly retried, and a previously succeeded
operation still receives fresh identity/Company/Draft validation.

This decision closes the specific risk that permission-filtered visibility is mistaken for no match.
It does not make the read and following POST atomic: another writer can create the same business
identity between those requests. That time-of-check/time-of-use window still requires a Site-side
uniqueness/locking strategy and a real Site test. The new Site capability, role, Company allowlist,
hidden-row visibility behavior, and any race-control mechanism remain unverified. No release gate
(including A18, A12, A13, A19, C10, C11 or C12) is closed by the platform-side tests.
