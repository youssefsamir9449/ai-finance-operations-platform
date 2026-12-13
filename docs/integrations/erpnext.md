# ERPNext integration contract

Upstream: `frappe/erpnext`, pinned for the Agency Site at commit
`316a03a7b660b672b40f23c75c920128a924669e` (`version-16`, ERPNext `16.63.0`), licence GPL-3.0.
Consumed over its HTTP API. No source code copied.

The HTTP API itself belongs to the **Frappe framework**, a separate project. Its surface is
reviewed and pinned in the next section, because the submit path this adapter uses is defined there,
not in ERPNext.

## One Frappe transport, two ERPNext roles

This document covers ERPNext in both of its roles, and they are different Sites with different
owners:

| | Customer Site | Agency Site |
| --- | --- | --- |
| Whose books | One customer, one Site, one or more legal Companies (ADR-0003) | The agency's own |
| Client | `ErpNextClient` | `AgencyErpNext` over the shared `FrappeClient` |
| What the platform does there | Reads the document, creates a draft, submits after approval, reads the document and its GL back to verify the accounting effect | Creates drafts of agency `Customer`, `Quotation`, `Project`, `Task`, `Timesheet`, `Sales Invoice` and `Payment Entry`. It never submits an agency document: that goes through the approval path |
| Credentials | One service account per customer, in OpenBao under that customer's path | One integration credential for the agency Site, in OpenBao at `secret/data/platform/agency-frappe` |

The resource routes, the count route, submission and the strict envelope validation live once, in
`integrations/frappe/client.py`, and both clients inherit them. The GL contract below is specific to
`ErpNextClient` and stays there.

Agency operations are deliberately typed and narrow. Every value the platform cannot know (a naming
series, a selling price list, the receivable account, exchange rates) is supplied by the caller and
refused when missing, because inventing one would write a real document into the agency's books under
a guess. Each create is a draft; there is no submit method on `AgencyErpNext`.

## Two access paths to the same Site

ERPNext is both our system of record and the customer's accounting application (ADR-0010). Two
distinct paths reach the same Site, and they are kept separate in identity, credentials and audit.

| | Human path (customer) | Platform path |
| --- | --- | --- |
| Who | Customer users, and authorized agency staff with their own accounts | The platform, through one service account per customer Site |
| Where | The Site's native web interface, at that customer's URL | The HTTP API (`/api/resource`, `/api/v2`) |
| Authenticated by | An individual ERPNext account in that Site's user store (session login; SSO only if separately approved) | A Frappe API key/secret pair, stored in OpenBao under a customer-specific path |
| Authorized by | ERPNext role permissions plus Company-scoped `User Permission` entries | The platform gateway first (customer → Site mapping, legal entity, operation allowlist), then the same ERPNext permission layer |
| Credentials in OpenBao | **No.** Customer passwords are never platform secrets | Yes, per customer |
| Initial capability | Read-only: view records, reports, statements, permitted attachments; no create, write, submit, cancel | The operations the approved workflows need: read, create draft, submit after approval, read back |
| Audit | ERPNext's own document history and access logs | Platform evidence chain plus ERPNext document history |

The platform's gateway does **not** protect the human path. A customer's browser talks to ERPNext
directly, so ERPNext's permission layer is the only control there. The verification matrix for that
layer is `docs/security/customer-access-verification-matrix.md`.

## Role in the platform

ERPNext is the accounting system of record. One Site and one database per customer, plus one for
the agency. ERPNext owns the chart of accounts, the general ledger, journal entries, purchase and
sales invoices, payments, suppliers and customers inside the accounting environment, taxes, bank
accounts, reconciliation, accounting periods and financial statements.

The platform creates drafts, submits only after an authorised approval, and verifies the result by
reading it back. It stores no balances.

An agency `Customer` is created through `AgencyErpNext.ensure_customer` and nowhere else in the
platform: the call is keyed by the Customer's business name through the durable idempotency writer, so a
replay finds the record it created rather than a second one. `onboarding/customer_lifecycle.py` is the
one caller that ties that creation to a CRM Deal; see `docs/integrations/frappe-crm.md` for the
upstream CRM paths it has to pre-empt and for the link fields it writes.

## What was verified in the source

| Fact | Where |
| --- | --- |
| Purchase Invoice is a full document controller with validation and submit hooks | `erpnext/accounts/doctype/purchase_invoice/purchase_invoice.py` (`validate`, `before_submit`, `on_submit`), `purchase_invoice.json` (schema) |
| Journal Entry has its own submit and GL entry path | `erpnext/accounts/doctype/journal_entry/journal_entry.py` (`validate`, `submit`, `on_submit`) |
| Shared accounting controller performs GL entries and period checks | `erpnext/controllers/accounts_controller.py` |
| Test records exist for purchase invoices, so the document model is exercised upstream | `erpnext/accounts/doctype/purchase_invoice/test_purchase_invoice.py`, `test_records.json` |
| Licence is GPL-3.0 | `license.txt` |

The REST surface itself is provided by the Frappe framework (`/api/resource/<DocType>`,
`/api/method/<dotted.path>`), not by this repository. That behaviour is documented by Frappe but
was **not** verified against a running Site in this bootstrap, because no Site exists yet.

## The Frappe framework: version, API versions, submit path

| Fact | Value |
| --- | --- |
| Repository | `frappe/frappe` |
| Pinned commit | `314dec450f578db4f4cd1987b152563648b32010` (Agency Site pin on `version-16`, reviewed 2026-12-12) |
| Version at that commit | `16.65.0` (`frappe/__init__.py`) |
| Licence | MIT (`LICENSE`) |
| Python requirement | `>=3.14,<3.15` |
| Compatibility with the pinned ERPNext | ERPNext `16.63.0` declares Frappe `>=16.60.0,<17.0.0`, satisfied by `16.65.0` |

### Two API versions exist at the same time

| | API v1 | API v2 |
| --- | --- | --- |
| Base | `/api/resource/<DocType>[/<name>]`, `/api/method/<dotted.path>` | `/api/v2/document/<DocType>[/<name>]`, mounted as a submount in `frappe/api/__init__.py` |
| Read a document | `GET /api/resource/<DocType>/<name>` | `GET /api/v2/document/<DocType>/<name>` |
| Create | `POST /api/resource/<DocType>` | `POST /api/v2/document/<DocType>` |
| Update | `PUT /api/resource/<DocType>/<name>` | `PUT /api/v2/document/<DocType>/<name>` |
| Run a document method (submit, cancel) | `POST /api/method/frappe.client.submit` | `POST /api/v2/document/<DocType>/<name>/method/<method>` (`frappe/api/v2.py::execute_doc_method`) |
| Authentication | `Authorization: token <api_key>:<api_secret>` (or a session cookie) | same |
| Permissions | the calling user's role permissions and document-level rules | same, plus `doc.check_permission(...)` before the method runs (`frappe/api/v2.py::execute_doc_method`) |
| Error shape | HTTP status with a JSON body carrying `exc_type`, `exception`, and `_server_messages` for validation failures | same family |

### Submit path on the Frappe 16 baseline

