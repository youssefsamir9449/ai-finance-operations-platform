# Authorization model

Authorization is decided in the platform backend and re-checked at the integration gateway. Prompts,
agent instructions and Euron project boundaries are defence in depth, never the control.

## Actors

| Kind | Who | Bound to |
| --- | --- | --- |
| `human_approver` | Agency staff with approval authority | Platform identity; may span customers if granted |
| `client_finance_agent` | Agent working for one customer | Exactly one customer and an explicit legal-entity list |
| `risk_quality_agent` | Independent reviewer | Review scope across customers; no preparation, no posting |
| `company_agent` | Agency operations agent | Agency scope; no raw customer financial data by default |
| `service_account` | Platform-to-platform calls | One system, one customer where applicable |
| `customer_user` | A customer's own staff, working **directly in their ERPNext Site** (ADR-0010) | One Site, the Companies their User Permissions allow |

## Permissions

| Permission | human_approver | client_finance_agent | risk_quality_agent | company_agent | service_account |
| --- | --- | --- | --- | --- | --- |
| `read_customer_documents` | yes | yes (own customer) | yes (review scope) | **no** (explicit grant only) | per binding |
| `prepare_transaction` | **no** | yes (own customer) | **no** | no | no |
| `submit_to_erpnext` | **no** | **no** | **no** | no | yes (gateway only, only after a valid approval) |
| `approve_transaction` | yes | **no** | **no** | no | **no** |
| `review_evidence` | via grant | no | yes | no | no |
| `customer_administration` | via grant | no | no | no | no |
| `internal_operations` | no | no | no | via grant | no |

The baseline table is `ROLE_PERMISSIONS` in `src/finance_platform/security/context.py`, and it is
enforced, not illustrative. Three properties matter:

1. **Nobody both prepares and approves.** The approver has no prepare permission at all, and
   `domain/approvals.py` additionally refuses an approval whose approver equals its preparer.
2. **Nobody both approves and submits.** The service account submits and cannot approve; the approver
   approves and cannot submit. The submit path can only be reached through a recorded approval.
3. **A grant cannot invent authority.** `GRANTABLE` caps what an explicit grant may add per role kind,
   and `ActorContext` refuses any grant outside that cap at construction. A grant never widens customer
   scope, never widens legal-entity scope, and never adds `prepare`, `approve` or `submit` to a role
   kind that does not already hold it.

`customer_user` is deliberately **not** in the platform's permission table. A customer user never
calls the platform API: they authenticate against their own ERPNext Site and are authorized there.
Their permissions are ERPNext role permissions plus Company-scoped `User Permission` entries, and in
the initial policy they are read-only: no `create`, `write`, `submit`, `cancel`, `delete`, `amend`,
`import`, `export` or settings rights.

Two separations are structural, not policy:

1. A Client Finance Agent can prepare and never submit. Submission is a platform capability that
   requires an approval record.
2. A Risk & Quality Agent can review and never prepare or post.

Approval additionally requires `ActorKind.HUMAN` and requires the approver to differ from the
preparer, enforced in `domain/approvals.py` rather than only in this table.

## An approval is a single-use authorization, not a credential

`domain/approvals.py` implements the whole lifecycle, and the rules below are enforced there rather
than in prose:

- **One approval, one transaction.** The envelope binds customer, process, workflow instance, Site,
  legal entity, Company, doctype, subject, canonical payload hash and canonical version, the preparer
  and the timestamps. It is immutable after creation. A matching hash alone authorizes nothing: the
  hash is compared inside a record that also has to belong to this exact submission.
- **Identity comes from a verifier, never from a signal.** `security/identity.py` turns an
  authentication assertion into principal claims. The service checks the actor kind, the approval
  permission, customer and legal-entity scope, the approvable doctype, an amount ceiling, any required
  role, separation of duties, session freshness and the payload the approver actually reviewed.
- **A signal is a pointer.** The Temporal signal carries an approval id, a decision and a reference to
  the recorded decision. The workflow loads the authoritative record and verifies it belongs to that
  workflow; it never treats the signal as evidence of who decided anything.
