# ADR-0015: Retire Fuorix and adopt the native Frappe stack

- **Status**: accepted
- **Date**: 2026-12-11
- **Supersedes**: [ADR-0014](ADR-0014-fuorix-provisional-and-native-frappe-coverage.md)

## Context

ADR-0014 kept Fuorix as a provisional dependency for agency operations and established that the
native Frappe stack covered most of what Fuorix provided. "Provisional" turned out to be the wrong
shape for a Foundation decision: it left a fourth system in the architecture with no owner, no
upgrade path and no upstream machine credential, while the agency already needs Frappe CRM and
ERPNext for the same work.

This ADR makes the decision definitive. Fuorix is retired from the selected architecture. It is no
longer a runtime or deployment dependency, and no part of the platform requires it.

## Decision

The agency stack is native Frappe:

| System | Role |
| --- | --- |
| **Frappe CRM** | The agency's sales CRM: leads, contacts, organizations, deals and the sales pipeline |
| **Agency ERPNext** | The agency's own operational and accounting records: quotations, projects, tasks, timesheets, sales invoices, payments and the agency's general ledger |
| **AI Finance Operations Platform** | The control plane: customer relationships and mappings, service catalog, contracts and engagement lifecycle, cross-system orchestration, finance workflows, approvals, evidence, agent coordination and agency-wide operational visibility |
| **Customer ERPNext Sites** | Each customer's own accounting authority, unchanged and isolated |

The platform does not become a CRM, an ERP, a project-management system or an accounting
application. It holds mappings, workflow state, approvals and evidence, and it reads and writes the
systems that own the records.

### Why the native stack

- **It is the same framework the platform already integrates.** The ERPNext adapter, the REST
  client, the error model, the retry and idempotency conventions, the pinned-source discipline and
  the token authentication are already in place. Fuorix needed a second authentication model (a
  service *user*, because Fuorix has no machine credential), a second API shape and a second
  evidence trail.
- **The capabilities are upstream, not ours.** Quotations, projects, tasks, timesheets, invoices,
  payments and the ledger are ERPNext DocTypes with their own validation and permissions. CRM
  leads, deals, organizations and contacts are Frappe CRM DocTypes. Building or maintaining a
  parallel operational stack duplicates work the agency can already do in a UI its staff will use.
- **One deployment model.** CRM and ERPNext are Frappe apps on one agency Site, so one credential
  section, one client, one failure model, one upgrade path.
- **Isolation stays where it was.** The agency's Frappe Site is not a customer Site. Customer
  finance work still runs per customer, against that customer's own Site, with its own credentials.

> **Version-baseline note (2026-12-12):** The pins below record the original 2026-12-11 decision. The Agency Site version baseline is superseded by [ADR-0016](ADR-0016-agency-site-frappe-16-baseline.md); the system ownership and customer-isolation decisions in this ADR remain in force.

### Version compatibility (verified from the pins, not from product pages)

| App | Pin | Declared Frappe dependency |
| --- | --- | --- |
| Frappe Framework | `fcf94125c523f1eecbd84f5fa4d59233a096b2b9` (`17.0.0-dev`) | - |
| Frappe CRM | `804e87c532a2ca28d85d0345cdf3f6ff415f9ffc` | `frappe >=16.63.0,<=17.0.0-dev` (`pyproject.toml`) |
| ERPNext | `58f9eef4af9a05a9a37e20d095716f0da49e7edf` (`17.0.0-dev`) | `frappe >=17.0.0-dev,<18.0.0` (`pyproject.toml`) |

The three pins are mutually satisfied, so one agency Site can host Frappe CRM and ERPNext together.
Frappe CRM is built for that coexistence rather than merely tolerating it: at the pin it ships
`crm/integrations/erpnext/` modules, doc events on `Quotation` and `Sales Order`, client scripts that
pre-fill those documents from CRM records, and an `ERPNext CRM Settings` DocType whose
`create_customer_in_erpnext` switch is the upstream mechanism for the CRM-to-ERP customer handoff.

This is a compatibility statement about the pinned source and its declared constraints. It is not a
claim that a Site with all three apps installed has been exercised by this repository.

## Capability ownership

