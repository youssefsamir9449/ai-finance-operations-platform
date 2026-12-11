# Customer isolation

Isolation is a property of the deployment and of the code path, not of a prompt. This document
states what isolation means per layer, what enforces it, and what remains unverified.

## Isolation layers

| Layer | Mechanism | Enforced by | Verified today |
| --- | --- | --- | --- |
| Accounting data | One ERPNext Site and one database per customer, provisioned independently | Press + per-Site credentials | No. Design only; no Site has been provisioned |
| Accounting credentials | One API key/secret pair per customer per Site, stored in OpenBao under a per-customer path | `OpenBaoClient` + gateway | No. Adapter contract only |
| Agent execution | One Euron project per customer; Client Finance Agent bound to that project | Euron project API key + platform mapping | No. Contract only; Euron project boundaries are not accepted as proof on their own |
| Agent tool scope | The platform mints a per-run tool scope: one customer, one Site, an allowlist of operations | `security/context.py::build_tool_scope` | Yes, at unit level |
| Platform storage | `customer_id` on every customer-scoped row; PostgreSQL RLS keyed to `app.current_customer` | Application + RLS | Application-level check tested; RLS schema not yet written |
| Documents | Object keys prefixed per customer; per-customer encryption keys in OpenBao (target) | Storage contract | No. Contract only |
| Evidence | Evidence chains partitioned by customer and process instance | `domain/evidence.py` | Yes, at unit level |
| Backup and recovery | Per-Site backup policy in Press; per-customer restore drill | Press | No. Design only |
| **Human access** | Customer-specific URL and Site, individual ERPNext identities, Company-level restriction, server-side permission enforcement | ERPNext's own permission layer (ADR-0010) | No. Design only; see `docs/security/customer-access-verification-matrix.md` |

## The mapping is the control

Every write path resolves, in this order:

1. The authenticated actor (human or agent) and its `ActorContext`.
2. The platform customer key the request is about.
3. The client-to-Site binding: `site_name`, `site_url`, `secret_path`, `legal_entities`,
   `company_currency`.
4. The legal entity within that Site.
5. The ERPNext document.

A missing binding is a hard failure (`UnknownCustomer`), never a fallback to a default Site. A legal
entity not listed in the binding is a hard failure (`UnknownLegalEntity`), even when the Site
contains it. This is what stops "the agent was scoped to customer A but wrote to A's second company
that it was never authorised for".

## Human access isolation

Since customers log into their own Site directly (ADR-0010), isolation has a human dimension that
does not pass through the platform at all.

**Design requirements**

1. **One URL per customer Site.** No shared hostname that lets a customer infer another's, no shared
   Site, no shared database.
2. **Individual identities.** Each customer user has their own account in their own Site's user store.
   No shared logins, no accounts reused across customers, and no agency or agent account shared with a
   customer.
3. **Company restriction.** Where a Site holds several legal Companies, each user's visibility is
   restricted with Frappe `User Permission` entries on `Company`, applied to the doctypes that matter.
   A user must not see another Company's records, reports, attachments or search results.
4. **Server-side enforcement.** Permissions are enforced by ERPNext on every request, including API
   requests. Hiding navigation or buttons is not a control.
5. **Separate credentials from the platform's.** Customer user passwords live in ERPNext's user store
   and are never stored in OpenBao as platform integration secrets. The platform's per-customer
   service account is a different identity with different permissions.
6. **Files, reports and exports.** Customer documents are private files, not public URLs. Reports and
   exports are role-scoped, and an export must not become a way to read a Company the user cannot see.

**Implemented and verified today: none of the above.** No Site, no customer user, no permission set.
The platform-side isolation controls that do exist (mapping, gateway scope checks, tool scopes) are
unit tested but protect only the platform's own API path. **The gateway does not protect a request
made straight through the ERPNext UI.**

## Four kinds of isolation

| Kind | Question it answers | Where it is enforced | State |
| --- | --- | --- | --- |
| **Data isolation** | Can customer A's records be read by B? | Separate Site and database per customer | design-only |
| **Human access isolation** | Can a person reach a Site or Company they are not assigned? | ERPNext accounts, roles, `User Permission` on Company | design-only |
| **Operational access isolation** | Which agency employee may touch which Site? | Individually assigned ERPNext accounts per Site, no blanket access (ADR-0012) | design-only |
| **Deployment isolation** | Where does the data physically live, and does it stay there? | Per-customer deployment target and region, whole-data-plane residency (ADR-0013) | design-only |

Residency is part of isolation: backups, logs, evidence, document-processing locations and LLM
providers are all in scope, not only the ERPNext database. A customer is not isolated if their data
leaks into another geography through a backup bucket or a third-party processor.

## What isolation does not rely on

- Euron project membership alone. The gateway re-checks the customer scope on every call, because
  an agent's tool call is not evidence of which customer it is allowed to touch.
- Prompt instructions. A system prompt that says "only touch customer A" is a hint, not a control.
- Network position. Two customers' services may share a cluster; the credential and the mapping do
  the work.
- A single shared ERPNext Site with permission rules. Not accepted: one Site per customer.
- The platform's gateway for customer-originated traffic. A customer's browser talks to ERPNext
  directly; ERPNext's own permission layer is the only control on that path.

## Cross-customer leakage tests that must exist before any live deployment

1. A Client Finance Agent bound to customer A calls an ERPNext operation naming customer B's Site →
   denied at the gateway, before any HTTP call.
2. A request with a valid actor and a customer key it is not bound to → denied.
3. A legal entity present in the Site but absent from the binding → denied.
4. An evidence read for a process instance of another customer → denied.
5. A tool scope minted for one run, replayed for a second run of a different customer → denied.

Tests 1, 2, 3 and 5 exist at unit level today (`tests/security/`). Test 4 needs the persistence
layer that is not built yet, and is listed as unresolved in `docs/roadmap.md`.

## Residual risks

Per-customer deployment targets and residency policies (ADR-0013) are **design-only** and are tracked
as Gate E in `docs/architecture/release-gates.md`.

These are open decisions, and they are also **pre-launch requirements**: none of them is acceptable
for a multi-customer launch as it stands.

- **Shared Temporal namespace.** Process instances for all customers share one namespace and one
  task queue. Isolation today comes from workflow ids and activity-level authorization, not from the
  namespace. **A per-customer namespace (or per-customer cluster) is required before any
  multi-customer launch.**
- **Shared object-storage bucket.** Key prefixes are not isolation. **A per-customer bucket with
  per-customer credentials, or per-customer encryption keys, is required before any multi-customer
  launch.** Prefix-only separation is explicitly not accepted as the isolation control.
- **Single OpenBao instance.** Path-level policy per customer, not a separate seal per customer. A
  per-customer path policy is acceptable for launch only if the policy is enforced and audited; a
  separate seal is the stronger option and remains open.

The same three items appear in `docs/roadmap.md` as gate conditions, so they cannot be lost in a
design note.

## The approval envelope

Isolation does not stop at the Site binding. An approval binds the customer, Site, legal entity,
Company, process, workflow instance and document subject, and the submission boundary compares all of
them again before ERPNext is called. Two customers with byte-identical invoice data therefore hold
different authorizations, and an approval from one cannot submit in the other: the mapping, the gateway
scope and the approval envelope each refuse it independently.

The posting claim adds the last piece: an approval authorizes exactly one posting operation. A second
attempt, a replayed signal or a concurrent worker cannot reuse it, and an idempotent retry of the same
operation can. In-memory approval storage is test-only; production needs a durable store before posting
is enabled at all.
