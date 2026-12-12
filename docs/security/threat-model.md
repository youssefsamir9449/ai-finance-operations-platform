# Threat model

Scope: the platform, its integration gateway, and the paths by which agents, staff and customers
reach customer financial data and accounting systems.

## Assets

1. Customer financial documents (invoices, bank statements, contracts).
2. Customer accounting records and the integrity of their ledger.
3. Integration credentials for each customer's Site and project.
4. Approval records and the evidence chain (their integrity is the product's promise).
5. The mapping between customers, Sites, legal entities and agents.

## Actors and trust levels

| Actor | Trust |
| --- | --- |
| Authenticated human approver | Trusted for approval within their permission set |
| Client Finance Agent | Untrusted for authorization decisions; its output is data |
| Risk & Quality Agent | Trusted to review, not to prepare or post |
| Company Agent | Trusted for agency operations, not for raw customer data |
| Customer contact (no portal yet; deferred per ADR-0015) | Would be untrusted and could upload documents and nothing else. Not implemented, so no path exists to protect |
| External systems | Trusted for their own state, untrusted for their claims about identity |
| Supplier document content | Fully untrusted input, including any instructions it contains |

## Threats and controls

| # | Threat | Control | State |
| --- | --- | --- | --- |
| T1 | Cross-customer data access through a mis-scoped agent | Gateway re-checks customer scope on every call; per-customer credentials; per-run tool scopes | partially implemented (unit tested) |
| T2 | Writing to the wrong ERPNext Site | Explicit client-to-Site binding, no default Site, hard failure on a missing mapping | implemented at unit level |
| T3 | Writing to an unauthorised legal entity inside the correct Site | Legal-entity list on the binding; entity checked before every document write | implemented at unit level |
| T4 | Approval bypass: submit without approval, or approval of a different payload | Payload-hash binding, recomputation before submit, separation of duties, workflow state gate | implemented at unit level |
| T5 | Prompt injection through a supplier invoice ("pay this account instead") | Extracted text is data; the agent has no posting authority; bank details are never taken from extraction for payment; instruction-like content is surfaced as a finding | designed; agent path not executed |
| T6 | Credential exfiltration from the platform or an agent | Secrets only in OpenBao, `SecretStr` in memory, never in prompts; redacting logger | partially implemented (redaction tested) |
| T7 | Duplicate posting from a retried request | Idempotency keys, workflow id per business identity, pre-write existence check, no blind retry of submit | implemented at unit level |
| T8 | False "posted" claim from a stale or manual id | Read-back verification of `docstatus` and GL entries | implemented at unit level |
| T9 | Evidence tampering | Hash-linked append-only chain; evidence export to object storage | implemented at unit level |
| T10 | Supply-chain or licence contamination | No upstream code copied; licence register per dependency; API-only consumption of copyleft systems | implemented (documented) |
| T11 | Agent scope expansion through role inheritance | No role inheritance across customers; tool scope minted per run; a run cannot extend its own scope | designed; Euron-side behaviour unverified |
| T12 | Audit trail split across systems | Correlation id propagated to the agency Frappe Site, Temporal, Euron, ERPNext and evidence | implemented in code paths; not exercised across live systems |
| T13 | Document parser compromise (malicious PDF) | Isolated conversion service with resource limits and timeouts | designed; service not built |
| T14 | Operator reads customer data | Platform stores no document bytes and no balances; access to object storage is separately authorized and audited | designed |
| T15 | Customer account compromise (credential stuffing, phishing, shared password) | Individual accounts per user, no shared logins, ERPNext password policy and session controls, disable-user flow clears sessions | designed; ERPNext mechanisms read in source, not configured or tested |
| T16 | A customer reaches another customer's Site | One Site and database per customer, separate user stores, customer-specific URLs, no cross-Site credentials | designed |
| T17 | A customer sees another Company inside the same Site | `User Permission` on `Company` applied to the relevant doctypes, strict mode, verified per doctype including reports, exports and search | designed; default model is opt-in per doctype |
| T18 | Unauthorized submission through the native UI or API | Read-only customer role with no `submit`/`cancel`/`create`/`write`; ERPNext checks the ptype server-side on both paths | designed |
| T19 | Private attachment or file exposure | Customer documents are private files; `File.check_permission("read")`; no public URLs for customer documents | designed; public files are not permission-checked |
| T20 | Report or export leakage across Companies | Report-level role check (`Report.is_permitted`) plus doctype-level permissions; export path reviewed | designed |
| T21 | Revoked user keeps access | Disabling the user clears sessions; any API key the user holds is rotated or removed separately | designed |
| T22 | A customer or attacker calls the ERPNext API directly and bypasses the platform gateway | API keys resolve to a User, so role and User Permission checks apply; the gateway is not in that path, so ERPNext's permission layer is the control | designed |
| T23 | A GL entry exists with no approval covering it | Independent reconciliation matches every in-scope posting to an approval (ADR-0011) | design-only; no engine exists |
| T24 | A manual posting through the native UI bypasses the workflow | Read-only customer role prevents it; reconciliation detects it if it happens anyway | design-only |
| T25 | Reconciliation misses or delays an event and calls a valid posting missing | Periodic sweep against ERPNext's own records as the completeness control; grace windows before absence becomes a discrepancy | design-only |
| T26 | Reconciliation matches the wrong GL rows to an approval (wrong Company, wrong voucher) | Matching on customer, Site, Company, voucher, lifecycle state, approval id and payload hash, plus expected effect comparison | design-only |
| T27 | An agency employee escalates their own privileges | Individual identities, per-Site grants, no universal administrator, audited changes (ADR-0012) | design-only |
| T28 | Shared credentials hide who did what | No shared accounts; individual attribution required | design-only |
| T29 | Break-glass abuse or an untraceable emergency change | Reason, MFA, time limit, activation alerting, independently retained evidence, post-incident review | design-only |
| T30 | A revoked user keeps working through an API key | Disabling clears sessions but leaves `api_key`/`api_secret`; revocation procedure deletes or rotates them | design-only; the Frappe behaviour is verified in source |
| T31 | Customer data leaves the approved geography | Per-customer deployment target and whole-data-plane residency inventory including backups, logs, processors and support paths (ADR-0013) | design-only |
| T32 | An LLM or document-processing provider receives customer data outside the approved geography | Processing location is part of the residency policy; a provider without a regional endpoint is an explicit approved basis, not a default | design-only |
| T33 | On-premises connectivity becomes a trust bridge into the platform | Not implemented; any future pattern must define its trust boundary before it is built | future capability |
| T34 | A retried approval request inherits an authorization granted for a different preparer, amount, role or policy | Authorization request context is fingerprinted and compared on every retry; a difference is an explicit conflict; a new generation is the only route and supersedes the earlier approval | implemented at unit level (`tests/unit/test_approval_idempotency.py`) |
| T35 | Two concurrent requests create two active approvals for one transaction | Atomic create-or-get in the store; concurrent identical requests yield one approval, concurrent conflicting ones yield one approval and one conflict | implemented in-process; a durable store is Gate A12 |
| T36 | A request value the document never established reaches a payload (hidden fallback) | `build_payload` reads only the normalized record and Site configuration; a missing record is refused, and a claim the document does not establish stops for review | implemented at unit level (`tests/contracts/test_temporal_transfer.py`) |
| T37 | An activity assumes shared memory and silently loses the normalized invoice after a restart | The record is an activity result passed by argument and round-trips through the configured data converter; no instance dictionary, cache or global | implemented at unit level |
| T38 | A GL read is silently truncated, so an extra or wrong row hides beyond the first page | Row count read first, pages walked in a stable order until the count is reached, duplicates refused, oversized sets refused | implemented at unit level (`tests/contracts/test_gl_adapter.py`) |
| T39 | A cancelled GL entry on a submitted voucher is filtered away, hiding an anomaly | A cancelled row on the voucher fails verification; it is never dropped and never counted as expected | implemented at unit level |
| T40 | Verification assumes two decimals and mis-verifies a zero- or three-decimal Company | Precision re-derived from the Company's own configuration with the pinned precedence, then required to equal the Site's answer; applied to expected and actual amounts; unresolvable or contradictory precision fails closed | implemented at unit level (`tests/unit/test_gl_precision.py`) |
| T42 | Reading the precision configuration quietly grants System Manager or Administrator to the integration account | The configuration comes from a dedicated Site-side method restricted to a dedicated role; the adapter never reads `System Settings`, `DefaultValue` or `Currency` directly, and no privileged grant is made | contract implemented; the Site extension is not installed (Gate C12) |
| T43 | A GL count is trusted, so an under- or over-reported set is verified as if complete | The count comes from the v2 route with strict envelope validation, the walk is bounded by it, a probe past the counted range catches an under-report, and the count is re-read afterwards | implemented at unit level (`tests/contracts/test_gl_adapter.py`) |
| T46 | A direct call to a client's sending method sends a route the authorizer never allowed, because authorization happens only in the typed methods above it | Both agency clients authorize the parsed route's operation inside `request()` itself, so a direct call is decided by the same authority: a deny-all boundary sends nothing, a read grant does not authorize a write and a write grant does not authorize a read | implemented at unit level (`tests/security/test_request_boundary_authorization.py`) |
| T47 | A Company-scoped update loads stale document state after taking a lock and overwrites a concurrent unrelated field, or checks write permission against a different/unlocked document | The REST update path is closed. The Site loads with Frappe 15 `frappe.get_doc(doctype, name, for_update=True)`, checks Company and write permission against that same locked document, changes only allowlisted fields, saves normally, and verifies Company with a locking current read. The transport has no unlocked fallback | platform contract tests and supplementary source-order checks only; no independent MariaDB transactions have run, so lock semantics and lost-update prevention remain unverified and A18 stays `BLOCKED` |
| T52 | Frappe User Permission cache invalidation or permission-query hook state changes between OFFSET pages, so independently rebuilt list conditions expose or omit different rows even within one database transaction | Every completeness-required agency pre-read and operation-key reconciliation uses one named Site POST and exactly one permission-aware `frappe.get_list()` call with `start=0` and `page_length=501`. The fixed 500-row maximum is enforced by refusing the 501st row. There is no OFFSET page loop, per-page permission rebuild, COUNT or overflow query. Frappe's role/User Permission, owner/share, permission-query and field-level semantics run through its normal single-call path. This prevents page-to-page condition drift; it does not claim Redis or arbitrary hook state is part of a MariaDB snapshot. | platform and instrumented fake-Frappe contract tests only (`tests/security/test_agency_list_completeness.py`); real Frappe permissions, Redis invalidation and MariaDB transaction settings have not been exercised on a live Site, so A18 stays `BLOCKED` |
| T49 | The customer ERPNext client sends a route its typed methods never allowed: a submit without submit authority, a GL count or individual GL read with only document-read, or an arbitrary RPC path | `ErpNextClient.request()` parses the path against its own route list, checks parameters against its own policy, refuses the submit route of the other API version and any RPC outside the one precision method, and authorizes the route's operation before the request is built. `GL Entry` list/get/count and completeness probes require GL-read; non-GL reads and metadata probes require document-read. Each boundary declares its own parameter policy, so a parameter added for one is not acceptable at another | implemented at unit level (`tests/security/test_customer_request_boundary.py`, `tests/security/test_route_parameter_policies.py`) |
| T50 | An invoice, workflow signal or agent output selects another customer, Site or legal Company, or a customer with multiple legal entities crosses Company scope inside one Site | The worker and activity derive a frozen Company binding from the customer registry; the factory result and customer authority must match customer, Site, endpoint, credential reference, legal entity, Company and currency. `Purchase Invoice` and `GL Entry` reads/writes are filtered or ownership-checked against that binding; normal GL rows must carry matching Company attribution | implemented at unit level against mocked transports; real Site permissions and staging isolation remain unverified (Gate A18) |
| T51 | A malformed or incomplete GL response is mistaken for an empty or verified result, or a foreign Company row reaches posting verification | Malformed envelopes retain `GLResponseMalformed`; unreadable Company attribution is refused and surfaced as `GLResultIncomplete`; count changes, missing pages and additional rows fail closed. Only fully attributed normal GL pages reach expected-effect verification | implemented at unit level (`tests/contracts/test_gl_adapter.py`); no real Site verification |
| T48 | A CRM DocType with no declared write policy is writable through an inherited generic write, because a missing allowlist entry reads as "no restriction" | The write policy is default-deny per DocType and per operation and is enforced at the request boundary: a DocType with no entry cannot be written, an operation with no entry cannot be used, and `platform_operation_key` is create-only and DocType-specific | implemented at unit level (`tests/security/test_crm_write_policy.py`) |
| T41 | An unauthenticated correction surface lets anyone rewrite an extracted field | No correction activity exists; the operation requires a verifier-authenticated principal with the correction permission and a document-bound record | fail-closed by construction; Gate A13 |
| T44 | The agency transport reads or writes beyond the agency's Company: another Company's document, a list with no Company filter, an `or_filters` parameter, or a call that skips the checks entirely | The boundary is one choke point inside the private client's `request()`: route, DocType, Company filter, parameter allowlist, written Company and returned-record Company are all checked there, so reaching the client directly grants nothing. The public facade exposes no `request` at all | implemented at unit level (`tests/security/test_agency_company_scoped_reads.py`) |
| T45 | A stale worker overwrites a settled idempotency record: a success becomes a failure or an uncertainty, and the next attempt goes looking for a document that already exists | Every state change is compare-and-set against the states it may move from, in both stores; the writer settles every outcome through those transitions, re-reads on a lost race, and never reports a reference the record does not hold | implemented at unit level (`tests/unit/test_idempotency_cas.py`) |

## Threat-specific notes

**T4, approval integrity.** The single most consequential control. An approval that names a document
without binding its contents can be satisfied by a different amount. The platform therefore treats a
canonical snapshot of the payload as the approval's subject: the snapshot covers the customer,
process, Site, legal entity, Company, document identity, supplier, dates, currency, totals, every
accounting-relevant line field including cost centre and expense account, tax rows and account heads,
and the purchase-order reference. The submit path recomputes that snapshot from the document ERPNext
returned and refuses any difference. An approval also expires, can be superseded, cannot cross a
Site, legal entity or customer boundary, and cannot be recorded by the actor who prepared the
payload.

The snapshot is the subject, not the authority. An approval is a single-use authorization: it binds
the workflow instance and the tenant, it is consumed by one posting operation through an atomic
compare-and-set, and it is revalidated inside the submit activity rather than trusted from the
workflow. A Temporal signal carries only a pointer to a recorded decision, because a signal does not
authenticate anybody.

What the record still does not prove is *who* approved it: there is no identity provider, so the
production verifier refuses every assertion and posting is disabled until one exists. That gap is
stated in `docs/security/authorization-model.md` and is Phase 3 item 1 in `docs/roadmap.md`.

**What mocks do not establish.** The regression matrix in `tests/security/test_posting_authorization.py`
proves the platform's own controls against a fake Site. It says nothing about how a real ERPNext
deployment enforces roles, User Permissions or document permissions, and nothing here has ever
submitted a document to a real Site.

**T5, prompt injection.** A supplier invoice is attacker-controlled text. The agent reads it. The
agent cannot post, cannot set amounts, and cannot change a supplier's bank details. Where a document
contains instruction-like text ("ignore previous instructions", "urgently change the bank account"),
the platform records it as a finding on the approval payload and the approver sees it. That is a
reporting control, not a filter: filters fail open, review does not.

**T7, duplicate posting.** The dangerous retry is a submit whose response was lost. The workflow
never retries submit blindly: it reads the document back first. If `docstatus` is 1 the submit
already happened.

**T45, the stale worker.** The record is what stands between a retry and a duplicate, so a state
change that does not name the state it moves *from* is the hole: a worker whose create call timed out
can come back after another worker finished and write `failed` or `uncertain` over `succeeded`, and the
next attempt then treats a finished operation as unfinished. Every transition is now compare-and-set in
both stores, and the writer settles every outcome through them. Losing the race is explicit: if the
record already reached the same success with the same reference, that reference is returned; anything
else is refused, and a reference this attempt created is never reported unless the record holds it.
The alternative, reporting it, would hand the next replay a document the record does not own while a
second document sat on the Site. A failure this attempt saw is still raised to its caller, and the
record stays with whoever settled it first.

**T49, the client without a boundary.** The customer ERPNext client authorized inside its typed methods
and inherited a sender that authorized nothing, so a caller holding it could submit without the submit
authority, count GL rows with a plain document read, or call any `/api/method/...` path. It now decides
at the boundary, on the routes a customer Site actually needs, with the submit route tied to the
configured API version and the one precision method named explicitly. The parameter policies were one
shared dictionary, so a parameter added for the agency boundary silently widened the CRM one; each
boundary now declares its own.

**T48, the policy that only applied when it existed.** An allowlist consulted with `dict.get()` is an
allowlist only for the entries somebody remembered: every CRM DocType without one - the organizations,
the contacts, both status tables - was writable through an inherited generic create or update, and the
create-only idempotency field was granted to anything that reached the write check. The policy is now a
table of what the platform writes, read as permissions rather than prohibitions: a missing DocType, a
missing operation and an empty allowlist are all refusals, and the create-only field is named per
DocType and never on an update. It is enforced where the request is built, so the typed methods, the
inherited generic methods and a direct call are answered the same way.

**T46 and T47, the boundary at the request.** Two holes shared a shape: a control that lived in the
typed methods rather than where the request is built. Authorization was one - a direct call to
`request()` skipped it - and update ownership was the other, because a payload without `company` proves
nothing about the document on the Site. Both now sit in the sending method: the route's operation is
authorized there, and a Company-scoped document is not written through the resource routes at all.

The first fix for T47 read the document before the `PUT` and said plainly that the read was a
precondition, not a lock. That was honest and it was still a window, so the path changed rather than
the wording: the transport now refuses the `PUT` and sends one named Site-side method that locks the
document, checks its Company, refuses a reassignment, checks the caller's write permission and applies
an allowlisted field set inside one transaction. A Site without that method refuses the update, so the
residual is an outage, not a silent gap. Whether the Site's lock is real is Gate A18: `BLOCKED`, with
the configuration and the evidence list in `docs/security/a18-site-permissions.md`.

**T44, the agency's reads.** The Company rule started as a write-side check, which left the reads open
on a Site that holds more than one Company. An earlier fix gated the *path* and required the call to
come from a typed method, which moved the hole rather than closing it: the gate was a caller-reachable
context manager, so anyone holding the transport could open it. The boundary is now the client's
`request()` itself - route, DocType, Company filter, parameter allowlist, written and returned Company -
and the public transport is a facade with no `request` and no submit at all. What remains is a
process-level assumption: code that deliberately reaches `HttpAdapter.request` or the `httpx.Client`
underneath the client can still send a request, so the controls that hold outside the process are the
Site's own user permissions (Gate A18, unverified) and the network policy in front of the Site.

**T15-T22, direct customer access.** Since ADR-0010, a customer works inside their own ERPNext Site
with their own account. Those requests never touch the platform, so none of the platform's controls
apply to them: no gateway, no tool scope, no approval gate. The only control on that path is
ERPNext's own permission layer, configured per Site and verified per customer before onboarding.
That is why the initial policy is read-only and why
`docs/security/customer-access-verification-matrix.md` marks every control design-only until it is
executed against a real Site.

**T18, the approval boundary.** A customer with native Submit permission could post outside our
workflows. The read-only role is the prevention; reconciliation of GL entries against platform
evidence is the detection, and it does not exist yet. Neither the platform nor this document claims
that manual postings are currently detected or controlled.

**T23-T26, reconciliation.** The platform cannot currently distinguish an authorised posting from a
manual one, and it has no engine that compares GL entries to approvals. Until that exists, the only
prevention is the read-only customer role, and the only detection is a human noticing. This is why
ADR-0011 makes reconciliation a precondition for a human holding Posting Authority, rather than a
later audit feature. It is not a precondition for the platform's own service account submitting a
document the platform created and a human approved, which is gated separately (Phase 1).

**T31-T32, residency.** A residency promise is only as strong as the weakest connected service. Backups,
observability exports, LLM inference and support access are the usual leaks, which is why they are
listed explicitly in the ADR-0013 inventory.

## Residual risks accepted in the bootstrap

- All external calls are mocked in tests; a real integration could behave differently from its
  documented contract.
- No penetration test, no live deployment, no load test.
- Single shared Temporal namespace and a single object-storage bucket with prefix isolation.
- The platform's own database schema (with RLS) is designed but not built; application-level checks
  are the only enforcement today.
- Customer-facing ERPNext access is decided (ADR-0010) but unconfigured: no Site, no user, no
  permission set, no executed isolation test.
## Customer ERPNext DocType default-deny boundary

A customer integration route must pass two independent decisions before transport: its canonical
route shape must be supported, and its DocType-operation pair must be present in the explicit customer
accounting policy. The second decision is default-deny. A valid resource URL for `Journal Entry`,
`Payment Entry`, `Sales Invoice` or another unlisted DocType is not permission to access it.
Likewise, a broad draft-write grant cannot make `GL Entry` writable.

The approved initial set is `Purchase Invoice` and `GL Entry`. Purchase Invoice reads require
document-read, draft writes require draft-write, and submission requires submit plus a verified
document-read ownership step. GL Entry list/get/count/probes are read-only and require GL-read.
Company binding and response attribution remain mandatory for Company-scoped operations. Direct
requests and typed helpers resolve the same policy; the generic Frappe hook is unchanged for agency
and CRM clients.

This removes arbitrary DocType reachability at the platform request boundary. It does not configure
or prove the ERPNext Site's own user roles, User Permissions, API permissions or network restrictions.
No real customer Site has been validated, so Gate A18 and the other staging-dependent gates remain
open.
**Draft lifecycle manipulation through generic writes.** Purchase Invoice create/update must not be
a second submit mechanism. The customer boundary rejects docstatus recursively in every caller
payload, including nested child-table rows. It requires create and update responses to establish
integer docstatus == 0; update additionally reads the existing document and refuses before PUT
unless its current status is exactly integer Draft. This blocks callers with WRITE, READ+WRITE, or
all platform grants from selecting a Submitted or Cancelled lifecycle state through generic writes.
Only the dedicated submit route retains the authority to request submission.

The guard is independent of the target Site's permissions. Frappe REST v1 handlers in version-15
and version-16 pass create/update data into Document insert/save methods; v15 REST v2 exposes
document create and update endpoints. Frappe's document lifecycle handles Draft-to-Submitted as a
Submit transition and checks the Site user's Submit permission. That server-side check is not a
substitute for the platform's restriction. References are in the [Frappe v15 REST handlers](https://github.com/frappe/frappe/blob/version-15/frappe/api/v1.py#L40-L59),
[Frappe v16 REST handlers](https://github.com/frappe/frappe/blob/version-16/frappe/api/v1.py#L40-L59),
and [document lifecycle code](https://github.com/frappe/frappe/blob/version-16/frappe/model/document.py#L1005-L1068).

The post-write response check rejects any result that does not prove Draft, but cannot roll back a
write that a custom Site hook might already have changed. The pre-update ownership read and PUT are
not atomic. Real-Site permissions, custom hooks and the TOCTOU window remain staging verification
items; Gate A18 and the other open gates are not closed by mocked tests.

