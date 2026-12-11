# System boundaries

Each row states one system's authoritative responsibility, what it must not own, how the platform
reaches it, and where the boundary is enforced. Anything not in the "owns" column is not that
system's state; anything in the "must not" column is a defect if it appears there.

| System | Owns (authoritative) | Must not own | Platform reaches it through | Boundary enforced in |
| --- | --- | --- | --- | --- |
| Frappe CRM (agency Site, ADR-0015) | The agency's sales CRM: leads, contacts, organizations, deals and sales pipeline status. It is the agency's internal CRM, **not** a CRM installed on customer Sites | Statutory accounting, general ledger, contracts, finance process state, customer financial records, platform mappings | `FrappeCrmClient` over the Frappe REST API with the agency Site's service credential | `integrations/frappe_crm`; agency-internal operations in `security/policy.py`, which never carry a customer scope |
| Agency ERPNext (agency Site, ADR-0015) | The agency's own operational and accounting records: quotations, projects, tasks, timesheets, sales invoices, payments and the agency's general ledger | Customer accounting (that is the customer's own Site), customer relationships, agent runs, finance process state | `AgencyErpNext` over the same agency Site connection, using the shared Frappe REST client | `integrations/erpnext/agency.py`; drafts only, and every call is an agency-internal operation |
| ERPNext (customer Sites, ADR-0003) | See the ERPNext row below | — | — | — |
| Euron | Agent definitions, teams, runs, tool calls, run history, checkpoints, run budgets, run-level tool approvals | Customer contracts, accounting records, financial process state, official financial approvals | `EuronClient` over `/api/v1` with a project API key | `integrations/euron`, tool scopes minted by the gateway |
| ERPNext | Chart of accounts, general ledger, journal entries, purchase and sales invoices, payments, suppliers, customers within the accounting environment, taxes, bank accounts, reconciliation, accounting periods, financial statements. It is also the **customer-facing accounting application**: each customer logs into their own Site directly (ADR-0010) | Customer relationships, contracts, operational tasks, agent runs, finance process state | Two separate paths: `ErpNextClient` over the API with per-customer service credentials, and the customer's own browser over the Site's web interface | `integrations/erpnext` for the API path; ERPNext's own permission layer for the UI path. One Site per customer |
| Frappe Press | Site lifecycle, bench management, app deployment and updates, backups, restore, Site-level monitoring. **Infrastructure only: not a customer interface, no customer accounts** (ADR-0008) | Customer business records, business customer registry, accounting data, any customer-facing surface | `FrappePressClient` over `/api/method/press.api.*`, used by the operations team | `integrations/frappe_press` |
| Temporal | Durable execution state of each finance process instance: history, timers, retries, signals, versioning | Finance business rules, authorization decisions, approval records, accounting state | Temporal SDK, task queue `finance-processes` | `temporal/`, workflow definitions |
| Docling | Parsing, layout, table and text extraction from documents | Business validation, invoice decisions, financial calculation | `DoclingAdapter` (service contract; library adapter for local use) | `integrations/docling` |
| OpenBao | Secret values, rotation, revocation, secret-access audit | Business configuration, customer mapping | `OpenBaoClient` (KV v2) | `integrations/openbao` |
| Object storage | Original documents and derived evidence bytes | Metadata authority, decisions | S3 API via the storage contract | `storage/` |
| This platform | Finance process definitions, approval policy and snapshots, cross-system authorization context, client-to-Site and client-to-agent mappings, idempotency records, evidence metadata and correlation, integration health, **expected accounting effects and reconciliation results** | Any of the above systems' authoritative state. It does not own the ledger, and reconciliation never becomes a second one | — | — |

## The "never build" list

This repository must never contain: a CRM, a contract management application, a general
agency-management system, a general ledger, a parallel accounting database, a document parser, an
agent runtime, a second finance process engine, a duplicate Site-management platform, a
secrets-management product, a second client portal, a generic workflow builder, or a second
authorization system without a demonstrated need.

## Ownership collisions and their resolution

| Overlap | Resolution |
| --- | --- |
| The agency's ERPNext has invoices and payments; a customer's ERPNext has invoices and payments | They are different books for different parties. Agency invoices, payments and the agency's ledger live in the **agency's own ERPNext Site**; a customer's statutory books live in **that customer's Site**. Neither Site holds the other's records, and the platform copies a document reference, never a balance, from either. |
| Euron has approvals; the platform has approvals | Euron approvals govern **whether an agent may invoke a tool**. Platform approvals govern **whether a financial transaction may be posted**. Both can exist for one step; neither substitutes for the other, and a Euron approval never satisfies a platform approval requirement. |
| ERPNext has tasks; Temporal has process state | A native ERPNext `Task` holds the human-facing work ("chase this supplier for a corrected invoice"), in the agency's ERPNext for agency work and in a customer's Site where the work belongs to that customer. Temporal holds the process instance state. A task name may be referenced by a workflow; the workflow does not store task status as its own. |
| Frappe CRM has contacts and organizations; the platform maps customers | CRM owns the agency's relationship records. The platform owns the **mapping** from its customer key to the CRM organization, contact and deal references and to the customer's ERPNext Customer. The platform never becomes the CRM's record store and CRM access never implies ERPNext or customer scope. |
| Press has Site state; the platform needs to know which Site is whose | Press owns Site infrastructure state. The platform owns only the **mapping** (customer → Site name/URL → secret reference), marked as a reference to Press state, not a copy of it. Press is never the customer's entry point; the customer reaches the Site directly. |
| ERPNext is both our system of record and the customer's application | Not a collision: one system, two access paths. The customer's path is governed by ERPNext's own users and permissions (read-only initially); our path is governed by the gateway and per-customer service credentials. Neither path writes accounting state the other owns. |
| The platform reconciles accounting effects; ERPNext owns the ledger | Not a collision. ERPNext is the accounting authority; the platform **detects and compares** effects against its approvals (ADR-0011). It reads GL entries, never writes or corrects them, and never keeps a balance. |
| Langfuse has agent traces; the audit trail needs traces | Langfuse may hold LLM traces for evaluation. The financial audit trail is ERPNext documents plus platform evidence records. If Langfuse is dropped, no audit requirement is lost. |
| Docling produces extraction artifacts; the evidence store needs the extraction | The extraction output is a derived artifact, stored with its source document hash and the Docling version. It is evidence, not an accounting record. |

## Where enforcement lives

Authorization, customer scope and approval separation are enforced in the platform backend and the
integration gateway. Prompt instructions, agent system prompts and Euron project boundaries are
defence in depth, never the control itself. A Euron project boundary is not accepted as proof of
customer isolation; the gateway re-checks the customer scope on every call.