- **The submission boundary revalidates everything.** The submit activity re-reads the document,
  recomputes the canonical snapshot, re-checks ownership, lifecycle, expiry, the authenticated human
  decision and the service account's gateway scope, then claims the approval for one posting operation
  before calling ERPNext. A correct workflow order is not a control if the activity can be reached
  another way.
- **Consumption is atomic and replay-safe.** Every transition is a compare-and-set on a versioned
  record, so two activities cannot consume one approval for different operations. The same operation
  may reclaim its own claim after an ambiguous result; a different operation or a different document
  cannot.
- **The accounting effect is verified, not assumed.** After submission the GL entries ERPNext created
  are compared against the postings the approved snapshot implies, account by account, side by side,
  with party and dimensions. A balanced journal with the wrong accounts fails. This is verification of
  one document, not reconciliation of the ledger.
- **Failures are states, not guesses.** Posting outcomes are `posted`, `outcome_unknown` or `failed`.
  An unreadable read-back is `outcome_unknown`, never success and never failure.
- **A retry cannot inherit a decision.** Logical transaction identity (customer, Site, legal entity,
  Company, process, workflow, doctype, subject, payload hash, canonical version) decides which
  approval a request maps to. The authorization request context (preparer, requested amount, required
  approver role, policy, immutable metadata) is fingerprinted and stored with it. An exact retry
  returns the same approval; a retry that changes any of that context raises
  `ApprovalContextConflict` instead of returning an authorization granted for something else. The
  only route to different terms is a deliberate new generation, which supersedes the earlier one and
  is refused once a posting is claimed or posted. Timestamps generated at creation are business facts
  of the approval, not retry inputs.
- **Creation is atomic.** The store's `create_or_get` is the single creation path, so two concurrent
  requests for one logical approval cannot produce two active approvals, and two concurrent
  conflicting requests produce one approval and one explicit conflict. The in-memory store's lock is
  process-local; a durable store must do the same on a uniqueness constraint (Gate A12).
- **A correction is not an approval.** `Permission.CORRECT_EXTRACTION` is a grantable permission, not
  a role default, and `apply_human_correction` requires a verifier-authenticated principal, an
  authentication method and time, the correction permission, a reason, and the customer, Site,
  process and source-document SHA-256 the correction is bound to. With no identity provider in this
  deployment, no production surface can call it.

**What is not built yet.** There is no identity provider, so `UnavailableIdentityVerifier` refuses
every assertion and no approval can be recorded in a deployment. There is no durable approval store:
`InMemoryApprovalStore` is process-local, loses everything on restart and coordinates nothing across
processes, and it is marked `durable = False`. The worker composes both, which means a deployed worker
cannot record an approval and cannot authorize a posting. That is the intended fail-closed state until
Phase 3 of `docs/roadmap.md` delivers the authenticated approval surface and a Postgres store with
row-level security.

## Enforcement points

Two boundaries exist and are separate objects, not one object with a nullable customer:

| Boundary | Bound to | May hold |
| --- | --- | --- |
| Agency (`security/authorization.py: AgencyContext`) | The agency's own Frappe Site and legal Company, and an internal actor with no customer binding | `internal_operations` only: `crm.read_record`, `crm.write_record`, `agency_erpnext.read_document`, `agency_erpnext.create_draft`. Any customer operation is refused |
| Customer (`CustomerContext`) | One customer, that customer's Site, one legal entity, that customer's credential reference, one run | The customer operations its actor kind may hold: `erpnext.read_document`, `erpnext.create_draft`, `erpnext.read_gl`, `erpnext.submit_document`, `euron.start_agent_run`, `approval.request`, `evidence.read_document` |

