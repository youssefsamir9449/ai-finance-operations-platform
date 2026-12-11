# ADR-0014: Fuorix is provisional, and native Frappe covers most of the agency stack

- **Status**: **superseded** by [ADR-0015](ADR-0015-retire-fuorix-adopt-native-frappe-stack.md)
- **Date**: 2026-12-11
- **Supersedes**: nothing. Amends the dependency posture in `docs/architecture/system-boundaries.md`.

> **Superseded.** ADR-0015 retires Fuorix from the selected architecture and adopts Frappe CRM plus
> agency ERPNext as the agency operations stack. This record is kept unchanged as the evidence and
> reasoning behind the earlier decision: it is a historical decision record, not current guidance,
> and nothing in it makes Fuorix an active dependency. Where it says Fuorix is "provisional", read
> that as superseded.

## Context

The platform was designed with Fuorix as the system of record for agency operations: leads, clients,
quotations, agreements, projects, tasks, timesheets and the client portal. That choice was inherited
rather than tested. The question this ADR answers is which of those capabilities Fuorix genuinely
provides that the native Frappe stack (Frappe CRM plus ERPNext) does not, and therefore whether Fuorix
should stay a mandatory core dependency.

Evidence is read from the pinned sources, not from product pages:

| Source | Pin | What was read |
| --- | --- | --- |
| Fuorix (`ahmadshahzadl/agency-ops`) | `4237e223377564f1bc3fbbc4e944d259ea48608d` | `backend/app/models/*.py` (27 models) and `backend/app/api/v1/*.py` routers |
| Frappe CRM (`frappe/crm`) | `804e87c532a2ca28d85d0345cdf3f6ff415f9ffc` | 59 DocTypes under `*/doctype/*` |
| ERPNext (`frappe/erpnext`) | `58f9eef4af9a05a9a37e20d095716f0da49e7edf` | Selling, Projects, Timesheet, Accounts DocTypes |

## What each system actually has

**Fuorix** models: `lead`, `lead_interaction`, `client`, `quote`, `agreement`, `project`, `milestone`,
`task`, `board`, `time_entry`, `team`, `meeting`, `booking`, `content`, `finance`, `credential`,
`letter`, `message`, `note`, `announcement`, `attendance`, `activity_log`, `attachment`, `share_link`,
`integration`, `oauth`, `user`, `role`. Routers include public, unauthenticated surfaces for
`agreements_public` (signing), `booking_public` and `content_public` (portal).

**Frappe CRM** DocTypes: `crm_lead`, `crm_deal`, `crm_contacts`, `crm_organization`, `crm_task`,
`crm_call_log`, `crm_booking`, `crm_booking_page`, `crm_service_level_agreement`, `crm_territory`,
`crm_sales_hierarchy`, `crm_product`, `crm_insights_dashboard`, telephony settings
(`crm_twilio_settings`, `crm_exotel_settings`, `crm_telephony_agent`), lead capture
(`facebook_lead_form`, `lead_sync_source`, enrichment DocTypes).

**ERPNext** covers `Quotation`, `Sales Order`, `Project`, `Task`, `Timesheet`, `Sales Invoice`,
`Payment Entry` and the whole general ledger.

## Capability matrix

"Native" means a Frappe or ERPNext DocType exists for it. "Satisfies the agency workflow" is a
separate judgement: a generic DocType existing does not mean it replaces a purpose-built delivery flow.

| Capability | Fuorix | Frappe CRM / ERPNext | Verdict |
| --- | --- | --- | --- |
| Leads and pipeline | `lead`, `lead_interaction` | `crm_lead`, `crm_deal`, statuses, territories, hierarchy | Native covers it |
| Contacts and customers | `client` | `crm_contacts`, `crm_organization`, ERPNext `Customer` | Native covers it |
| Quotations | `quote` | ERPNext `Quotation` (priced, printable, convertible) | Native covers it better |
| Contracts and e-signature | `agreement` + public signing router | **none** (no signature DocType, no public signing surface) | **Genuine gap** |
| Projects and milestones | `project`, `milestone` | ERPNext `Project` (no client-facing milestone sign-off) | Partial gap |
| Tasks and QA review | `task`, `board` (kanban), review flow | `crm_task`, ERPNext `Task` (generic; no review/QA state) | Partial gap |
| Timesheets | `time_entry` | ERPNext `Timesheet` (billable, linked to projects) | Native covers it |
| Client portal | `content` + `content_public` | **none** in CRM; ERPNext portal is document-centric | **Genuine gap** |
| Public booking / scheduling | `booking` + `booking_public` | `crm_booking`, `crm_booking_page`, `crm_availability_status` | Native covers it |
| Invoices and payments | `finance` (operational records) | ERPNext `Sales Invoice`, `Payment Entry`, ledger | Native covers it, and it is the accounting authority |
| Accounting ownership | none (by design) | ERPNext owns the ledger | Unchanged: the platform owns no ledger |
| Credential sharing with clients | `credential` | **none** | **Genuine gap** |
| Telephony and lead capture | none | Twilio/Exotel, Facebook lead forms | CRM-only, not needed for finance |
| Licence | GPL-3.0 | GPL-3.0 (Frappe/ERPNext), AGPL-3.0 (Frappe CRM) | Both copyleft: integration only, no code copied |

## Decision

1. **Fuorix is provisional, not core.** The platform must not require it to run the finance process.
   `FuorixClient` stays as an adapter with its contract tests, and the composition must work with the
   adapter unconfigured. Nothing in the finance path may depend on a Fuorix read.
2. **Do not build a replacement.** The three genuine gaps (agreement e-signature with a public signing
   surface, a client portal, credential sharing) are recorded here as gaps. They are not implemented
   in this PR, and no new project-management or CRM surface is added to close them.
3. **Do not duplicate ERPNext.** Quotations, invoices, payments and the ledger stay in ERPNext. The
   platform orchestrates, authorizes and evidences; it owns no ledger.
4. **Where the native stack covers a need, prefer it.** If Fuorix is retired, CRM moves to Frappe CRM
   and delivery tracking to ERPNext Projects and Timesheets; the two partial gaps (milestone sign-off,
   task review) would need a small Frappe app rather than a new platform.
5. **GPL/AGPL boundary unchanged.** Nothing is copied from Fuorix, Frappe CRM or ERPNext. The adapter
   speaks HTTP; the register in `docs/reuse/licence-register.md` is unchanged by this ADR.

## Consequences

- `docs/architecture/system-boundaries.md`, `docs/integrations/fuorix.md`, `docs/roadmap.md` and
  `docs/reuse/source-inventory.md` describe Fuorix as provisional and name the gaps.
- The finance vertical slice is unaffected: it never reads Fuorix, and the contract tests prove the
  process runs with the Fuorix adapter unconfigured.
- If the owner decides to adopt Frappe CRM, the work is an adapter and a migration of lead and client
  data, not a rewrite of the platform.

## What this ADR does not claim

It does not claim Fuorix is unused, deprecated or scheduled for removal, and it does not claim Frappe
CRM satisfies the agency's delivery workflow. It records which capabilities exist in which pinned
source, which gaps are genuine, and that Fuorix is not a mandatory dependency for the finance process.