The pinned Frappe 16 source still exposes `frappe.client.submit(doc)` through the v1 RPC and does
not carry the deprecation warning added on a later development line. The platform nevertheless
uses the **v2 document method by default** for ERPNext submission, while retaining the v1 RPC as an
explicit compatibility path for customer Sites whose configured adapter version is `v1`. The API
version is a Site-level adapter setting, not a global customer-site upgrade requirement.

## Contract implemented by this platform

Base URL `FINPLAT_ERPNEXT__BASE_URL` (one per customer Site). Auth:
`Authorization: token <api_key>:<api_secret>`, read from OpenBao per customer. Which API the
adapter speaks is `FINPLAT_ERPNEXT__API_VERSION` (`v2` by default, `v1` only for a Site that does
not expose v2). Reads use `/api/resource` in both modes: it is not deprecated and it is the shape
the verification step depends on.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Read a document | `GET /api/resource/{doctype}/{name}` | Read-back verification, existence checks |
| Create a draft | `POST /api/resource/{doctype}` | Create the Purchase Invoice draft from the approved payload |
| Update a draft | `PUT /api/resource/{doctype}/{name}` | Correct a draft before approval |
| Submit (default) | `POST /api/v2/document/<DocType>/<name>/method/submit` | Submit after approval, on a Site that exposes v2 |
| Submit (v1 compatibility) | `POST /api/method/frappe.client.submit` with `{"doc": {...}}` | Supported by the pinned Frappe 16.65.0 Site when v2 is unavailable; later Frappe development lines deprecate it for removal in v18 |
| List with filters | `GET /api/resource/{doctype}?filters=[...]&fields=[...]&limit_start=N&order_by=...` | Ordinary permission-filtered reads and paged reads of GL entries; **not** proof of complete Purchase Invoice matching |
| Complete Purchase Invoice matching | `GET /api/method/finance_platform.api.find_purchase_invoice_matches?company=...&bill_no=...&supplier=...` | Establish the complete matching set before adoption, through the required Site-side extension |
| Atomic Purchase Invoice ensure | `POST /api/method/finance_platform.api.ensure_purchase_invoice_draft` (body: `company`, `bill_no`, `supplier`, `document`) | Create the Draft or return the invoice that already owns the identity, in one Site transaction |
| Identity capability | `GET /api/method/finance_platform.api.purchase_invoice_identity_capability` | Prove at readiness that the Site reserves identities under a database key and implements the ensure contract |
| Count with filters | `GET /api/v2/doctype/{doctype}/count?filters=[...]` | Prove a paged GL read returned every row |
| GL entries for a document | `GET /api/resource/GL Entry?filters=[voucher_no, voucher_type, company]` | Verify the accounting effect, not just the document |
| Precision configuration | `GET /api/method/finance_platform.api.get_company_gl_precision?company=...&currency=...` | Resolve the Company's monetary precision, from a required Site-side extension |

The last three rows are not standard Frappe REST. They are separate, narrowly scoped Site-side
methods that must be installed on each customer Site. Their contract, the authorization they enforce
and the exact response validation are described in
[the Purchase Invoice identity extension contract](erpnext-purchase-invoice-match-extension.md). The
app that implements them now lives in this repository at `site_extension/finance_platform_erpnext`,
but **it is not installed on any Site and has not been run against a Frappe bench**; until a real
customer Site proves it, `ensure_draft()` refuses to create. The precision method remains a separate
requirement described in [the precision extension contract](erpnext-precision-extension.md).

### The customer Site's request boundary

`ErpNextClient` is the client a customer Site is read and written through, and it decides at the
request boundary what it will send - the same shape as the agency transport, on the routes a customer
Site legitimately needs:

| Route | Method | Required operation | Parameters |
| --- | --- | --- | --- |
| `/api/resource/{DocType}` | GET | `erpnext.read_document` for non-GL types; `erpnext.read_gl` for `GL Entry` | `filters`, `fields`, `limit_page_length`, `limit_start`, `order_by` |
| `/api/resource/{DocType}/{name}` | GET | `erpnext.read_document` for non-GL types; `erpnext.read_gl` for `GL Entry` | none |
| `/api/resource/{DocType}` | POST | `erpnext.create_draft` | none |
| `/api/resource/{DocType}/{name}` | PUT | `erpnext.create_draft` | none |
| `/api/v2/doctype/{DocType}/count` | GET | `erpnext.read_gl` | `filters` |
| `/api/v2/document/{DocType}/{name}/method/submit` | POST | `erpnext.submit_document` | none, and only on a v2 client |
| `/api/method/frappe.client.submit` | POST | `erpnext.submit_document` | none, and only on a v1 client |
| `/api/method/finance_platform.api.get_company_gl_precision` | GET | `erpnext.read_gl` | `company`, `currency`, `field` (debit or credit) |
| `/api/method/finance_platform.api.find_purchase_invoice_matches` | GET | `erpnext.read_document` | exactly `company`, `bill_no`, `supplier`; Purchase Invoice only |
| `/api/resource/{DocType}` | GET, metadata probe | `erpnext.read_document` for non-GL types; `erpnext.read_gl` for `GL Entry` | exactly `fields=["name"]` and `limit_page_length=1` |

Everything else is refused before a request is built: an arbitrary `/api/method/...` RPC, the submit
route of the other API version, a `DELETE`, a traversal, an absolute or protocol-relative URL, a
parameter the client does not declare, and a `filters` or `fields` value that is not a JSON list. The
v1 compatibility submit reads the document first, so it needs the read operation as well as the submit
one. The typed methods authorize as well; the boundary check is the same authority checked again where
the request is actually built.

The precision method is authorized as a GL read, not a document read: it exists to verify an accounting
effect, and a caller that may read documents should not thereby be able to read the precision
configuration.

The GL completeness probe is a separate one-row, name-only `GL Entry` list query with its approved voucher/Company filters and an offset; it requires `erpnext.read_gl`, and is not the metadata probe.

### Registry-derived Company binding

The customer Company boundary is not inferred from an invoice. `APInvoiceActivities._binding()`
resolves the requested customer and legal-entity code through the trusted `ClientRegistry`, then
builds `SiteBindingInfo` from the registry's Site name, base URL, credential reference, legal-entity
code, Company name and currency. The worker's customer factory copies those values into the frozen
`ErpNextCompanyBinding` with `from_site_binding()`. Before using the client, the activity compares
the factory's complete binding to the independently resolved expected binding. A factory that
returns an unbound or differently bound client is refused. The worker also resolves the customer
credential from that same registry record and checks that its endpoint and secret reference agree.

`CustomerAuthorizer` is bound to that same customer, Site, endpoint, credential reference, legal
entity, Company and currency; the gateway re-resolves the registry mapping on each authorization.
The request boundary refuses to bind a customer authority whose identity does not match the
immutable Company binding. The invoice payload, workflow signal and agent output may describe the
transaction, but none can select or replace the Company, Site, endpoint, legal entity or credential.

