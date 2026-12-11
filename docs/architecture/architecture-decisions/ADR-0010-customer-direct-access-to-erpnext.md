# ADR-0010: Customers use their own ERPNext Site directly

- Status: accepted
- Date: 2026-12-11
- Extends: ADR-0003 (one Site per customer), ADR-0008 (Press stays internal), ADR-0005 (approvals)

> **Note (ADR-0015).** Fuorix is retired from the selected architecture. Where this record names
> it as part of the stack, read the native Frappe stack: Frappe CRM for the agency's sales CRM and
> the agency's own ERPNext for its operational and accounting records.

## Context

ADR-0003 established one independently provisioned ERPNext Site and database per customer, with the
platform writing to it through the API. That left a product question open: is ERPNext only an
internal accounting backend that customers never touch, or is it the customer's own accounting
application?

The answer is the second. A finance operations agency that hides the customer's books behind a portal
gives the customer less than a bookkeeper with a shared login would. Customers must be able to open
their own accounting environment, see their own records, and run their own reports in the native
ERPNext interface.

At the same time, direct access opens a real hole in the platform's central promise: every posting
goes through a validated payload, an approval bound to that payload, and a read-back verification.
A user with ERPNext's native Submit permission could bypass all of it.

## Decision

### 1. One Site per customer, exposed to that customer

Every customer gets an independently provisioned ERPNext Site and database with:

- a dedicated, customer-specific URL over HTTPS;
- independent accounting configuration and chart of accounts;
- independent users and permissions;
- an independent backup and restore policy;
- independent API credentials for the platform.

A customer Site may contain several legal Companies for that customer. The agency has its own
separate Site and database, and is a customer of its own platform.

The platform maps customer to Site. It never becomes an alternative accounting database, and it
never holds a balance.

### 2. Direct access is a product capability

The customer opens their own URL, authenticates with their own individual accounts, and views their
records, authorized reports and statements, the attachments they are entitled to, and exports or
prints where their permissions allow — all in the native ERPNext interface.

- We are **not** building a second ERPNext UI.
- **Press is not a customer interface** (ADR-0008 unchanged).
- Fuorix's client portal does not replace this. It keeps its operational and commercial role:
  projects, tasks, quotations, agreements and delivery communication. Accounting lives in ERPNext.

### 3. Hosting

The agency runs ERPNext on its own managed infrastructure and exposes each customer's Site to that
customer over HTTPS. It is not a shared Site or a shared database. This is **not** a claim that the
Site runs on the customer's premises: on-premises hosting is a separate, later option, not the
default and not part of this decision.

ERPNext Cloud and vendor-hosted infrastructure are not used.

### 4. Four identity classes

| Class | Who | Authenticated by | Scoped to | Credentials stored |
| --- | --- | --- | --- | --- |
| **A. Customer human users** | The customer's own staff | Individual ERPNext accounts in that customer's Site (Frappe session login; SSO only if separately approved later) | That one Site, and the Companies their User Permissions allow | In ERPNext's own user store. **Never** in OpenBao as platform integration secrets, never shared with agency staff or agents |
| **B. Platform integration service account** | The platform, per customer Site | Frappe API key/secret pair | One Site, one set of operations | OpenBao, per-customer path. Never exposed to the browser, to customer users or to Euron agents |
| **C. Agency human users** | Agency staff who support customers | Individual platform identity, and an individual ERPNext account on a customer Site where authorized | Explicitly authorized Sites and Companies, audited | In ERPNext's user store for their own Site accounts; no universal administrator account as the normal identity |
| **D. Agents** | Company, Client Finance, Risk & Quality | Euron run identity, tool scope minted by the gateway | As defined in ADR-0002 and `docs/security/authorization-model.md` | No ERPNext credentials at all. No direct browser or unrestricted API access to a customer Site |

Customer user lifecycle (creation, invitation, role assignment, disabling) is handled through
ERPNext/Frappe identity mechanisms until a separately approved SSO exists.

Euron project boundaries and agent prompts are **not** authorization controls. The gateway enforces
customer and Site scope on every call, as it already does.

### 5. Initial access policy: read-only

Customer users are **read-only by default**. In the initial policy they must not be able to:

- submit or post documents;
- create or alter transactions;
- modify posted journals;
- bypass the platform's approval process;
- manage system settings, integrations, API credentials or infrastructure;
- manage users outside their own environment.

This is enforced server-side, not by hiding buttons. The mechanisms available in the pinned Frappe
source are listed in `docs/security/customer-access-verification-matrix.md`; the specific
configuration must be verified on a real Site before any customer gets an account.

Future customer write access is a later, separately controlled feature with its own approval and
audit design. It is neither ruled out nor enabled here.

### 6. The approval boundary

Direct access does not move financial approval authority into ERPNext.

- The platform's **approval record remains authoritative** for any transaction that goes through one
  of our workflows: it binds the exact payload hash, the approver, and the time.
- **Euron tool approvals are not financial approvals.** They govern whether an agent may call a tool.
- ERPNext's native Submit permission **must not silently replace** platform approval authority. A
  human with Submit permission can act directly in the UI; that is a manual, out-of-workflow
  posting, and the platform treats it as such.
- Read-only customer access **cannot** submit, by permission configuration.
- Before submitting through the service account, the platform verifies its own approval state and
  recomputes the payload hash of the document ERPNext holds.
- A successful ERPNext response is **never** proof of posting. Read-back verification with balanced
  GL entries stays mandatory (ADR-0005, `docs/integrations/erpnext.md`).

**Not claimed:** the current foundation does not detect or control every manual change made directly
in an ERPNext Site. Detecting out-of-workflow postings (for example by reconciling GL entries against
platform evidence) is a gap, listed in the roadmap, not a capability that exists.

### 7. What future customer write access would require

*(The access tiers and the reconciliation contract that gate this are specified in ADR-0011, and the
conditions are Gate C in `docs/architecture/release-gates.md`. The list below is the short form; ADR-0011
is authoritative.)*

Before any customer can create or submit in their own Site, all of the following are needed:

1. A server-side permission design that distinguishes our-workflow postings from manual ones.
2. A reconciliation job that compares ERPNext documents and GL entries against platform approvals and
   evidence, and flags anything posted outside a workflow.
3. An audit trail that attributes each posting to a human identity and a reason.
4. A documented answer to what a manual posting does to period close, reporting and Risk & Quality
   review.
5. Explicit owner sign-off, because it changes the control model, not just a role.

## Consequences

- The ERPNext Site is both the system of record and the customer-facing accounting application. That
  raises the stakes on its permissions, its availability and its backups, and it makes the Site the
  one place where a customer can act outside our workflows.
- Two access paths exist to the same Site — human through the UI, platform through the API — and they
  must stay separate in credentials, permissions and audit.
- Customer isolation now has a human dimension: URL, identity, Company restriction and file access,
  not only credentials and API scope.
- Press stays internal, unchanged (ADR-0008). This ADR does not reinterpret it.
- The platform's competitive value shifts slightly: it is not hiding the ERP, it is making the ERP
  safe to operate with agents in the loop.

## Addendum (2026-12-11): the platform's own posting path

This ADR governs what a customer may do inside their own Site. The platform's posting path is separate
and narrower: a service account submits only a document the platform created, carrying an approval
that names that customer, that Site, that legal entity, that Company and that exact canonical payload,
claimed for one posting operation and revalidated at the submission boundary. That path does not grant
a customer any ERPNext permission, and it stays disabled in this repository because durable approval
storage and an identity provider do not exist yet.