| Point | What is checked | State |
| --- | --- | --- |
| Every Frappe client call | The platform operation the call performs, against the authorizer the client was composed with. The default authorizer is `DenyAll`, so an adapter built without an authorization dependency refuses before it builds a request | implemented, unit-tested |
| The transport itself | An authorizer names the endpoint it is valid for (`transport_base_url`), and a client bound to it refuses to talk to any other URL. A bound client cannot be rebound to another authority, and the agency transport accepts only an agency boundary | implemented, unit-tested |
| The agency transport's surface | A facade over one private client, with no `request`, no submit and no scope to open. The boundary is enforced inside that client's `request()` - the single point every call passes through - so reaching the client directly grants nothing: the route, the DocType, the Company filter, the parameters, the Company on a written document and the Company on every returned record are all checked there. There is no submit operation at all | implemented, unit-tested |
| The customer ERPNext request boundary | `ErpNextClient.request()` parses the path, refuses anything outside its own routes, checks the query parameters against its own policy, and authorizes the route's operation there: non-GL list/get and metadata probes need document-read; every GL Entry list/get and GL completeness probe, plus counts and precision, need GL-read; create/update need write; submit needs submit plus a read-back ownership check. Typed methods retain their own authorization as well. | implemented, unit-tested against mocked transports |
| Route parameter policies | Each boundary declares its own: `AGENCY_ROUTE_PARAMS`, `CRM_ROUTE_PARAMS` and `ERP_ROUTE_PARAMS`. A parameter added for one is not acceptable at another, and a route with no declared parameters is refused | implemented, unit-tested |
| Customer Company-binding propagation | The activity resolves customer + legal entity from the registry, the worker factory copies the resulting `SiteBindingInfo` into a frozen `ErpNextCompanyBinding`, and the activity rejects a factory result that differs in customer, Site, URL, credential reference, legal entity, Company or currency. The customer authority is checked against the same binding and the gateway re-resolves it on each authorization | implemented, unit-tested against mocked transports; no real Site verification |

Only `Purchase Invoice` and `GL Entry` are currently Company-scoped in the customer workflow. This
explicit allowlist avoids assuming that unrelated ERPNext DocTypes have a `company` field. The
normal list path adds the bound Company filter and verifies Company attribution on each returned
row. The metadata probe and the GL one-name completeness probe intentionally request only `name`;
the boundary injects the Company filter but does not add a response column or invent Company
attribution for a one-column row. The metadata probe uses document-read for non-GL types; GL Entry
list/get and its completeness probe use GL-read at the request boundary. A normal GL page still
requires Company attribution. Malformed GL envelopes retain the `GLResponseMalformed` contract;
readable rows without correct Company attribution are refused at the boundary and surfaced by the
typed GL adapter as `GLResultIncomplete`. Read-before-write ownership checks are not atomic: the
Site's own permissions remain necessary to close the TOCTOU window (Gate A18). These are
mocked-transport tests, not proof of real ERPNext permissions, production isolation or staging
deployment.
| The request boundary | Both agency clients authorize the platform operation their parsed route requires inside `request()` itself, so a direct call is decided by the same authority as a typed one: a boundary that grants nothing sends nothing, a read grant does not authorize a write, and a write grant does not authorize a read | implemented, unit-tested |
| Document reads | The object key is attributed to a customer at read time; another customer's key, a malformed key, a traversing key or bytes that do not match the receipt's digest are refused before extraction | implemented, unit-tested |
| Workflow activity | The authenticated principal behind the request's assertion, verified by the platform's identity verifier, then that principal's scope minted for this customer, Site and process, then the specific operation | implemented, unit-tested against mocked transports |
| Integration gateway | Customer → Site binding, legal entity, credential reference, run, operation allowlist for the actor kind, and the actor-operation policy re-checked on every call | implemented, unit-tested |
| Approval store | Ownership, lifecycle, expiry, authenticated decision, single-use claim, compare-and-set on every transition | implemented, unit-tested (in-memory store only: Gate A12) |
| Submit activity | The service account's pre-minted posting scope, the approval revalidated at the boundary, the canonical snapshot recomputed from the document ERPNext stored, and a refusal on any difference before the claim | implemented, mocked integration-tested |
| Agency ERPNext adapter | The Company boundary before any request, the agency operation, and a transport with no submit operation at all. Its reads are Company-scoped: a list or count carries the agency's Company, a caller's Company filter is checked rather than trusted, and a returned record naming another Company is refused | implemented, unit-tested |
| Evidence and document reads | `evidence.read_document` for the principal that prepares, `erpnext.read_gl` for the principal that reviews | implemented, unit-tested |
| Customer browser → ERPNext UI | **Not the platform.** ERPNext's own role permissions, `User Permission` scoping and document permission checks. This is the one path the gateway cannot see | out of scope by design |