The explicitly Company-scoped DocTypes in this workflow are `Purchase Invoice` and `GL Entry`.
This is an allowlist, not an assumption that every ERPNext DocType carries a `company` field.
For these two types, the boundary enforces the bound Company on list and count filters; normal list
reads also fetch and validate Company attribution. This Company filter is an isolation constraint,
not proof that a permission-filtered result is complete. A single-document read, create, update and
submit are checked against the same Company. Create requires the Company in the outbound document
and validates the response. Update reads and validates ownership before `PUT`, refuses a Company
change, and validates the response. Submit reads and validates the current document before the
version-specific submit route. Precision reads require the exact bound Company and currency.

### Complete Purchase Invoice matching is a separate capability

Frappe `get_list` and the REST List route apply the integration principal's read permissions and
Site-side permission-query conditions. An empty result therefore means only that no matching rows
were visible to that query; it does not prove that no matching invoice exists in the Company. A
count or another page applies the same visibility filters and cannot repair that omission.

`ensure_draft()` consequently does not use the normal List API for its business-identity pre-read.
It calls `finance_platform.api.find_purchase_invoice_matches`, a versioned, narrowly scoped Site-side
extension. The platform passes only the immutable bound Company, supplier invoice number and Supplier
name. The method must enforce the authenticated integration principal, a dedicated role and a
Site-configured Company allowlist before its one-purpose complete query; it must return the exact
versioned contract documented in
[the extension specification](erpnext-purchase-invoice-match-extension.md). The Site-side app is
not present in this repository and no customer Site has been verified. Until it is installed and its
response is proven, missing, denied, incomplete or malformed lookup results refuse before create.

A complete no-match response is the only pre-read result that allows the write, and the write is no
longer a generic create POST. It is one call to `finance_platform.api.ensure_purchase_invoice_draft`,
which decides inside a single Site transaction whether the identity is created or already exists.
The Site's identity reservation - a DocType whose primary key is the SHA-256 of the exact
`(company, bill_no, supplier)` tuple - is what prevents a second invoice; the complete-match read is
now only an adoption step that avoids a pointless write. Every path that returns an existing or newly created Purchase Invoice to the caller proves all
of the following against the actual document returned by the Site:

- exact `doctype == "Purchase Invoice"`;
- exact document `name` matching the selected or recorded remote reference;
- `company` equal to the immutable registry-derived Company;
- `bill_no` exactly equal to the current logical operation's expected supplier invoice number;
- `supplier` exactly equal to the current logical operation's expected ERPNext Supplier document name;
- exact Python integer `docstatus == 0`.

For candidate adoption, the complete-match endpoint's echoed identity and candidate row only identify
a candidate. The adapter re-reads the document through the same authorized client, then checks the
actual `bill_no` and `supplier` values in addition to DocType, name, Company and Draft status. The
returned identity values are compared exactly: no trimming, case-folding or normalization makes a
mismatch acceptable. Missing, empty, non-string or different values refuse adoption.

A previously completed idempotency key is not an exception. The adapter performs a fresh document
read and compares both business-identity fields against the current operation before returning the
recorded document. A key whose recorded document belongs to another supplier invoice or Supplier
remains recorded as succeeded, but the wrong document is not returned and the key is never reset.

The create response receives the same identity validation, as well as the existing DocType/name,
Company and exact Draft checks, before a successful `DraftResult` is returned. The request boundary
performs its response-envelope, Company and Draft validation only after the HTTP client has returned
a successful POST response. If any of those checks fails, the boundary raises a retryable ambiguous
write error, so the idempotency writer records `uncertain`, not `failed`. A missing/non-JSON envelope,
missing or foreign Company, missing/malformed `docstatus`, or any non-Draft status therefore cannot be
reported as a confirmed no-write. The pre-send route, policy, Company-binding and authorization checks
remain permanent refusals and do not enter this ambiguous-response branch. Reconciliation may later
adopt the exact persisted invoice after the complete-match contract and a fresh authorized read prove
its identity; it cannot trigger a blind second create POST.

Multiple matches or any non-Draft/invalid row refuse. Previously uncertain idempotency records are
not converted into new create attempts. This closes the permission-filtered-visibility gap and the
fresh-read identity mismatch in the platform decision path.

It also closes the race between the lookup and the write, because the write no longer depends on the
lookup: two independent platform requests, or a Desk user and a platform request, cannot commit two
Purchase Invoices with one identity once the Site app is installed, since the second reservation
insert fails on the primary key and the losing transaction reads the winner. `DraftResult.created` is
read from the Site's own `outcome`, so a request that lost the race reports `created=False` even
though its idempotency callback ran.

What that sentence cannot claim yet: the app is not installed on any Site, and no database-backed
concurrency test has run against a Frappe bench. Until `tests/integration/test_purchase_invoice_identity_concurrency.py`
passes on the target Frappe version and engine, the race is closed in code and unproven in practice,
and release gate C14 stays open.

Two one-column probes are deliberately different from a normal list. The metadata probe is exactly
`fields=["name"]` and `limit_page_length=1`, with no caller query parameters beyond those two; the
boundary adds the trusted Company filter, but does not append `company` to the response fields or
require a Company field in the returned name-only row. The GL completeness probe is a one-row
`GL Entry` query with the approved voucher and Company filters and an offset; it also requests only
`name`. Its result is used only to detect a row beyond the counted range, not consumed as an owned
GL record. Normal GL pages still request Company and reject any row with missing or foreign
Company attribution. GL list/probe/count requests are authorized as GL reads at the request
boundary, not merely as ordinary document reads.

Malformed GL response envelopes and row shapes remain `GLResponseMalformed`; a structurally
readable GL row whose Company attribution is absent or foreign is an isolation failure translated
by the typed GL adapter to `GLResultIncomplete`, so it cannot be consumed by posting verification.
Pagination/count disagreement, an extra row beyond the count, and an unreadable completeness probe
also fail as incomplete. None of these cases is converted to an empty result.

The submit route is tied to the configured API version. A v2 client accepts only the v2 document
submit route and no caller-supplied document body; a v1 client accepts only
`frappe.client.submit` with a document reference. In either case the client reads the current Site
document under the same Company boundary and uses that read-back document, not caller-supplied
fields. Submission requires both document-read/ownership and submit authorization. A client with
`SUBMIT_OPERATION = None` cannot submit through either direct or typed paths.

Ownership reads before update or submit are preconditions, not locks. A change at the Site between
the read and write is a time-of-check/time-of-use window; only the customer's actual ERPNext
permissions and deployment/network controls can close that window. All checks described here are
unit-tested against mocked transports. No real customer Site has been tested, so Site permissions,
atomic isolation, deployment and tenant isolation remain unverified; Gate A18 and the staging
verification gates remain open.


### The agency transport's own surface

The agency Site has a second, narrower client: `AgencySiteTransport`, the transport `AgencyErpNext`
drives. It is not the generic client with a flag; it is a separate boundary (ADR-0017), and the
following are refused by the transport itself, before a request is built:

