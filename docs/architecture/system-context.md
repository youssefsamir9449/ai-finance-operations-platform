# System context

## The business being served

A one-person-owned, AI-operated finance operations agency. It runs the finance and accounting
function for several external customers at once: bookkeeping, accounts payable, accounts
receivable, bank reconciliation, GL preparation, close, reporting, FP&A and treasury. Customers do
not operate ERP infrastructure; the agency does, on their behalf, and must be able to prove to each
customer what was done, by whom, on which document, with which approval.

That creates three different kinds of worker, and they must not blur:

| Workforce | Who it serves | Scope |
| --- | --- | --- |
| Company Agents | The agency itself | Agency operations, delivery coordination, internal reporting. No automatic access to raw customer financial data. |
| Client Finance Agents | One authorised customer | Only the legal entities explicitly assigned to that agent, only that customer's ERPNext Site. |
| Risk & Quality Agents | The agency's control function | Independent review of decisions and evidence. No preparation, no posting. |

## Actors

| Actor | Interacts with | Authenticated by |
| --- | --- | --- |
| Agency staff (human) | Platform approval interface, Fuorix, ERPNext UI | Platform identity (later: SSO), Fuorix JWT, ERPNext session |
| Human approver (the owner, or a delegated reviewer) | Platform approval interface | Platform identity, with an explicit approval permission |
| Client Finance Agent | Platform tool gateway → Docling, ERPNext, evidence store | Euron run identity, minted per run |
| Risk & Quality Agent | Platform evidence and review surface | Euron run identity with review-only permissions |
| Customer contact | Fuorix client portal (commercial and operational) | Fuorix portal login |
| Customer user (accounting) | **Their own ERPNext Site, directly, in the native ERPNext interface** | An individual ERPNext account in that customer's Site only (ADR-0010) |
| Agency staff supporting a customer | The customer's ERPNext Site, where explicitly authorized, plus the platform | Individual platform identity and an individual ERPNext account on that Site |
| Platform operator | Infrastructure only | Infrastructure credentials, never customer data |

## External systems and their role

| System | Role in the operating model |
| --- | --- |
| Fuorix (`ahmadshahzadl/agency-ops`) | CRM, customers and contacts, quotations, agreements, projects and operational tasks, time tracking, client portal |
| Euron Open AgentOS (`euron-sde-team/euron-open-agent-os`) | Agent definitions, teams, runs, tool calls, budgets, run history, agent-level approvals |
| ERPNext (`frappe/erpnext`) | The accounting system of record **and the customer's own accounting application**: one Site per customer, plus one Site for the agency itself. Customers log into their own Site directly (ADR-0010) |
| Frappe Press (`frappe/press`) | Site lifecycle, bench management, deployment, backups, infrastructure monitoring |
| Temporal (`temporalio/temporal`) | Durable execution of finance process instances |
| Docling (`docling-project/docling`) | Document parsing and layout/table extraction |
| OpenBao (`openbao/openbao`) | Secret storage, rotation, access audit |
| S3-compatible storage (SeaweedFS optional) | Original customer documents and derived evidence files |
| OpenTelemetry collector | Traces, metrics, logs correlation |
| Langfuse (optional) | LLM traces, evaluation, token cost. Never the financial audit trail |
| OpenFGA (optional, deferred) | Relationship-based authorization, only if the platform's own model proves insufficient |

## Primary flows

1. **Onboarding.** A customer is won in Fuorix (lead → quote → agreement → project). The platform
   provisions a dedicated ERPNext Site through Press, creates the customer's Euron project and its
   Client Finance Agent, and records the client-to-Site, client-to-project and legal-entity
   mappings. Every step is idempotent and re-runnable.
2. **Document intake.** A supplier invoice arrives (email, upload, or customer portal). The platform
   stores the original, extracts it with Docling, and starts a Temporal workflow instance.
3. **Finance process.** The workflow runs deterministic validation, asks a bounded Euron agent for
   analysis, produces a payload, requests human approval bound to that exact payload, creates the
   draft in the customer's ERPNext Site, submits only after approval, reads the document back, and
   records correlated evidence.
4. **Control.** A Risk & Quality agent reviews evidence independently. Its findings are evidence,
   not postings.
5. **Reporting.** Customer-facing financial statements come from the customer's ERPNext Site. The
   platform never computes or stores an authoritative balance.

## Two customer-facing surfaces

A customer interacts with two different systems, for two different reasons, and they must not be
confused:

| Surface | What the customer does there | System |
| --- | --- | --- |
| **Accounting** | Opens their own URL, logs in with their own account, views their records, authorized reports and statements, the attachments they are entitled to, and exports or prints where permitted | **Their own ERPNext Site, directly** (ADR-0010). Read-only in the initial policy |
| **Commercial and operational** | Projects, tasks, quotations, agreements, delivery communication, document exchange | Fuorix client portal |

ERPNext is therefore not an internal-only accounting backend: it is the customer's accounting
application as well as our system of record. Press remains internal infrastructure and is never a
customer interface (ADR-0008).

The three agent roles are unchanged: Company Agents (agency operations, no automatic access to raw
customer financial data), Client Finance Agents (one customer, explicitly assigned legal entities),
Risk & Quality Agents (review only, no preparation or posting).

## Access paths and deployment location

Three access paths reach a customer's accounting environment, and they are not interchangeable:

| Path | Who | Control |
| --- | --- | --- |
| Human, direct | Customer users in their own Site; agency staff with an individual account on that Site | ERPNext permissions (ADR-0010) |
| Service, through the gateway | The platform, with a per-customer service account | Gateway scope checks plus ERPNext permissions (ADR-0002, ADR-0012) |
| Emergency | A named individual under break-glass, time-limited and alerted | Documented procedure plus audit (ADR-0012) |

A customer's Site may also run in a region chosen for that customer (ADR-0013), so two customers can
be identical in architecture and different in deployment target, region and residency policy. That does
not change the model: still one Site per customer (ADR-0003), still direct customer access (ADR-0010).

## Trust boundaries

- Between the internet and Fuorix/Press/ERPNext: their own authentication, TLS, and (for ERPNext)
  per-Site isolation.
- Between the platform and every external system: the integration gateway, which holds credentials,
  enforces customer scope, applies idempotency, and records evidence. Nothing else in the platform
  talks to an external system.
- Between agent execution and the outside world: Euron's tool layer, where every tool the platform
  exposes is a scoped call into the gateway, not a raw credential.
- Between customers: the client-to-Site registry, per-customer credentials, per-customer Euron
  projects, and row-level scoping in platform storage.