### Identity of the request and of the object

Two things that used to be conventions are now checks:

* **The request.** `APInvoiceRequest` refuses a document receipt that names a different customer or a
  different process than the request itself. Two identities in one payload is one too many unless they
  agree, and the refusal happens when the request is built, before any store read or adapter call.
* **The object.** `storage.read_document` attributes a document key to a customer from the key itself
  and refuses anything that is not exactly the shape `document_key` produces: another customer's key,
  `..`, an empty segment, a backslash, a NUL byte, a leading slash or a different number of segments.
  The bytes must then hash to the digest recorded on the receipt. Every store implementation goes
  through that function, so a production store cannot be laxer than the in-memory one.

Evidence chains are keyed by (customer, process), because a process id is not globally unique.

### The agency transport's read side

A write-side Company rule left the read side open: a list with no Company filter returned every
Company's rows on the agency Site, a single-record read returned whatever the Site held, and a caller
holding the transport could reach any URL through `request()`. Three things close that, and all three
are in the transport rather than in the adapter above it:

* **One choke point, not a window.** The object that sends is a private client (`_AgencySiteClient`)
  whose `request()` decides the route, the DocType, the Company filter, the parameters it will accept,
  the Company on a written document and the Company on every returned record - before and after the
  single call to the framework's client. Nothing about that depends on who is calling, on a flag or on
  a naming convention, so a caller who reaches the client directly gets the same treatment as a typed
  method: a direct list still carries the Company filter, a direct write for another Company is still
  refused, and a direct `/api/method/...` RPC is still refused.
* **The facade names only validated operations.** `AgencySiteTransport` is a facade over that client,
  and its supported API is the operations the platform needs: there is no `request`, no
  `submit_document`, no scope-opening context manager and no mutable window on it.
* **What this cannot do.** In one Python process, code that deliberately reaches into another object's
  internals - `HttpAdapter.request`, or the underlying `httpx.Client` - can still send a request, and
  no naming convention changes that. The boundary that holds outside the process is the agency Site
  credential's own role permissions (Gate A18) and the network policy in front of it; neither is
  optional, and neither has been verified against a real Site.
* **Ordinary pages.** `find_documents` and `count_documents` add the agency Company
  themselves for Company-scoped DocTypes. A caller-supplied Company filter is checked rather than
  trusted, and each returned Company-scoped row is validated. `list_page` remains ordinary
  pagination and makes no completeness claim.
* **Complete sets.** `list_complete`, all `ensure_customer` / `ensure_project` / `ensure_task`
  pre-reads, and operation-key reconciliation use only
  `finance_platform_staging.agency_reads.complete_read`, one explicitly named POST endpoint. The old
  count-plus-page path is not reachable as a fallback. The Site calls permission-aware
  `frappe.get_list()` exactly once with `start=0`, `page_length=501` and `name asc` ordering. The
  fixed acceptance maximum is 500; 501 or more visible rows are refused. The existing MariaDB,
  `REPEATABLE READ`, autocommit-off, active-transaction and InnoDB prerequisites remain enforced.
  Frappe's normal role/User Permission, owner/share, permission-query and field-level checks run in
  that single list evaluation, so there are no page-to-page permission re-evaluations. This does not
  snapshot Redis caches or arbitrary permission-hook state. Duplicate/missing identities, missing
  requested fields, foreign Company rows and unverifiable prerequisites refuse the operation.