| Refused at the transport | Because |
| --- | --- |
| Any DocType outside the agency set (`Customer`, `Quotation`, `Project`, `Task`, `Timesheet`, `Sales Invoice`, `Payment Entry`) | A generic call cannot reach a DocType the agency operations do not use |
| Any route other than those DocTypes' `/api/resource` routes and their v2 count | The route is parsed, not pattern-matched: an `/api/method/...` RPC, the v1 or v2 submit route, an encoded or traversing path, a `DELETE` and another DocType's route are refused before a request is built |
| Any query parameter the boundary does not understand | Each route has an allowlist (`filters`, `fields`, `limit_page_length`, `limit_start`, `order_by` for a list; `filters` for a count; none for a single read or a write). A parameter the boundary cannot reason about - `or_filters` above all - is refused rather than forwarded |
| A Company-scoped create that does not name the agency's own Company | The Company belongs to the transport, not to the caller |
| A `PUT` to a Company-scoped document, whatever it carries | The REST update path is closed for these DocTypes. A pre-read followed by a `PUT` leaves the document's Company unestablished at the moment of the write, and Frappe offers no conditional update on a field value, so the update goes through one Site-side method instead: `finance_platform_staging.company_update.conditional_update` |
| A Company-scoped update whose target belongs to another Company, names none, or cannot be read | The Site-side method locks the document, reads the Company that lock protects, and refuses a foreign or unattributed document inside the same transaction; the platform validates the Company in the answer |
| A Company-scoped update on a Site that does not have the method | The update is refused. There is no fallback to the unlocked path, so a Site without the extension cannot write these documents at all - the operational constraint is reported, not absorbed |
| A conditional-update payload that names `company`, `name`, `owner`, `modified`, or a field outside the allowlist | Refused before the request is built, and again on the Site |
| Any route the bound authority does not grant | The parsed route's operation is authorized inside `request()`, so a direct call is decided by the same authority as a typed one |
| A read of a Company-scoped record that belongs to another Company, or that names none | The record's Company is checked after the answer arrives, so a Site that ignores the filter cannot hand back a foreign row |
| A caller Company filter that differs from the agency's, or that would loosen it (`!=`, `like`, `in`, `>`) | The filter is checked rather than trusted |
| Any submit | `SUBMIT_OPERATION = None`: there is no submit operation to call |

`find_documents` and `count_documents` add the agency Company to the filters themselves. When a caller
asks for specific fields and does not ask for `company`, the field is fetched for the check and removed
again, so the caller gets what it asked for and the check still happened. This is the platform refusing
to be the thing that widens the Site's own permissions, not a replacement for them.

## A page is not a set

A validated page is not a complete set. The adapter still has two distinct operations, and
they are not interchangeable:

| Read | Claims | Use it for |
| --- | --- | --- |
| `list_page(doctype, filters, fields=..., limit=..., limit_start=...)` | one page, nothing about the rest | a screen, a preview, a bounded page a caller genuinely wants |
| `list_complete(doctype, filters, fields=...)` | every matching row, or a refusal | any decision that depends on the set: adopting an existing record, deciding a record is absent, counting |

`list_complete` no longer performs a count-and-page walk over separate HTTP requests.
It calls exactly one named POST endpoint,
`finance_platform_staging.agency_reads.complete_read`, and the platform has no fallback to the old
multi-request algorithm. The Site validates the fixed agency DocType allowlist, filter operators and
fields against Frappe metadata, then invokes permission-aware `frappe.get_list()` exactly once with
`order_by="name asc"`, `start=0` and `page_length=501`. The accepted maximum is fixed at 500;
501 or more visible rows cause immediate refusal. There is no OFFSET pagination, page accumulation,
second COUNT or overflow query.

Frappe 15's `get_list()` delegates to `DatabaseQuery.execute()`, which checks read permission,
builds role/User Permission, owner/share and permission-query conditions, applies field-level read
permissions, and executes the bounded list query. One invocation prevents page-to-page rebuilding of
those effective conditions. It does not snapshot Redis caches, invalidations or arbitrary permission
hook state inside MariaDB. Those inputs are evaluated according to Frappe's normal semantics during
the single call. If field-level permissions remove a requested field, the endpoint refuses the result.

The Site retains its MariaDB, active non-autocommit request transaction, session `REPEATABLE READ`
and InnoDB prerequisites for the document and checked permission tables. For Company-scoped agency
DocTypes, the transport supplies its bound Company filter and the Site independently checks it against
`frappe.conf["finance_platform_staging_agency_company"]`. Frappe's permission-aware list API continues
to enforce the integration user's document permissions, User Permissions, shares and permission-query
conditions. No live Frappe Site or MariaDB execution has verified these requirements yet, so Gate A18
remains `BLOCKED`.


The pre-reads that decide whether a record is adopted (`ensure_customer`, `ensure_project`,
`ensure_task`, and the operation-key reconciliation) are completeness-required, and more than one match
is a refusal: the platform will not pick one of several candidates and make the duplicate permanent.

All of it lives at one choke point: the private client's `request()`, which every call passes through.
`AgencySiteTransport` itself is a facade with no `request` and no submit, so holding it does not give a
caller a raw path or a window to open; reaching the private client directly gets the same checks, not
fewer. What no Python-level design can stop is code in the same process that reaches `HttpAdapter.request`
or the `httpx.Client` underneath it; the controls that hold there are the Site's own permissions
(Gate A18) and the network policy in front of the Site.

## Posting verification (the part that matters)

A stored external id is not proof of posting, and a balanced journal is not proof of a correct one.
After a submit call the platform performs a read-back and then verifies the accounting effect:

1. `GET` the document. `docstatus` must be `1` (submitted).
2. The approved snapshot is compared against the document's own projection: company, supplier,
   bill number and date, posting and due dates, currency and conversion rate, payable account,
   purchase order, project, every item's quantity, rate, amount, expense account, cost centre and
   project, and every tax row. A difference in either direction stops the process.
3. The Company's monetary precision is resolved from the Site (see below). If it cannot be, the
   posting is not verifiable and is not reported as verified.
4. Every `GL Entry` for the voucher is read, with every field the expected-effect contract uses, and
   the complete set is compared against the postings the approved snapshot implies: account, side,
   amount, party type and party, cost centre and project, merged the way ERPNext merges them.
5. Only then is the operation recorded as posted, with the document name, the GL entry names, the
   precision used, the tolerance applied and the correlation id.

Any failure produces a verification with `verified = false` and the reason, and the process stops in
a state that requires human attention. It never reports success on the basis of the submit response
alone, and it never reports success on a set it could not read in full.

### The GL Entry field contract

`domain/gl.py` holds one list, `GL_ENTRY_FIELDS`, and the adapter requests exactly that list:

```
name, voucher_type, voucher_no, company, posting_date,
account, account_currency, debit, credit,
debit_in_account_currency, credit_in_account_currency,
debit_in_transaction_currency, credit_in_transaction_currency,
transaction_currency, transaction_exchange_rate,
party_type, party, cost_center, project,
against, against_voucher, against_voucher_type, due_date, is_cancelled, is_opening
```

Every one of those fields exists on the pinned GL Entry doctype
(`erpnext/accounts/doctype/gl_entry/gl_entry.json` at `58f9eef4`); `name` is the doctype's own
naming-series column rather than a row of its `fields` table. A field that did not exist on the
pinned version would have to be removed from the list and the contract narrowed in writing: the
adapter never substitutes an empty value for a field it could not read, because an empty string
verifies as easily as a correct one.