| Capability | Authoritative owner | Scope |
| --- | --- | --- |
| Leads and sales pipeline | Frappe CRM | Agency acquisition and sales |
| Contacts and organizations | Frappe CRM | Agency CRM records |
| Deals and sales activities | Frappe CRM | Agency sales pipeline |
| Customer identity and platform mapping | Platform | Internal customer identity and cross-system references |
| Contracts and engagement lifecycle | Platform | Contract metadata, service scope, lifecycle, renewal, signed-document references |
| Quotations | Agency ERPNext | Commercial quotations |
| Agency projects | Agency ERPNext | Project records and delivery structure |
| Operational tasks | ERPNext | Native tasks linked to projects |
| Timesheets | ERPNext | Staff time recording and billable time |
| Agency invoices and payments | Agency ERPNext | Official agency billing and accounting |
| Customer accounting | Each customer's ERPNext Site | Statutory books, invoices, payments, journals and GL |
| Finance workflow state | Temporal | Durable finance process execution |
| Agents and agent runs | Euron | Agent runtime and execution |
| Financial approvals and evidence | Platform | Approval authority and evidence chain |
| Documents and extraction | Object storage + Docling | Original files and extracted artifacts |
| Secrets | OpenBao | Credentials and access policies |
| Site lifecycle | Frappe Press | Internal infrastructure management |

Rules that follow from the matrix:

- Frappe CRM is the **agency's** CRM. It is not installed on customer Sites by default.
- The agency's ERPNext environment is **separate** from every customer ERPNext Site.
- Each customer keeps an isolated ERPNext Site and database, and a Site may hold several legal
  Companies. That model is unchanged by this ADR.
- The platform is the authority for its own customer-to-Site, engagement, workflow and agent
  mappings. It does not store authoritative copies of CRM, ERP, ledger, project or timesheet records.
- CRM read/write access does not imply ERPNext submit authority, and neither implies customer scope.

## What was verified, what was implemented, what remains unverified

| Category | Meaning in this repository |
| --- | --- |
| Verified upstream capability | Established by reading the pinned source: DocTypes, required fields, autoname rules, API routes, declared app dependencies |
| Implemented adapter | Typed client code in `src/finance_platform/integrations/` with the platform's error, retry, idempotency and authorization conventions |
| Mocked contract test | The adapter exercised against an `httpx` transport double that replays pinned response shapes; no network, no Site |
| Requires a real deployment | Anything that needs a running Frappe Site: app installation, permissions actually granted, DocType availability, live authentication, real document creation, ledger effects |

No live Frappe or ERPNext Site exists for this project. Nothing in this ADR, and nothing in the
adapters, is evidence of live behaviour.

### Verified upstream capabilities

Frappe CRM at the pin, `crm/fcrm/doctype/`: `CRM Lead`, `CRM Deal`, `CRM Organization`, `CRM Task`,
`CRM Contacts` (child table), `CRM Lead Status`, `CRM Deal Status`, `ERPNext CRM Settings`, among
45 DocTypes in the module.

- `CRM Lead`: `naming_series` autoname; `first_name` and `status` required; `email`, `organization`,
  `source`, `industry`, `job_title`, `website`, `mobile_no`, `converted` present.
- `CRM Deal`: `naming_series` autoname; `status` required; `organization`, `lead`, `contact`,
  `deal_owner`, `expected_deal_value`, `expected_closure_date`, `currency` present.
- `CRM Organization`: autoname by `organization_name`.
- `CRM Contacts`: a child table (`istable: 1`); contact records themselves are the framework's
  `Contact` DocType, which the CRM app extends.

ERPNext at the pin, required fields as declared in the DocType JSON:

| DocType | Required fields (declared) | Submittable |
| --- | --- | --- |
| `Customer` | `customer_name`, `customer_type` | no |
| `Quotation` | `naming_series`, `quotation_to`, `company`, `transaction_date`, `order_type`, `currency`, `conversion_rate`, `selling_price_list`, `price_list_currency`, `plc_conversion_rate`, `items`, `status` | yes |
| `Project` | `project_name`, `company`, `naming_series` | no |
| `Task` | `subject` | no |
| `Timesheet` | `naming_series`, `time_logs` | yes |
| `Sales Invoice` | `naming_series`, `customer`, `company`, `posting_date`, `currency`, `conversion_rate`, `selling_price_list`, `price_list_currency`, `plc_conversion_rate`, `items`, `debit_to` | yes |
| `Payment Entry` | `naming_series`, `payment_type`, `posting_date`, `company`, `paid_from`, `paid_from_account_currency`, `paid_to`, `paid_to_account_currency`, `paid_amount`, `source_exchange_rate`, `base_paid_amount`, `received_amount`, `target_exchange_rate`, `base_received_amount` | yes |