* **Site authority is independent.** Company-scoped complete reads require the Site setting
  `finance_platform_staging_agency_company` to match the transport's bound Company. Frappe's
  `frappe.get_list()` still applies the caller's document permissions, User Permissions, shares and
  permission-query conditions; the Company setting does not replace them.

The tests `tests/security/test_agency_company_scoped_reads.py` and
`tests/security/test_agency_list_completeness.py` validate the transport contract and execute the
deployed endpoint against an instrumented fake Frappe API. They prove one `get_list()` invocation,
the 501-row query arguments and refusal boundaries; they do not execute Frappe's real permission
engine, Redis cache, MariaDB or Site hooks. No live Site has been tested, so actual permission
enforcement and the transaction prerequisites remain unverified and Gate A18 stays `BLOCKED`.

### Updates, and the ownership they require

An update payload that omits `company` says nothing about which Company the document on the Site
belongs to: the field is simply not changed. A read followed by a `PUT` cannot close that either: the
read proves something that may no longer be true when the write lands, and Frappe's REST resource
routes offer no conditional update on a field value.

So a Company-scoped document is not written through the resource routes at all. The transport refuses
that path and sends one named Site-side method instead
(`finance_platform_staging.company_update.conditional_update`). On Frappe 15 it first verifies
transactional InnoDB storage, then loads the target with `frappe.get_doc(doctype, name,
for_update=True)`. It checks Company and document-level write permission against that same locked
Document object, applies only the existing allowlisted fields and calls normal `save()`. A locking
current read verifies the saved Company before the row lock is released. It performs no permission
check by name before locking, no ordinary stale reload and no permission bypass. The client refuses a
payload outside the allowlist, a response that does not name the transport's Company, or a response
that does not confirm the change.

What this does not establish: that the Site-side method behaves as documented. It has never run on a
Site, so the platform treats it as absent until a Site reports it installed and refuses a
Company-scoped update rather than falling back to the unlocked path. That evidence is Gate A18, and it
is `BLOCKED`; `docs/security/a18-site-permissions.md` states what would close it.

### Call sites reviewed, and the ones that stay outside this boundary

Every direct Frappe call in the repository was searched for and either put behind an authorizer or
listed here with its reason:

| Path | Disposition |
| --- | --- |
| `FrappeClient` (generic) | Authorizes every read, write and submit against its own operation map. Default `DenyAll` |
| `ErpNextClient` (customer Site) | The generic map plus GL reads, and its own request boundary: the route, the parameters, the submit route of its configured API version, the one precision method and the metadata probe are all decided there, and the operation is authorized before the request is built. The worker composes it with the customer's own credential; the activity binds the authenticated principal's scope to it |
| `FrappeCrmClient` | Agency operations only, `SUBMIT_OPERATION = None`, and the same choke point as the agency transport: `request()` authorizes the route's operation, refuses a DocType outside the CRM set, an RPC, a submit route, a traversal and any parameter it does not understand, and applies a default-deny write policy per DocType and per operation, so the generic reads and writes it inherits cannot reach beyond its own records or write a field the platform does not own |
| `AgencyErpNext` / `AgencySiteTransport` | Agency operations only, Company enforced before any request, no submit path at all |
| `EuronClient.start_agent_run` | Authorized by the only caller, `analyse_with_agent`, with the customer's own client from the worker factory. The client itself holds no authorizer because there is no second caller; if one is added, it must go through the same activity boundary |
| `DoclingClient` (via the extractor protocol) | Reached only from `extract_document`, after `evidence.read_document` is authorized for the authenticated principal |
| `FrappePressClient` | **Outside this boundary, deliberately.** Press is internal infrastructure for Site lifecycle (ADR-0008). It is not reachable from any workflow or activity, holds no customer financial data, and no customer or agency document path calls it. It is named here so the omission is a decision rather than an oversight |
| `OpenBaoClient` | Reached only from the worker's credential resolver, for the customer's own secret path. It is the source of credentials, not a customer data path |

