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

## What isolation does not rely on

- Euron project membership alone. The gateway re-checks the customer scope on every call, because
  an agent's tool call is not evidence of which customer it is allowed to touch.
- Prompt instructions. A system prompt that says "only touch customer A" is a hint, not a control.
- Network position. Two customers' services may share a cluster; the credential and the mapping do
  the work.
- A single shared ERPNext Site with permission rules. Not accepted: one Site per customer.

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