**Required on every row** (`REQUIRED_ENTRY_FIELDS`): `voucher_type`, `voucher_no`, `company`,
`account`, `debit`, `credit`, `is_cancelled`. A row that omits one of them cannot be attributed to a
voucher, a Company or an account, so it fails verification instead of matching on a wildcard.

**Required only in context.** `party_type`/`party` are required where the expected posting carries a
party (the payable row: `party_type = Supplier` and the exact approved supplier), and legitimately
blank on an item expense row. `cost_center` and `project` are required where the expected posting
carries them. The comparison is per accounting key, so a blank dimension where one was approved
produces both a missing posting and an unexpected one.

**Never ignored.** A field the contract does not model on an incoming row fails the verification
rather than being dropped. That is how `remarks`, a new Frappe field or a dimension the platform
does not model gets noticed instead of silently changing what was compared.

### Establishing completeness of a GL read

Both the count and every page carry the **same three filters**: `voucher_no` equals the expected
voucher, `voucher_type` equals `Purchase Invoice`, and `company` equals the expected Company. They
are passed explicitly from the verification path, so a row belonging to another document type or
another Company can be neither counted nor returned, and a missing filter refuses before any request
is made rather than becoming an unfiltered read.

The count comes from the framework's supported v2 route:

```
GET /api/v2/doctype/GL Entry/count?filters=[["voucher_no","=","PI-0001"],...]
-> {"data": 3}
```

The v1 `frappe.client.get_count` RPC remains present in the pinned Frappe 16.65.0 source, but
this adapter does **not** use it or fall back to it. It uses the v2 count route above. Later Frappe
development lines deprecate the v1 RPC for removal in v18. The adapter reads only the `data` envelope,
and a `message` envelope, a null, a boolean, a string, a negative number or a missing key all fail closed.

A count alone cannot prove a set is complete in either direction, so the adapter:

1. reads the count and refuses anything above `GL_MAX_ENTRIES` (2000);
2. walks `/api/resource/GL Entry` with `order_by=name asc` and `limit_start` until the counted rows
   have arrived, refusing an empty page, a duplicate entry name or a row without a requested field;
3. probes **one row past** the counted range with the same filters, and reads that answer strictly:
   an empty list means the count was complete, one named row means it was not, and anything else
   (a null, a missing key, a non-list, a row without a usable name, or more rows than the one that
   was asked for) is refused as malformed rather than read as "no extra row";
4. re-reads the count and requires it to equal the first one.

A malformed response is never converted into an empty one. Every list read must be an object body
with a `data` list of object rows, so `{"data": null}`, a bare `{}`, `{"data": {}}` or a list of
non-objects fails closed instead of looking like a voucher with no entries. A refused read is a
failed verification with the reason, never an empty or partial success, and the 2,000-row ceiling is
never raised to make a set fit.

### Monetary precision

Precision is resolved by reproducing the framework's own precedence, not by approximating it. From
`frappe/model/meta.py::get_field_precision` and `get_precision_from_currency_format`, with
`frappe/utils/data.py::get_currency_precision`, `frappe/defaults.py` and
`frappe/database/database.py::get_default`:

| Order | Input | Note |
| --- | --- | --- |
| 1 | The DocField's explicit `precision` | Wins over everything else |
| 2 | The global `currency_precision` DefaultValue | A configured `0` is a real precision; a missing value is not the same as zero |
| 3 | The global `number_format` DefaultValue | Used when there is no override |
| 4 | `System Settings.use_number_format_from_currency` | Decides whether the Currency's own format is used |
| 5 | `Currency.<code>.number_format` | Used when the setting is on and the format is non-empty |
| 6 | The global `number_format` | Used when the setting is off, or the Currency format is empty |
| 7 | `NUMBER_FORMAT_MAP` | The closed format-to-precision table at the pinned commit |

GL Entry's `debit` and `credit` are Currency fields with options
`Company:company:default_currency`, and neither carries an explicit `precision` in the pinned
metadata, so the relevant currency is the **Company's default currency**, not the invoice currency.
That metadata is checked on every resolution rather than hardcoded: an explicit DocField precision
would win, and the response identifies the field whose precision was resolved. A test pins the
eleven-format table against a fixture taken from the pinned `NUMBER_FORMAT_MAP`, and an unknown
format fails closed.

`Currency.smallest_currency_fraction_value` is **not** part of this resolution. The framework uses it
in a separate rounding path; here it is supplementary metadata in the evidence, it never determines
the precision, and a disagreement never invalidates a legitimate global override.

The resolved precision is passed explicitly into the deterministic contract, quantizes expected and
actual amounts alike, sets the tolerance to exactly one minor unit (0.01, 1 or 0.001), and is
recorded in the evidence with its resolution path, source and the field metadata, so a verification
can be reproduced. Anything that cannot be resolved, or where the Site's own answer disagrees with
the configuration it reported, fails closed: the platform does not fall back to two decimals.

**Where the inputs come from.** Not from ordinary resource reads. `DefaultValue` is a child table
with no standalone read permission, and `System Settings` grants its read permission to System
Manager, which the integration account must never hold. The configuration therefore arrives from a
dedicated Site-side method, `finance_platform.api.get_company_gl_precision`, restricted to a
dedicated role. That method is a **required Site extension**, not part of standard Frappe REST, and
it is not installed on any Site yet. See
[the precision extension contract](erpnext-precision-extension.md).

### Cancelled entries

A cancelled row is never dropped and never counted as an expected posting. For a **submitted**
voucher it is an integrity anomaly and fails verification, because in the pinned source cancelling a
voucher cancels the document: `make_reverse_gl_entries` sets `is_cancelled = 1` on the voucher's own
entries (non-immutable ledger) or posts reversal rows that carry `is_cancelled = 1`, and either way
`docstatus` becomes `2`. A submitted document with a cancelled row therefore does not describe one
posting.

What the supported workflow refuses, and why:

| Case | Behaviour |
| --- | --- |
| Submitted invoice, no cancelled rows | Verified against the expected effect |
| Submitted invoice with an `is_cancelled = 1` row | Refused: integrity anomaly |
| Cancelled document (`docstatus = 2`) | Refused: not submitted |
| Reversal entries from a cancellation | Only exist on a cancelled voucher, so refused with it |
| Amended document | Refused as an unsupported setting (`amended_from`) |

Returns, stock, withholding, discounts and write-offs remain fail-closed as before.

## Posting lifecycle, actor recording and reconciliation hooks

Verified at the pinned commits:

| Fact | Where |
| --- | --- |
| `submit` and `cancel` are distinct permission types; `submit` additionally requires `meta.is_submittable` | `frappe/permissions.py` (ptype list, `has_permission`) |
| Document actions check the corresponding permission server-side, on the UI and API paths alike | `frappe/model/document.py`, `frappe/api/v2.py::execute_doc_method` |
| Submitting runs the document's `on_submit` hook; cancelling runs `on_cancel` | `frappe/model/document.py` (`run_post_save_methods`) |
| A Purchase Invoice creates its GL entries in `on_submit` and reverses them in `on_cancel` | `erpnext/accounts/doctype/purchase_invoice/purchase_invoice.py` (`on_submit` → `make_gl_entries`, `on_cancel` → `make_gl_entries_on_cancel`) |
| A `GL Entry` carries `voucher_type`, `voucher_no`, `voucher_detail_no`, `company`, `account`, `debit`, `credit`, `account_currency`, `party`, `cost_center`, `project`, `against_voucher_type`, `against_voucher`, `is_cancelled`, `posting_date`, `fiscal_year` | `erpnext/accounts/doctype/gl_entry/gl_entry.json` |
| An amended document points back at its original | `frappe/model/document.py` (`amended_from`, validated on insert) |
| Frappe records the document's owner, `modified` timestamp and version history per document | document fields and the Version log |