### What is still a prerequisite before production exposure

Nothing in this table is live-verified. The following are missing, and the affected operations fail
closed without them:

1. **An identity provider.** `UnavailableIdentityVerifier` is the production default and refuses every
   assertion, so no activity can resolve a principal. Gate A13.
2. **A durable approval store.** `InMemoryApprovalStore` loses approvals on restart, so no approval can
   be recorded in a deployment. Gate A12.
3. **The approval surface that mints a posting scope.** A posting scope is derived from a recorded
   human approval; until that surface exists, `submit_document` refuses every posting because no scope
   was minted. This is the honest state, not an oversight.
4. **A real Site's permission configuration.** The integration users' roles, and specifically the
   absence of submit permission for the agency user, are unverified. Gate A18.

## Agency identities, privilege and break-glass

Agency staff are individually authenticated (ADR-0012). Their platform permissions and their ERPNext
permissions on a customer Site are separate grants, assigned per Site and per authorised Company;
working at the agency grants nothing by default.

| Role class | Platform | ERPNext on a customer Site |
| --- | --- | --- |
| Delivery staff | Read the customers they serve | An individual account where assigned, read or prepare as the engagement requires |
| Finance approver | Approve a payload | Read; no need to post |
| Operations | Infrastructure and Press | None |
| Security administrator | OpenBao policy, identity administration | None |
| Break-glass | Time-limited, reason-bound elevation | Time-limited, Site-scoped, alerted |

**Employee-to-Site check.** Every agency action on a customer Site resolves the employee's own ERPNext
account on that Site. There is no shared agency account that can act on any Site, and no
"administrator" identity used for routine work.

**Human accounts versus service accounts.** A human is authenticated as themselves; a service account
authenticates the platform. A platform service credential is never used by a person, and a person's
credentials are never configured into an adapter.

**API keys do not bypass roles.** `frappe/auth.py::validate_auth_via_api_keys` resolves an API key to a
`User` record, so that user's roles and `User Permission` entries apply to the API call. A service
account with a narrow role cannot exceed it through the API, and a customer's API key would carry the
customer's own permissions.

## The boundary the platform does not own

Everything above governs requests that reach the platform. A customer working inside their own
ERPNext Site is authorized by ERPNext, not by us. Two consequences follow, and both are accepted in
ADR-0010:

1. A customer with the native Submit permission could post without a platform approval. The initial
   read-only policy exists to prevent exactly that, and it must be verified server-side, not assumed.
2. Manual postings made directly in a Site are outside the platform's approval record. Detecting them
   (reconciling GL entries against platform evidence) is a known gap, listed in the roadmap.

Reconciliation (ADR-0011) is the detection control for anything that happens outside our workflows. It
does not change authorization: it observes accounting effects and compares them to approvals, and it
never grants or removes access.

Euron tool approvals remain unrelated to both: they govern whether an agent may call a tool, never
whether a financial transaction may be posted.

## Data model for row-level security (designed, not built)

```sql
create table customer_scope (
  customer_id       text primary key,
  display_name      text not null,
  euron_project_id  text not null,
  erpnext_site      text not null,
  -- agency-side references (ADR-0015): the records stay in Frappe CRM and the agency ERPNext
  crm_organization  text,
  crm_contact       text,
  crm_deal          text,
  erpnext_customer  text,
  agency_project    text,
  created_at        timestamptz not null default now()
);

create table legal_entity (
  customer_id  text not null references customer_scope(customer_id),
  entity_code  text not null,
  country      char(2) not null,
  currency     char(3) not null,
  primary key (customer_id, entity_code)
);

create table approval (
  approval_id       uuid primary key,
  customer_id       text not null references customer_scope(customer_id),
  process_id        text not null,
  payload_hash      char(64) not null,
  payload           jsonb not null,
  decision          text not null check (decision in ('approved','rejected')),
  decided_by        text not null,
  decided_by_kind   text not null check (decided_by_kind = 'human_approver'),
  superseded_by     uuid references approval(approval_id),
  created_at        timestamptz not null default now()
);

alter table approval enable row level security;
create policy approval_tenant on approval
  using (customer_id = current_setting('app.current_customer', true));
```

