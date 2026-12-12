# Data ownership matrix

One row per authoritative record. "Platform stores" is what this repository may persist. If a value
is a copy, it is marked **derived** and must be rebuildable from the owner, with the source
reference preserved.

| Record | Authoritative owner | Platform stores | Notes |
| --- | --- | --- | --- |
| Leads, opportunities and pipeline | Frappe CRM (agency Site) | nothing (read-through reference only) | Not cached; the platform queries the CRM when it needs it |
| Agency contacts and organizations | Frappe CRM (agency Site) | `crm_organization`, `crm_contact` references in the customer mapping | The platform's `customer_id` is an internal identifier, not a second CRM record |
| Deals and sales activity | Frappe CRM (agency Site) | `crm_deal` reference, when a deal is linked to an engagement | Reference only; deal stage and value are read from the CRM |
| Contracts, agreements, signatures | This platform | contract metadata, service scope, lifecycle state, signed-document reference | The platform owns the engagement lifecycle and references the signed document; it never renders or stores contract text, and no e-signature service is built (ADR-0015) |
| Agency quotations | Agency ERPNext | `quotation` reference on the engagement | ERPNext owns the document and its status |
| Agency projects, tasks and timesheets | Agency ERPNext | `agency_project` reference, and a task reference on a process step that created one | Status and time are ERPNext's; the platform does not mirror them |
| Agency staff and teams | Agency ERPNext / Frappe HR (optional) | nothing | Approver identity comes from platform identity |
| Customer identity mapping | This platform | `customer_id`, the agency ERPNext `Customer` name, the customer's Site name and legal entity codes | The one place the cross-system mapping lives |
| Creation of an agency ERPNext `Customer` for a CRM-originated customer | This platform (`onboarding/customer_lifecycle.py`) | the `crm_organization`, `crm_deal` and `erpnext_customer` references, once the links exist on both sides | The CRM can also create a Customer from a Deal on its own Sales Order and Quotation paths; the platform links the Customer to the Deal first so those paths find it instead of creating a second one. One Customer per CRM Organization, not per Deal |
| Finance process instance state | Temporal | a derived, rebuildable projection for the control interface | Projection rows carry `workflow_id`, `run_id`, `state`, `updated_at`, marked derived |
| Finance process definitions and policies | This platform | versioned policy documents, rule configuration | Code and config in this repository |
| Agent definitions, teams, runs, tool calls, budgets | Euron | `euron_project_id`, `euron_agent_id`, `euron_run_id` references | Run history is never mirrored |
| ERPNext Site infrastructure state | Frappe Press | Site name, URL, plan reference, secret path | Marked derived from Press |
| Customer accounting records (GL, invoices, payments, journals) | The customer's ERPNext Site | nothing authoritative; only `site`, `doctype`, `document_name`, `docstatus` read back at verification time | Never a balance, never a ledger copy. Customer users read these records **directly in their own Site** (ADR-0010); the platform is not in that path and stores nothing from it |
| Customer user accounts and their permissions | The customer's ERPNext Site | nothing | Never mirrored, never stored in OpenBao as platform secrets |
| Customer attachments and files | The customer's ERPNext Site (files) and object storage (original documents) | object key, hash, metadata for platform-received documents | Files uploaded inside ERPNext stay in ERPNext; the platform does not copy them |
| Agency accounting records | The agency's own ERPNext Site | same as above | The agency's Site is separate from every customer Site (ADR-0015); the platform reads references, never balances |
| Original documents | Object storage | object key, SHA-256, size, MIME type, uploader, retention class | Bytes live in object storage, metadata here |
| Derived extraction artifacts | Object storage + Docling output | object key, SHA-256 of source, Docling version, page/table counts | Marked derived |
| Financial approval decisions, payload snapshots and posting claims | This platform | immutable envelope (customer, process, workflow, Site, entity, Company, doctype, subject), canonical snapshot and version, payload hash, authenticated approver and authorization context, decision, timestamps, single-use posting claim, lifecycle state | The one financial record this platform owns |
| Evidence and audit correlation | This platform (metadata) + ERPNext (accounting) | evidence chain records, correlation ids, read-back results | Append-only, hash-linked |
| Expected accounting effect | This platform | a per-posting expectation derived from the approved payload, stored with the approval snapshot | An expectation, never a balance and never a ledger (ADR-0011) |
| Reconciliation results and discrepancy records | This platform | per-posting state, comparison, observation source, resolution | Immutable; the accounting records themselves stay in ERPNext |
| Deployment target and residency policy | This platform | references to infrastructure state plus the policy per customer | References only: no secret values, no infrastructure authority (ADR-0013) |
| Secret values | OpenBao | secret path reference only | Never a value |
| LLM traces | Langfuse (if adopted) | `langfuse_trace_id` reference | Optional; no audit dependency |
| Integration health | This platform | per-dependency status, last check, error class | Operational metadata |
| Idempotency records | This platform | operation key, request hash, external reference, result | Required to make replays safe |

## Rules

1. No two systems own the same authoritative state. A collision is resolved in
   `system-boundaries.md` before code is written.
2. Every derived value carries its source reference and the timestamp it was read.
3. Deleting platform data must never destroy the only copy of anything in the "authoritative owner"
   column.
4. An approval snapshot is immutable. A correction is a new snapshot that supersedes the old one;
   the old one stays.
5. ERPNext stays the sole ledger. The platform's expected-effect representation is an assertion about a
   posting, not a second set of books, and it is never summed into a balance.
6. The platform's database is designed for PostgreSQL with `customer_id` on every customer-scoped
   table and row-level security policies keyed to the tenant set per transaction. The bootstrap
   does not yet ship that schema; it is specified in `docs/security/authorization-model.md`.
