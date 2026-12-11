# System boundaries

Each row states one system's authoritative responsibility, what it must not own, how the platform
reaches it, and where the boundary is enforced. Anything not in the "owns" column is not that
system's state; anything in the "must not" column is a defect if it appears there.

| System | Owns (authoritative) | Must not own | Platform reaches it through | Boundary enforced in |
| --- | --- | --- | --- | --- |
| Fuorix (**provisional**, ADR-0014) | Leads, customers, contacts, quotations, agreements and their signatures, service projects, milestones, operational tasks and assignments, teams and staff, time entries, client portal, operational billing records | Statutory accounting, general ledger, revenue recognition, financial statements, finance process state | `FuorixClient` over `/api/v1` (JWT) | `integrations/fuorix`, customer scope in `security/context.py`; **provisional**: the finance path must run with this adapter unconfigured, and the gaps Frappe CRM and ERPNext do not cover are recorded in ADR-0014 |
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
| Fuorix has invoices and payments; ERPNext also has invoices and payments | Fuorix keeps **operational billing** for agency services (what the agency bills its customers, tracking whether it was paid). Official accounting, statutory invoices, revenue recognition and financial statements live in the **agency's own ERPNext Site**. A Fuorix invoice is a commercial reference; it is not a ledger entry. The platform may copy a reference id, never a balance. |
| Euron has approvals; the platform has approvals | Euron approvals govern **whether an agent may invoke a tool**. Platform approvals govern **whether a financial transaction may be posted**. Both can exist for one step; neither substitutes for the other, and a Euron approval never satisfies a platform approval requirement. |
| Fuorix has operational tasks; Temporal has process state | Fuorix holds the human-facing task ("chase this supplier for a corrected invoice"). Temporal holds the process instance state. A Fuorix task id may be referenced by a workflow; the workflow does not store task status as its own. |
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