The application sets `app.current_customer` per transaction from the verified `ActorContext`, and
every customer-scoped table carries `customer_id`. A query without a tenant set returns nothing,
which is the safe failure.

## Approval interface

The human approval path is a domain service in this bootstrap (`domain/approvals.py`). The HTTP
surface is not built yet. When it is, it must:

- authenticate the approver through the platform's identity provider (not a shared secret);
- show the exact payload, the validation report and the agent's flags;
- require an explicit decision, recording the payload hash the approver saw;
- refuse an approver who prepared the payload;
- write the approval record before returning, so an approval cannot be "in flight".

## Rotation and offboarding

| Event | Action |
| --- | --- |
| Scheduled rotation | New secret version in OpenBao, adapter reload, read-only verification against the target, revoke the old credential at the target |
| Suspected compromise | Revoke at the target first, then rotate, then replay-safe retry of in-flight processes |
| Customer offboarding | Revoke ERPNext API user and Euron project key, remove platform mappings, retain evidence per the contract, delete documents on the agreed schedule |

None of this is automated yet.
## Customer ERPNext DocType and operation authority

The customer ERPNext request boundary uses an explicit DocType-operation allowlist. In its initial
accounting scope only `Purchase Invoice` and `GL Entry` are enabled. Unknown DocTypes and
unapproved operations are denied before transport even when the caller has a broad platform
operation grant. Resource-route availability does not imply customer integration authority.

The initial policy is deliberately asymmetric:

- `Purchase Invoice`: list, GET and metadata probe require `erpnext.read_document`; create and
  update require `erpnext.create_draft`; submit requires `erpnext.submit_document` and the
  existing document-read ownership check. All are Company-bound. Update requires a checked read
  before writing and validates the returned document after writing.
- `GL Entry`: list, individual GET, count, the metadata name-only probe and the GL completeness
  probe require `erpnext.read_gl`. Create, update and submit are not exposed, regardless of the
  caller's other grants. Normal result rows require Company attribution.

`READ` and `GL_READ` are intentionally distinct capabilities. A customer GL read must not also
require document-read, and document-read must not substitute for GL-read. Draft-write does not
authorize reads. Submit alone is insufficient because current Site ownership must first be read and
validated. The typed Frappe helpers use a narrow authorization hook; the customer ERPNext override
resolves it through the same DocType-operation policy used at `request()`. Other Frappe subclasses
retain their existing generic operation mapping.

The allowlist is a platform-side request guard, not a claim about the ERPNext API user's roles or
Site-side User Permissions. Real Site verification and the staging-dependent controls remain open.
### Draft-only Purchase Invoice lifecycle

The customer Purchase Invoice create/update policy is Draft-only. The request boundary rejects a
caller-supplied docstatus key anywhere in the document payload, including child-table rows. This
includes docstatus: 0: callers cannot select or change the lifecycle field through generic
draft-write authority.

Create and update responses must explicitly return integer docstatus == 0. Update also reads the
current document before PUT and refuses unless identity, immutable Company and exact integer Draft
status are established. It validates those same identity, Company and Draft conditions on the
response. Boolean values are not accepted as integers for this check.

Only the separate submit operation may request a Draft-to-Submitted transition, and it retains
submit authority plus the Site-read ownership check. Frappe v15/v16 REST v1 create/update handlers
feed request data into document insert/save; Frappe v15 REST v2 exposes the corresponding
document create/update operations. Frappe's own lifecycle code recognises Draft-to-Submitted
transitions and checks Site Submit permission. The platform does not rely on that permission to
protect WRITE-only callers.

These controls do not replace Site roles or User Permissions. The ownership read before PUT is not
atomic with the subsequent write, and no real Site has been tested; the TOCTOU limitation, Gate A18
and the other staging gates remain open.