**What this does not give us.** Frappe records *that* a document was submitted and by whom, but it does
not tell us whether the submission came from our workflow or from a person in the UI. Document hooks and
events are useful for prompt observation, and they are not a completeness guarantee: a missed event, a
failed receiver or a direct database-level change leaves no reliable trace. That is why ADR-0011 pairs
event-driven observation with a periodic sweep of ERPNext's own documents and GL entries.

## Idempotency

ERPNext has no idempotency header, so the platform keeps the record itself.

**What is implemented.** Every draft the platform creates goes through
`finance_platform.domain.idempotency.IdempotentWriter` and a durable store
(`storage/sql_idempotency.py`, with the same DDL in `migrations/0001_external_operations.sql` for the
Postgres deployment):

- a stable key per logical write — the supplier invoice's business identity for a customer draft,
  the record's own identity for an agency `ensure_*` call, and an explicit key for an agency
  commercial document;
- a payload fingerprint, so the same key with a different payload is a **conflict** rather than a
  second document;
- a primary key on the idempotency key, claimed in one write transaction, so two concurrent attempts
  cannot both create;
- a stored remote document name, so a replay returns the document the first attempt created even
  after a restart;
- an `uncertain` state for a create whose response was lost or timed out. An uncertain operation is
  **not** retried: it is reconciled against the Site, or it blocks until a human reconciles it;
- **interrupted claims stay closed.** A record left `pending` by a process that died is not permission
  to create again when its claim expires. The next attempt reconciles; if reconciliation finds nothing,
  the record moves to `uncertain` and the write stays blocked, because a lookup that returns nothing is
  not proof that the Site did not create the document;
- **compare-and-set on every transition.** `complete`, `fail`, `mark_uncertain` and `transition` all
  name the states they may move from, in the durable store and in the in-memory one alike, and the
  writer settles every outcome through them: a success, an adopted document, a permanent failure, a
  retryable failure and an unknown exception. A stale attempt cannot overwrite a terminal state or
  invalidate an operation another worker is running;
- **losing that race is explicit.** The writer re-reads the record. If it already reached the same
  successful outcome with the same reference, that reference is the answer. Anything else is a refusal
  (`OperationInProgress`): a reference this attempt produced is never reported unless it is the one the
  record holds, because reporting it would hand the next replay a document the record does not own
  while a second document sat on the Site. A failure this attempt saw is still raised, and the record
  stays with whoever settled it first.

The pre-read by supplier invoice number is still there, but as an *adoption* step inside the record:
it can recognise a draft that already exists, and it is not what makes the write safe.

**What is not implemented, and is therefore not claimed.** A local record cannot stop a duplicate on
the Site when the process dies between the Site's create and the local confirmation. Closing that
needs the Site to carry the platform's key, which stock ERPNext does not do:

- **Prerequisite:** a custom field `platform_operation_key` (Data, unique) on `Purchase Invoice` and
  on the agency DocTypes the platform creates, added by the Site administrator as part of the
  deployment. The adapter checks for it with `supports_field` and only sends it when the Site can
  accept it.
- **What the field does and does not give.** It gives the platform a way to *look a document up* by
  its own key, which is what makes reconciliation possible. It is not a database uniqueness guarantee
  and the platform does not treat it as one: a field exists whether or not it is indexed uniquely, and
  whether the Site enforces uniqueness under concurrent inserts cannot be established through the REST
  surface the platform uses. A Site that needs the stronger guarantee must add a unique index as well,
  and even then the platform keeps its own record as the authority for what it has attempted.
- **Without that field,** an ambiguous create stays uncertain and is not retried automatically. The
  platform prefers a blocked operation to a duplicate invoice.
- No claim is made that this field exists on any real Site: none has been inspected.

### The Customer Organization identity field

An agency `Customer` is identified by the CRM Organization it belongs to, never by its display name:
two Organizations may share a name, and a lookup by name can return the wrong one. The identity is a
custom field the Agency Site administrator adds as part of the deployment.

| Property | Value |
| --- | --- |
| DocType | `Customer` |
| Fieldname | `platform_crm_organization` |
| Label | CRM Organization |
| Fieldtype | `Data` |
| Unique | **yes.** The unique index is what makes two Customers for one Organization impossible rather than unlikely, and it is the final control under concurrent creation |
| Read only | no: the platform writes it once, when it adopts a Customer created before the field existed |
| Hidden, no copy | yes: hidden on the Customer form and excluded from copy, so a duplicated Customer cannot carry another customer's identity |

What it holds is the CRM Organization's **document name** (`CRM Organization.name`), not its
`organization_name` display name.

Readiness: `AgencyErpNext.customer_organization_identity_supported()` probes the field with
`supports_field`, and both `find_customer_by_organization` and `ensure_customer` refuse when it is
missing - an Agency Site without the field cannot onboard a customer at all. The platform does not
create the field itself: it does not write DocType metadata.

What the platform cannot establish through the REST surface is whether the Site actually enforces the
unique index under concurrent inserts. That is a deployment prerequisite and part of the disposable
Site acceptance run, not something this repository assumes.

### The Customer Contact identity field

An Individual Customer - a person who is the legal party, not someone's employee - is identified by the
CRM `Contact` record the Deal's single primary row names, never by a person's name or email address:
those are display values two people can share, and a legal identity must be a record. The identity is
a second custom field the Agency Site administrator adds as part of the deployment, with the same
properties as the Organization field:

| Property | Value |
| --- | --- |
| DocType | `Customer` |
| Fieldname | `platform_crm_contact` |
| Label | CRM Contact |
| Fieldtype | `Data` |
| Unique | **yes**, for the same reason as `platform_crm_organization`: the index is the final control against two Individual Customers for one person, however many Deals carry the Contact |
| Read only | no: the platform writes it once, when it adopts an Individual Customer created before the field existed |
| Hidden, no copy | yes: hidden on the Customer form and excluded from copy, so a duplicated Customer cannot carry another person's identity |

What it holds is the framework `Contact` document's **name**, not `first_name`, `last_name` or an email
address. The Customer type is part of the identity contract: an Organization identity creates and
adopts only `Company` Customers, a Contact identity only `Individual` ones, and a Customer whose type
disagrees is refused rather than adopted.

Readiness: `AgencyErpNext.customer_contact_identity_supported()` probes the field, and both
`find_customer_by_contact` and `ensure_customer(..., crm_contact=...)` refuse when it is missing - an
Agency Site without the field cannot onboard an individual customer at all. As with the Organization
field, the platform does not create the field and cannot prove the Site enforces the index; that is a
deployment prerequisite verified by the disposable Site acceptance run.

