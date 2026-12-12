# Frappe CRM integration contract

Upstream: `frappe/crm`, pinned for the Agency Site at tag `v16.8.0`, commit
`b625726a5a02a1610c8e4d79ddc907a5a7220638` (CRM `16.8.0`), licence AGPL-3.0 (`license.txt` at the
pin). Consumed over the Frappe HTTP API, deployed unmodified, and never linked into this repository.

## Role in the platform

Frappe CRM is the **agency's own sales CRM**: leads, contacts, organizations, deals and pipeline
status. It is not a customer system, it is not installed on customer Sites by default, and the
platform is not a second CRM. What the platform keeps is the mapping from its customer key to the
CRM records, never a copy of them (ADR-0015).

The client authorizes and restricts where the request is sent, not only in the methods it defines: the
parsed route's operation (`crm.read_record` or `crm.write_record`) is authorized there, and it inherits generic reads and writes from the Frappe client, so `request()` refuses a DocType
outside the CRM set, an `/api/method/...` RPC, a submit route, a traversal and any query parameter it
does not understand (`or_filters` above all). A caller holding the client cannot use an inherited
generic call to reach another app's records on the same Site.

### What the platform may write, per DocType and per operation

The write policy is default-deny, and it is enforced at the request boundary, so a typed method, an
inherited generic `create_document`/`update_document` and a direct `request()` all get the same answer.
A DocType with no entry cannot be written at all; a DocType with an entry but no key for an operation
cannot be written that way; and an operation whose allowlist is empty is refused too. "No policy" is
never read as "no limits", so a future CRM DocType, or a new operation on an existing one, is refused
until somebody decides what it may write and says so here. The create-only idempotency field cannot
rescue an empty policy either: the empty allowlist is refused before any create-only field is added.

| DocType | Create | Update | Read | Fields |
| --- | --- | --- | --- | --- |
| `CRM Organization` | Yes, `ensure_organization` | No typed update exists, so no | Yes | `organization_name` |
| `CRM Lead` | Yes, `ensure_lead` | Yes, `update_lead` | Yes | the lead's writable fields: names, contact details, organization, source, industry, job title, website, status, owner, lost reason and notes. `converted` is the CRM's, never the platform's |
| `CRM Deal` | Yes, `ensure_deal` | No typed update exists, so no | Yes | organization, status, lead, owner, expected value and closure date, currency, and the opportunity-identity field |
| `Contact`, `CRM Lead Status`, `CRM Deal Status` | No | No | Yes | read-only: no typed write exists for them |

`platform_operation_key` is create-only and DocType-specific: it is permitted only on the three DocTypes
whose creation flows run through the durable writer, it is never permitted on an update, and it grants
nothing on a read-only DocType. When the Site does not carry the custom field, the writer does not send
it, which is unchanged.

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
| The app declares `frappe >=16.0.0,<17.0.0` and no hard ERPNext dependency | `pyproject.toml` (`[tool.bench.frappe-dependencies]`) |
| The app integrates with ERPNext rather than merely tolerating it: `crm/integrations/erpnext/*`, doc events on `Quotation` and `Sales Order`, CRM-to-document prefill scripts, and `ERPNext CRM Settings.create_customer_in_erpnext` | `crm/hooks.py`, `crm/fcrm/doctype/erpnext_crm_settings/` |
| Authentication is the framework's API key/secret pair (`Authorization: token <key>:<secret>`) | the framework's REST layer, used identically by the ERPNext adapter |

The Agency Site Frappe pin (`314dec450f578db4f4cd1987b152563648b32010`) reports `16.65.0`.
It satisfies CRM's `>=16.0.0,<17.0.0` and ERPNext's `>=16.60.0,<17.0.0` declared ranges.
This is source-level compatibility only, not a claim that a Site with all three apps installed has
been exercised.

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
| `ensure_deal(external_opportunity_id, organization, status, …)` | Exact lookup by the opportunity identifier; the same identifier is always the same Deal | Empty opportunity identifier, organization or status; a Site that cannot store the identifier |
| `find_deal` / `get_deal` / `find_lead_by_email` | Reads | Empty identifiers |
| `missing_doctypes()` | Read-only probe | — |

## Deal identity

An organization plus a status does not identify a sales opportunity: one customer can have two
opportunities at the same stage, and a Deal's status changes as the opportunity moves. A Deal is
therefore identified by the platform's own opportunity identifier, stored on the Deal in a custom
field:

| Item | Value |
| --- | --- |
| Field | `platform_opportunity_id` |
| DocType | `CRM Deal` |
| Fieldtype | Data, unique, not mandatory |
| Added by | The Site administrator, as a deployment prerequisite. The integration user must not need System Manager to read or write it |

The adapter checks for the field (`deal_identity_supported`) and **refuses to create a Deal** when the
Site does not have it: a Deal the platform could not find again is a duplicate waiting to happen. The
lookup is an exact filter on that field, so a matching opportunity is found however old it is and
however many Deals the organization has.

`find_deals_for_organization` remains, paginated, as a diagnostic read. It is never used to decide
identity, and no code path calls it to answer "does this opportunity exist".

No claim is made that the field exists on any real Site: none has been inspected.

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
- **Lead uniqueness comes from the platform's record, not from the CRM.** The CRM does not enforce
  uniqueness on `email`, so a create claims the durable idempotency key `crm:lead:<address>` before it
  sends anything; two concurrent attempts cannot both create, and a replay returns the recorded lead.
  A Lead created outside the platform, or by an older version that did not record one, is adopted by
  the pre-read when it is the first row for that address.
- **Deal identity needs a custom field.** Without `platform_opportunity_id` on the Site, Deal creation
  is refused. That is a deployment prerequisite, not a fallback.
- **Statuses and owners are Site data.** The adapter validates that a status is present, not that the
  Site has that status. A wrong value is refused by the Site and surfaces as a permanent error.
- **Contacts are framework records.** A CRM contact is a `Contact` linked from the deal's child table;
  the adapter reads and writes the link, not the contact record itself.
- **No webhooks.** Frappe webhooks are per-Site configuration the platform cannot assume. The CRM is
  read when a workflow needs it.
- **No CRM UI is built here.** Agency staff use Frappe CRM's own interface.