Child tables: `Quotation Item` (`item_name`, `qty`, `uom`, `conversion_factor`, `ordered_qty`
required), `Sales Invoice Item` (`item_name`, `uom`, `conversion_factor`, `rate`, `amount`,
`base_rate`, `base_amount`, `income_account`, `cost_center` required), `Timesheet Detail` (no
declared required field; `activity_type`, `from_time`, `hours`, `project`, `task`, `is_billable`
present), `Payment Entry Reference` (`reference_doctype`, `reference_name` required).

The framework at its pin supplies the REST surface both adapters use: `/api/resource/<DocType>`
for reads, creates and updates, `/api/v2/doctype/<DocType>/count` for counts,
`/api/v2/document/<DocType>/<name>/method/submit` for submission, and `Authorization: token
<api_key>:<api_secret>` for machine authentication.

## Effects

### Integration configuration

- One agency Frappe connection replaces the Fuorix section: `FINPLAT_AGENCY_FRAPPE__*`
  (`base_url`, `api_key`, `api_secret`, `api_version`, `timeout_seconds`). It serves both the CRM
  adapter and the agency ERPNext operations, because they are the same Site.
- Customer ERPNext Sites keep their own per-customer credentials in OpenBao. They are not a section
  of the agency configuration and are never shared with the agency connection.
- No Fuorix environment variable, section, secret path or readiness entry remains.

### Data ownership

Platform-owned identifiers stay platform-owned: `customer_id`, engagement and contract references,
approval and evidence records. External references are stored as references, never as copies:
Frappe CRM organization, contact and deal names; the agency ERPNext `Customer`, `Project` and
document names; the customer's Site name and legal entity codes. The retired `fuorix_*` identifiers
are gone from the mapping.

### Readiness

- Production readiness requires the agency Frappe connection alongside Euron, the customer ERPNext
  connection, Frappe Press, Docling and OpenBao. Fuorix is never required.
- Configuration readiness proves credentials are present and complete. It does not prove the apps
  are installed. A separate capability probe checks that the CRM and ERPNext DocTypes the adapters
  use are readable by the configured credential; a missing app or DocType makes the deployment
  report itself not ready instead of failing on the first request.
- A missing optional capability does not block unrelated finance processing: the customer AP path
  depends on the customer Site and Temporal, not on the agency CRM.

### Deployment

One agency Site hosts Frappe CRM and ERPNext. Frappe Press continues to manage Site lifecycle,
including customer Sites. Installing CRM on customer Sites is not part of this decision and is not
done by default.

### Roadmap

The agency-operations phase no longer plans a Fuorix integration. CRM lead and deal capture,
agency quotations, projects, tasks and timesheets are Frappe-native work with a typed adapter, and
the remaining open items are Frappe-side extensions, not a migration.

## Capabilities intentionally deferred

ADR-0014 identified three capabilities that the reviewed Frappe stack does not cover natively. None
is built here, and none becomes a launch prerequisite by being listed.

- **Agreement e-signature.** The platform owns contract and engagement metadata and lifecycle.
  ERPNext `Quotation` remains the commercial quotation system. A signed agreement is an external
  document referenced as evidence. No e-signature service and no custom signing application are
  built; if digital signature becomes a real requirement it gets its own integration decision.
- **Customer portal.** Customers continue to use their own ERPNext Site for accounting. A future
  customer-facing service interface (uploads, service status, exceptions, approvals, deliverables)
  is not built, and is not a prerequisite unless an explicit release gate makes it one.
- **Credential sharing.** Not built and not planned. Every customer uses individual accounts and
  permissions on its own Site; the platform uses dedicated per-customer service credentials in
  OpenBao; service credentials are never exposed to customers or agents and never copied into
  platform records or prompts.
- **Partial workflow gaps.** Milestone sign-off and richer task review may need a small
  Frappe-native extension later. This ADR does not authorise building a project-management system
  or a generic task UI; such a gap is documented as a separate future decision.

## Consequences

- One fewer system to deploy, authenticate against, monitor and upgrade. The architecture is three
  Frappe surfaces (agency Site, customer Sites, Press) plus the platform's own dependencies.
- The agency's operational records now live in a system whose permissions the agency already
  administers, and the platform's access to them is a service credential with its own role.
- The platform gains a dependency on the pinned Frappe/ERPNext versions for agency operations, in
  the same way it already depends on them for customer accounting. Pinned commits change only with a
  documented compatibility reason and a separate review of the impact.
- Historical records that describe Fuorix are kept: ADR-0014, the source inventory and the licence
  register. They are evidence of how the decision was reached, not active dependencies.
