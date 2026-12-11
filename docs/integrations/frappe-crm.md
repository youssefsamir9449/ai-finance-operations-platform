# Frappe CRM integration contract

Upstream: `frappe/crm`, pinned at commit `804e87c532a2ca28d85d0345cdf3f6ff415f9ffc`, licence AGPL-3.0
(`license.txt` at the pin). Consumed over the Frappe HTTP API, deployed unmodified, and never linked
into this repository.

## Role in the platform

Frappe CRM is the **agency's own sales CRM**: leads, contacts, organizations, deals and pipeline
status. It is not a customer system, it is not installed on customer Sites by default, and the
platform is not a second CRM. What the platform keeps is the mapping from its customer key to the
CRM records, never a copy of them (ADR-0015).

CRM and the agency's ERPNext are apps on **one agency Frappe Site**, so they share one connection,
one credential and one transport. They are separated by typed clients and by the roles the
integration user holds, not by two deployments.

## What was verified, and how

Everything below was read in the pinned source at that commit. Nothing was taken from a README or a
product page, and nothing was exercised against a running Site.

| Fact | Where it was read |
| --- | --- |
| The app's module directory is `crm/fcrm/doctype/`, with 45 DocTypes | `crm/fcrm/doctype/` listing at the pin |
| `CRM Lead`, `CRM Deal`, `CRM Organization`, `CRM Contacts`, `CRM Lead Status`, `CRM Deal Status`, `CRM Task`, `ERPNext CRM Settings` exist | same listing |
| `CRM Lead` is autonamed by `naming_series`; `first_name` and `status` are required; `email`, `organization`, `source`, `industry`, `job_title`, `website`, `mobile_no`, `converted` exist | `crm/fcrm/doctype/crm_lead/crm_lead.json` |
| `CRM Deal` is autonamed by `naming_series`; `status` is required; `organization`, `lead`, `contact`, `deal_owner`, `expected_deal_value`, `expected_closure_date`, `currency` exist | `crm/fcrm/doctype/crm_deal/crm_deal.json` |
| `CRM Organization` is autonamed by its `organization_name` field | `crm/fcrm/doctype/crm_organization/crm_organization.json` |
| `CRM Contacts` is a child table (`istable: 1`); contact records are the framework's `Contact` DocType, which the app extends | `crm/fcrm/doctype/crm_contacts/crm_contacts.json`, `crm/api/contact.py` |
| The app declares `frappe >=16.63.0,<=17.0.0-dev` and no hard ERPNext dependency | `pyproject.toml` (`[tool.bench.frappe-dependencies]`) |
| The app integrates with ERPNext rather than merely tolerating it: `crm/integrations/erpnext/*`, doc events on `Quotation` and `Sales Order`, CRM-to-document prefill scripts, and `ERPNext CRM Settings.create_customer_in_erpnext` | `crm/hooks.py`, `crm/fcrm/doctype/erpnext_crm_settings/` |
| Authentication is the framework's API key/secret pair (`Authorization: token <key>:<secret>`) | the framework's REST layer, used identically by the ERPNext adapter |

The Frappe pin (`fcf94125c523f1eecbd84f5fa4d59233a096b2b9`) is `17.0.0-dev`, which satisfies both the
CRM app's declared ceiling and ERPNext's declared floor. That is a compatibility statement about the
pinned source and its declared constraints, not a claim that a Site with all three apps installed
has been exercised.

## Authentication and authorization

- One dedicated integration user on the agency Site, holding a Frappe API key/secret. Never an
  employee account, never Administrator, never System Manager.
- The user's roles decide what the adapter can reach. The platform asks for the DocTypes it needs and
  nothing else; a role that cannot read a DocType makes the deployment report that capability as
  missing instead of failing on the first request.
- The credential is stored in OpenBao at `secret/data/platform/agency-frappe`, never in
  configuration files, logs or prompts.

## Endpoints used

| Operation | Route | Notes |
| --- | --- | --- |
| Read a lead or deal | `GET /api/resource/CRM Lead/{name}`, `GET /api/resource/CRM Deal/{name}` | The `data` envelope is validated; a missing document is a not-found error |
| Find rows | `GET /api/resource/CRM Lead?filters=[...]&fields=[...]&limit_page_length=…` | An explicit field list, so the adapter reads what it uses. A malformed envelope is refused, never read as "no rows" |
| Create a record | `POST /api/resource/CRM Lead` (and `CRM Deal`, `CRM Organization`) | A validation failure is a permanent error carrying the Site's own message |
| Update a lead | `PUT /api/resource/CRM Lead/{name}` | Only allowlisted fields |

No other route is used. There is no generic "write any DocType" method in the adapter.

## Operations the platform performs

| Operation | Idempotency | Refusals before any request |
| --- | --- | --- |
| `ensure_organization(organization_name)` | Pre-read by `organization_name`; a replay returns the existing organization | Empty name |
| `ensure_lead(email, first_name, status, …)` | Pre-read by `email`; a replay returns the existing lead | Empty or non-address email, empty `first_name`, empty `status` |
| `update_lead(name, changes)` | Not applicable: an update is explicit | A field outside the allowlist, or an empty change set |
| `ensure_deal(organization, status, …)` | Pre-read of the organization's deals; an existing deal in that status is returned | Empty organization or status |
| `find_deal` / `get_deal` / `find_lead_by_email` | Reads | Empty identifiers |
| `missing_doctypes()` | Read-only probe | — |

**A status is never invented.** `status` is a Link to `CRM Lead Status` / `CRM Deal Status`, tables
the Site defines. The caller supplies the value; the platform does not guess a default, because a
guessed status would be a real record in the agency's CRM.

## Failure behaviour

| Failure | Behaviour |
| --- | --- |
| `401` | Authentication error. No retry: a rejected credential is not a transient condition |
| `403` | Permission error, never retried. During a readiness probe it means the capability is unavailable |
| `404` | Not found. During a readiness probe it means the DocType or app is not installed |
| `409` | Conflict, refused |
| `5xx`, `408`, `425`, `429` | Transient. Retried with backoff **only** for idempotent reads; a create is never replayed |
| Timeout / transport failure | Transient, same rule |
| Malformed envelope (`data: null`, a non-list, a non-object row) | Refused as a malformed response. It is never converted into an empty result |
| Validation failure on a write | Permanent error carrying the Site's message. Nothing is reported as created |

## Limitations, stated plainly

- **No live Site.** No Frappe Site exists for this project. The adapter is exercised against an
  `httpx` transport double that replays the pinned routes and envelopes. Nothing here is evidence of
  live behaviour, and the deployment must not report CRM as verified.
- **Duplicate leads are possible under concurrency.** The CRM does not enforce uniqueness on `email`,
  so the pre-read is an idempotency mechanism, not a constraint. Two concurrent creates can produce
  two leads; that is documented rather than hidden behind a retry that would make it worse.
- **Statuses and owners are Site data.** The adapter validates that a status is present, not that the
  Site has that status. A wrong value is refused by the Site and surfaces as a permanent error.
- **Contacts are framework records.** A CRM contact is a `Contact` linked from the deal's child table;
  the adapter reads and writes the link, not the contact record itself.
- **No webhooks.** Frappe webhooks are per-Site configuration the platform cannot assume. The CRM is
  read when a workflow needs it.
- **No CRM UI is built here.** Agency staff use Frappe CRM's own interface.