### The native CRM Customer-creation gate

ERPNext's own `CRM Settings` single - not the CRM app's `ERPNext CRM Settings` - carries the gate the
platform relies on to be the only Customer creation authority. At the pinned revision every native CRM
creation path (`CRM Deal.on_update`, `Sales Order.before_validate`, and the whitelisted Sales Order
form lookup) funnels into `erpnext.crm.frappe_crm_api.create_customer`, whose first statement is
`validate_frappe_crm_sync()`: it throws while `CRM Settings.enable_frappe_crm_data_synchronization`
is clear, before the same-site shortcut, so it governs the Agency Site too. The gate's pinned default
is clear; `deploy/agency-site/provision.sh` closes it, commits it, re-reads the persisted value and
refuses to enable the CRM integration unless it is exactly zero, and
`deploy/agency-site/validate.sh` fails a Site where it is set.

The platform reads the gate at runtime through the agency transport's resource route
(`/api/resource/CRM Settings/CRM Settings`) - no RPC - and `CRM Settings` is a **read-only DocType**
on that transport: `AgencyErpNext.native_crm_customer_creation_blocked()` is the typed reader, and a
create or update to `CRM Settings` through the transport is refused at the request boundary, so a
caller cannot flip a Site-wide switch with the platform's own credential. The answer is fail-closed: a
`CRM Settings` document without the field is a Site the platform cannot reason about, and it is
refused rather than assumed safe.

### Customer creation and the unique-identity race

`AgencyErpNext.ensure_customer` is the platform's one Customer creation authority. It takes exactly
one legal CRM identity - `crm_organization` for a Company Customer or `crm_contact` for an Individual -
and derives the Customer type from it, so the type can never disagree with the identity. A Customer is
exactly one kind of legal party: every verification of an adopted Customer requires the identity field
of the other kind to be empty, and a record carrying both is refused rather than adopted with its
conflict still on it. Creation is
keyed on the identity (`agency:customer:organization:<name>`, `agency:customer:contact:<name>`) and
runs through the durable writer; every adopted Customer is verified against its own record (identity
field and Customer type) before it is returned, including a reference the durable writer replayed or
reconciled.

### The originating Deal and its atomic claim

`Customer.crm_deal` - the CRM app's own custom field for the Deal a customer came from - names an
immutable origin once it is written. The platform establishes it through
`AgencyErpNext.claim_customer_origin(customer, deal)`, which sends one POST to the staging
extension's `finance_platform_staging.customer_origin.claim_origin` endpoint: a Site-side transaction
that row-locks the Customer, checks the integration user's write permission against the locked
document, writes the field only when the locked row holds no origin, and answers with the persisted
value. Two concurrent provisioning requests for one legal identity therefore produce one origin and
one winner; the loser adopts the winner after independently verifying its legal identity, and an
origin can never be replaced. The endpoint is one of the three named RPC paths the agency transport
may send, and it takes exactly a customer name and a Deal name - it cannot write any other field,
DocType or document. A Site without the staging extension refuses the assignment outright: the
platform never falls back to a pre-read followed by a PUT, because that is the race the endpoint
exists to close - and a Site whose Customer lacks the `crm_deal` field, or whose capability probe
cannot be taken, is refused before a single record is changed, so no Customer is created that the
platform could never link to its origin. A timeout is reconciled by reading the persisted field
first; only a field the read proved still empty is claimed once more, which cannot double-assign
because the operation itself refuses to overwrite. The extension is a locked, checksum-verified
component of the Agency Site (see `deploy/agency-site/README.md`); the claim itself has not run on
a real Site in this environment. That is the self-hosted MariaDB race test's job, dispatched
through the `site-extension` workflow as the acceptance path in that README describes.

The create failure handling is deliberately narrow. Only the Site's validation refusal (HTTP 417, the
class a unique-index violation raises) is even considered as the other attempt winning the
unique-identity race: the identity is re-read, the winner is verified against its own record, the
durable record is completed with the winner, and the winner is adopted. An authentication, permission,
not-found, conflict or malformed answer propagates untouched, and a 417 with no verified winner
propagates too. A create whose outcome is unknown is recorded `uncertain` and reconciled by the
operation key or the legal identity; when neither establishes the outcome the operation stays blocked
and no further create is attempted.

## What the platform never does

- Never writes to a Site other than the one bound to the customer in the client-site registry.
- Never mutates a submitted document. A correction is a reversal or amendment document.
- Never reads or stores a ledger balance as its own record.
- Never uses an ERPNext credential shared between customers.
- Never exposes the generic Frappe client through the agency adapter. `AgencyErpNext` holds a
  private transport and has no `client` property; its transport (`AgencySiteTransport`) has
  `SUBMIT_OPERATION = None`, so submission is absent from it rather than merely unauthorised. The
  generic client still exists for the customer Site paths, where an authorized activity uses it.

## Verification status

Four states, kept apart on purpose. Nothing below claims live verification.

**Confirmed against the pinned upstream source** (`frappe@314dec4`, `erpnext@316a03a`):

- the GL Entry field list, `debit`/`credit` as Currency fields on `Company:company:default_currency`
  with no explicit `precision`;
- the precision precedence and the eleven-format `NUMBER_FORMAT_MAP`;
- `get_currency_precision` treating a configured `0` as real and `None`/`""` as unset;
- the cancellation path that sets `is_cancelled` on a voucher's own entries;
- the v2 count route and its `{"data": ...}` envelope;
- `DefaultValue` being a child table with no standalone read permission, and `System Settings` being
  readable by System Manager.

**Unit and contract tested against the fake** (`tests/unit`, `tests/contracts`):

| Behaviour | Suite |
| --- | --- |
| v2 submit route selection, v1 compatibility submit, draft reuse | `test_erpnext_adapter.py` |
| The adapter requests every GL field the verifier uses; the fake returns only those | `test_gl_adapter.py` |
| Full path `verify_posting` -> `verify_posted` -> `gl_entries` -> HTTP -> Site -> `verify_gl` | `test_gl_adapter.py` |
| The three exact filters on the count and on every page; cross-type and cross-Company rows excluded | `test_gl_adapter.py` |
| v2 count envelope, malformed counts, under- and over-reported counts, changing counts, empty pages, duplicates, missing fields, the 2,000 ceiling, the extra-row probe | `test_gl_adapter.py` |
| One verification path: no balance-only success, `require_posted` on the same contract | `test_gl_adapter.py` |
| Precision precedence, the eleven-format fixture, strict parsing of the Site response | `test_gl_precision.py` |
| Cancelled entry on a submitted voucher refused | `test_gl.py`, `test_gl_adapter.py` |
| `_server_messages` surfaced as a readable error | `test_erpnext_adapter.py` |

**Implemented against a contract that is not installed anywhere**: the Site-side precision method
(`finance_platform.api.get_company_gl_precision`). The adapter validates its response strictly and
fails closed, but no Site runs it, so no precision has ever been resolved from a real Site. See
[the precision extension contract](erpnext-precision-extension.md).

**Still unverified because no ERPNext Site exists**:

- Authentication with a real API key/secret pair, and whether the v2 routes exist and behave as read.
- Actual `Purchase Invoice` field acceptance (`bill_no`, `bill_date`, `credit_to`,
  `expense_account`, `taxes[].account_head`).
- The GL entry shape a real Site creates, and the trial-balance effect.
- Whether the API user may read `GL Entry`, and whether the Site extension and its role are
  installed and correctly scoped.
- The Company's real `number_format`, `currency_precision` default and
  `smallest_currency_fraction_value`, and whether the platform's re-derivation agrees with the
  Site's own `get_field_precision` answer.
- Multi-company Sites (the platform sends `company` explicitly).
- Customer read-only role, Company restriction, private-file access, report scoping; see the
  verification matrix.

## Gaps and unverified areas

- No ERPNext Site exists in this bootstrap. Every ERPNext call in tests is served by a mocked
  transport, so no GL verification in this repository has been run against a customer Site.
- Precision verification depends on a Site-side extension this repository does not install. Until it
  exists, `currency_precision` fails closed and posting verification cannot complete: that is the
  intended state, not a defect to work around by granting System Manager.
- The exact JSON shape of `Purchase Invoice` fields (`bill_no`, `bill_date`, `credit_to`,
  `items[].expense_account`, tax rows) was read from the schema file, not validated against a live
  Site. **Field mapping is provisional** and stays provisional until it is confirmed against a real
  Site (tracked in `docs/roadmap.md`, phase 1).
- The v2 response envelopes were not exercised against a live Site. The adapter therefore does not
  trust the submit response for anything: it reads the document back.
- Frappe's permission model was reviewed at the call site (`doc.check_permission`), not exercised.
  Which role the platform's API user needs for `submit` on a Purchase Invoice is a question for the
  first real Site.

## Customer DocType-operation allowlist (default deny)

The customer ERPNext client has one explicit, immutable policy registry,
`CUSTOMER_DOCTYPE_POLICY`. A route being supported by Frappe is not authority to use its
DocType. The request boundary resolves the canonical parsed DocType and operation against this
registry before authorization or transport. An unknown DocType, or an operation absent from its
entry, is refused before an HTTP request. The typed helpers use the same registry and cannot widen
the set.

| Customer DocType | List / GET / metadata probe | Count / GL probe | Create / update | Submit | Company scope |
| --- | --- | --- | --- | --- | --- |
| `Purchase Invoice` | `erpnext.read_document` | Not allowed | `erpnext.create_draft` | `erpnext.submit_document` | Mandatory |
| `GL Entry` | `erpnext.read_gl` | `erpnext.read_gl` | Denied | Denied | Mandatory |

`Purchase Invoice` update also reads and validates the current document using document-read
authority before writing, refuses Company reassignment, and validates the update response's identity
and Company. Submit also reads the current Site document and checks ownership before the supported
version-specific submit call. The V1 submit body is rebuilt from that Site-read document; caller values
are not forwarded. Existing approval, workflow, service-account, snapshot and idempotency controls
remain required above this transport boundary.

`GL Entry` is read-only even when the authority also grants draft-write and submit. A write or submit
route is denied by the DocType policy before transport. Ordinary GL rows must carry the bound Company.
The one-name metadata probe and the GL completeness probe remain separate request contracts: metadata
requests only `fields=["name"]` and a one-row limit; the GL completeness probe carries the approved
Company and voucher filters plus its offset. Both use GL-read for GL Entry, and neither treats the
name-only response as an ordinary Company-attributed GL row.

Document-read and GL-read are separate authorities. GL list, individual GET, count and completeness
probes require GL-read alone. Purchase Invoice list, metadata probe and GET require document-read;
draft create/update require draft-write, with the update ownership read also requiring document-read.
Submit requires submit plus the existing document-read ownership check. A generic read or write grant
does not imply access to another DocType or operation.

A future customer DocType must not be added because its endpoint exists or because another client
already uses it. Its workflow owner must first define the allowed operations, the operation authority
for each, Company scope and source of Company identity, input constraints, response and ownership
checks, submission semantics, and the typed workflow that needs it. Add the entry and zero-network
refusal tests in the same reviewed change. Validate the resulting behavior against a real Site before
claiming Site permissions or tenant isolation. No such Site verification is established here.

### Draft-only Purchase Invoice writes

The generic customer create and update operations are strictly Draft-only. This is enforced at the
customer request boundary and is independent of the ERPNext integration user's Site permissions.

- docstatus is a platform-controlled lifecycle field. It is rejected if supplied anywhere in a
  Purchase Invoice create or update payload, including nested mappings and child-table rows. Even
  an explicit docstatus: 0 is rejected; callers do not select lifecycle state through generic writes.
- Create responses must include docstatus as an actual integer equal to 0, as well as the exact
  bound Company. A missing, boolean, floating-point, string, cancelled, submitted or otherwise
  malformed status is not accepted as a successfully created Draft.
- Update first reads the current Purchase Invoice through the same authorized customer client and
  validates document identity, Company and exact integer docstatus == 0. A submitted, cancelled,
  missing or malformed status stops before PUT.
- After PUT, the returned document must again prove the expected identity, Company and exact integer
  Draft status. HTTP success alone is not proof of a valid Draft update.
- The dedicated version-specific submit operation remains the only platform route that can request
  the Draft-to-Submitted transition. It keeps its separate submit authority and document-read
  ownership verification.

This is a platform-side restriction, not a substitute for ERPNext roles, User Permissions or Site
network controls. The Frappe v15 and v16 REST v1 implementations pass create request fields into
frappe.new_doc(...).insert() and update fields into doc.update(...) followed by doc.save().
Frappe v15's REST v2 exposes the same create and update document operations. Frappe's document
lifecycle validation recognises a Draft-to-Submitted transition and checks the Site user's Submit
permission. That server-side permission is not relied on to enforce this platform's WRITE/submit
separation.

Upstream contract references:
- [Frappe v15 REST v1 create/update handlers](https://github.com/frappe/frappe/blob/version-15/frappe/api/v1.py#L40-L59)
- [Frappe v16 REST v1 create/update handlers](https://github.com/frappe/frappe/blob/version-16/frappe/api/v1.py#L40-L59)
- [Frappe v15 REST v2 document routes](https://github.com/frappe/frappe/blob/version-15/frappe/api/v2.py)
- [Frappe v15 document lifecycle transitions](https://github.com/frappe/frappe/blob/version-15/frappe/model/document.py#L789-L853)
- [Frappe v16 document lifecycle transitions](https://github.com/frappe/frappe/blob/version-16/frappe/model/document.py#L1005-L1068)
- [Frappe REST API documentation](https://docs.frappe.io/framework/user/en/guides/integration/rest_api)

The update ownership read and subsequent PUT are separate requests, not an atomic transaction from
the platform's perspective. A concurrent Site-side change remains a TOCTOU risk and must be closed
by Site-side permissions and deployment controls. If a Site-side hook or customization returns a
non-Draft response after a write, the platform refuses to accept it as a valid Draft; this response
check is not a rollback mechanism. No real customer Site has been checked, so Gate A18 and the
staging-dependent verification gates remain open.

