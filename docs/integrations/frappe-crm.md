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
| `CRM Deal` | Yes, `ensure_deal` | Yes, `link_customer` only | Yes | organization, status, lead, owner, expected value and closure date, currency, the opportunity-identity field, and the `erpnext_customer` link. The update policy is exactly `erpnext_customer`: no other Deal field is updatable through this client |
| `Contact`, `CRM Lead Status`, `CRM Deal Status` | No | No | Yes | read-only: no typed write exists for them |

`platform_operation_key` is create-only and DocType-specific: it is permitted only on the three DocTypes
whose creation flows run through the durable writer, it is never permitted on an update, and it grants
nothing on a read-only DocType. When the Site does not carry the custom field, the writer does not send
it, which is unchanged.

CRM and the agency's ERPNext are apps on **one agency Frappe Site**, so they share one connection,
one credential and one transport. They are separated by typed clients and by the roles the
integration user holds, not by two deployments.

## Customer creation and linking

Upstream CRM 16.8.0 creates an ERPNext `Customer` from a Deal on more than one path. Read at the pin:

| Upstream path | What triggers it | What gates it |
| --- | --- | --- |
| `create_customer_in_erpnext` | a `CRM Deal` `on_update` | `ERPNext CRM Settings.enabled`, `create_customer_on_status_change`, and the Deal reaching `deal_status` |
| `create_customer_on_sales_order` | a `Sales Order` `before_validate` whose `customer` is empty and whose items point at a Quotation carrying `crm_deal` | `enabled` only. It does **not** consult `create_customer_on_status_change` |
| `check_customer_for_quotation` | a whitelisted call when a Sales Order form is opened from a Deal Quotation with no customer | `enabled` only |
| `get_local_customer` | not a creation path: the lookup the two above use | returns `Customer.crm_deal`, else `CRM Deal.erpnext_customer` |

So disabling `create_customer_on_status_change` disables the first path and nothing else. The Sales
Order and Quotation paths still create a Customer for any Deal that has none, and "the platform got
there first" is not a control: a Deal created outside the platform, or a Sales Order saved before
provisioning ran, reaches the create with nothing in its way.

**The supported control is ERPNext's own gate, and it is two-sided.** All three creation paths funnel
into one function: `create_customer_from_deal` calls `erpnext.crm.frappe_crm_api.create_customer`, whose
first statement is `validate_frappe_crm_sync()` (read at `erpnext@316a03a7b660b672b40f23c75c920128a924669e`).
It throws `ValidationError` while ERPNext's own `CRM Settings.enable_frappe_crm_data_synchronization`
is clear, and the check runs *before* the same-site shortcut, so it governs the Agency Site's
single-Site CRM+ERPNext installation too. The CRM-app settings shape (`enabled=1`,
`create_customer_on_status_change=0`, `is_erpnext_in_different_site=0`) turns off the status-change hook
and makes the platform's links meaningful; ERPNext's gate closes the Sales Order and Quotation creates
themselves. Neither half is sufficient alone, and the platform refuses to provision against a Site
that does not hold both:

* `provision.sh` writes the CRM-app settings shape and clears `enable_frappe_crm_data_synchronization`
  explicitly, asserting both afterwards, when `AGENCY_APPLY_CRM_SETTINGS=1` is set.
* `validate.sh` fails a Site whose effective settings, Sales Order hook registration, native gate or
  required custom fields do not match this contract.
* `CustomerLifecycle._require_settings` refuses at runtime unless the CRM-app settings are in the
  supported shape **and** `AgencyErpNext.native_crm_customer_creation_blocked()` reports the
  ERPNext-side gate closed. The gate is read through the agency transport's resource route
  (`/api/resource/CRM Settings/CRM Settings`), and `CRM Settings` is read-only through that transport.

What the gate costs, stated plainly: an **unmapped** Deal - one the platform never provisioned - cannot
get a Customer natively. A Sales Order saved for such a Deal is refused by the Site with upstream's own
message ("Frappe CRM data synchronization is not enabled on ERPNext"), and the Sales Order form's
customer lookup fails the same way, until the operator picks an existing Customer or the platform
provisions one. That is the fail-closed behaviour the issue requires, not a bug: the alternative is the
pinned lookup below, which does not verify anything.

What the gate does **not** close is the reuse lookup: `get_local_customer` still reads
`Customer.crm_deal` and then `CRM Deal.erpnext_customer`, both of which the platform writes, so native
processing of a platform-provisioned Deal resolves the platform's Customer and never reaches the
blocked create. Reuse is what a linked Deal gets; prevention is what an unlinked Deal needs.

**Why the gate must stay closed, from the same source.** The pinned `erpnext.crm.frappe_crm_api
.create_customer` resolves an existing Customer by `customer_name` alone and reuses it without checking
which Deal, Organization or Contact it belongs to, and simultaneous native creates have none of the
platform's durable idempotency. A native create can therefore adopt the Customer of a different legal
party that happens to share a display name. The transcription test
`test_the_open_native_path_adopts_a_customer_by_display_name_alone` demonstrates exactly this against
the pinned semantics.

**The platform is the one creation authority.** `onboarding/customer_lifecycle.py` runs one sequence:
read the Deal and decide its legal identity, create or adopt the Customer through
`AgencyErpNext.ensure_customer` (durable idempotency keys `agency:customer:organization:<name>` and
`agency:customer:contact:<name>`), claim the originating Deal on the Customer in one Site-side
operation (below), complete a legacy Customer's missing identity reference, write
`CRM Deal.erpnext_customer`, and only then store the references in the customer registry.
Every step reads before it writes, refuses a conflict rather than overwriting, and reads back after
writing. A create refused by the Site is only treated as a lost unique-identity race when the refusal
is the Site's validation class (HTTP 417); authentication, authorization, not-found and malformed
answers propagate untouched, and a winner is adopted only after its own record verifies the identity
and Customer type. A create whose outcome is unknown is recorded `uncertain` and reconciled by the
operation key or the legal identity before any further create is attempted; when neither can establish
the outcome the operation stays blocked. An interrupted run is resumed by the same sequence against
what the Site holds: the Customer is found by its identity, the origin claim returns the already
established origin without writing, and the missing link is completed.

**The Customer's legal identity is a CRM record, not a name.** The Deal decides which record:

* A Deal with an `organization` is a **Company** Customer identified by the CRM Organization's
  document name, held in `Customer.platform_crm_organization` and unique on the Site (see
  [erpnext.md](erpnext.md#the-customer-organization-identity-field)). Two Organizations may share a
  display name; the unique index, not a name, is what makes a duplicate impossible.
* A Deal without one is an **Individual** Customer identified by the framework `Contact` its single
  `is_primary` row in the `CRM Contacts` child table names - the same row upstream's own
  `get_primary_contact` reads - held in `Customer.platform_crm_contact`, also unique on the Site. A
  person's name or email address is a display value, never an identity: a Deal with no primary
  Contact, or two of them, names no legal party and is refused, and so is a primary row pointing at a
  Contact that does not exist. The Individual Customer's display name is read from the Contact record,
  not from the caller.

**One Customer per legal identity, not per Deal.** An Organization's Deals are opportunities; a
person's Deals are engagements. A second Deal for the same Organization or the same Contact reuses the
same Customer and leaves `Customer.crm_deal` naming the Deal that created it. A Deal in a different
Organization (or of another Contact) is never treated as the same customer: the recorded Deal is read
from the CRM and compared, and a mismatch is refused.

**The originating Deal is immutable, and its assignment is one atomic operation.** `Customer.crm_deal`
names the Deal the Customer came from, and it is written once. A pre-read followed by a plain PUT cannot
implement that: two provisioning requests for one legal identity would both read an empty field and
each overwrite the other's origin. The assignment therefore goes through one narrowly scoped
Site-side endpoint of the staging extension,
`finance_platform_staging.customer_origin.claim_origin`, whose caller must be one of the Site's
configured integration accounts (`finance_platform_staging_integration_users` in `site_config.json`)
- a user that merely holds generic Customer write access is refused - and whose named Deal is verified,
not trusted: it must exist as a CRM Deal and be readable through the caller's own CRM permission, so an
origin never points at a Deal that does not exist. The endpoint then takes a row lock on the Customer,
checks the integration user's write permission against the locked document, writes `crm_deal` only
when the locked row holds no origin, verifies the persisted value and answers with it - this
request's Deal, the Deal a concurrent request committed first, or the origin an earlier run already
established. The losing request reads the winning Deal from the CRM, proves it belongs to the same
legal party, keeps it as the Customer's origin and links its own Deal to the same Customer; a winning
Deal of another legal party is refused before any identity write. The platform's transport reaches
the endpoint as its third named RPC path, POST-only with exactly a customer and a Deal name, and a
Site without the endpoint refuses the assignment outright rather than falling back to the unlocked
PUT - deploy the staging extension and configure the integration account's allowlist entry before
provisioning. A timeout is the one outcome whose answer was
lost rather than decided: it is reconciled by reading the persisted field, and only a field the read
proved still empty is claimed once more, which is safe because the operation itself cannot overwrite.

**One Customer, one identity kind.** A Customer is a Company of exactly one CRM Organization or an
Individual of exactly one CRM Contact, never both. Verification reads the Customer's own record and
requires the identity field of the other kind to be empty, so a record carrying both - or the wrong
one for its `customer_type` - is refused rather than adopted with its conflict still on it, and the
conflicting field is never erased. A Customer that predates the identity fields is adopted only
through its full proof: its type, its originating Deal's existence and actual legal identity, that
Deal's reciprocal reference, and the opposite field being empty; only then is the missing identity
reference completed.

**Both directions of the CRM relationship are verified before anything is adopted.** `CRM Deal
.erpnext_customer` and `Customer.crm_deal` are Data fields, so a non-empty string is not evidence of a
link. Before a Customer is adopted, the lifecycle reads the Customer's own record (its
`customer_type` and identity fields must match the Deal's legal identity), reads the Deal it records as
its origin (it must exist in the CRM, name no Organization when the Customer is an Individual, and
belong to the same legal party), and checks that Deal's
`erpnext_customer` back-reference: missing is repaired only after the identity and the relationship
are verified, and a reference naming a different Customer is a refusal that overwrites nothing. The
Deal and the registry must name the same Customer, or nothing is written.

What is not claimed: this is the platform's sequence against the fake Site in `tests/frappe_fake.py`,
and the native-path semantics are pinned by transcribing `check_customer_for_deal` and
`create_customer` from the named revisions - a transcription, not an execution of the installed hooks.
The extension that provides the origin claim is now a locked, checksum-verified component the Agency
provisioning installs and the read-only validator verifies (see `deploy/agency-site/README.md`), but
the CRM's native paths and the claim's row lock have still not been exercised on a real Agency Site
in this environment. That is what the self-hosted MariaDB race test and the disposable Bench/Site
acceptance run exist to close.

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
| `create_customer_on_sales_order` is registered on `Sales Order.before_validate`, resolves the Deal from the Quotation's `crm_deal` and calls `check_customer_for_deal`; it does not consult `create_customer_on_status_change` | `crm/hooks.py`, `crm/fcrm/doctype/erpnext_crm_settings/erpnext_crm_settings.py` at `crm@b625726a` |
| `check_customer_for_deal` gates on `enabled` and `is_erpnext_in_different_site` only, resolves `get_local_customer` first, and creates through `erpnext.crm.frappe_crm_api.create_customer` on the same Site | same file, and `erpnext/crm/frappe_crm_api.py` at `erpnext@316a03a` |
| `validate_frappe_crm_sync()` runs as the first statement of `create_customer`, before the `is_crm_installed()` shortcut, and throws while ERPNext's `CRM Settings.enable_frappe_crm_data_synchronization` is clear (its pinned default) | `erpnext/crm/frappe_crm_api.py`, `erpnext/crm/doctype/crm_settings/crm_settings.json` |
| The pinned `create_customer` resolves an existing Customer by `customer_name` alone and reuses it without verifying the Deal it came from | `erpnext/crm/frappe_crm_api.py` |
| The CRM app itself creates `CRM Deal.erpnext_customer`, `Customer.crm_deal` and `Quotation.crm_deal` as Data custom fields when `ERPNext CRM Settings.enabled` is saved, so they exist with the gate closed; ERPNext's v16 patch that deletes empty `crm_deal` fields runs before that and never deletes non-empty ones | `crm/fcrm/doctype/erpnext_crm_settings/erpnext_crm_settings.py`, `erpnext/patches/v16_0/remove_frappe_crm_custom_fields.py` |
| `CRM Deal.contacts` is a child table of `CRM Contacts` rows (`contact` Link to the framework `Contact`, fetched display fields, `is_primary` Check); upstream's `get_primary_contact` picks the `is_primary` row | `crm/fcrm/doctype/crm_deal/crm_deal.json`, `crm/fcrm/doctype/crm_contacts/crm_contacts.json`, `crm/fcrm/doctype/erpnext_crm_settings/erpnext_crm_settings.py` |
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
- The credential lives in OpenBao, at the KV path named by `FINPLAT_AGENCY_FRAPPE__SECRET_PATH`
  (conventionally `platform/agency-frappe`, a record holding the `api_key` and `api_secret`
  fields), and is resolved at connection-construction time through the platform's own OpenBao
  connection - the worker's customer/agency separation check, the readiness probe and
  `agency_connection_check.py` all resolve through the same code path. A complete direct
  `FINPLAT_AGENCY_FRAPPE__API_KEY`/`API_SECRET` environment pair is supported, but naming both a
  secret path and a direct pair is refused: one authoritative source. The values never appear in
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
- **The native fallback fails closed, and that costs a workflow.** With ERPNext's
  `enable_frappe_crm_data_synchronization` clear (required: it is the only supported control over the
  Sales Order and Quotation create paths), a Sales Order for a Deal the platform never provisioned is
  refused by the Site instead of silently getting a Customer. The operator picks an existing Customer
  on the form or the platform provisions one first. There is no supported configuration that both
  allows native creates and verifies their identity, so this is a documented operational limitation,
  not a defect in the control.
- **Individual identity needs an unambiguous primary Contact.** A Deal without an Organization is
  onboarded only when its `CRM Contacts` child table holds exactly one `is_primary` row naming an
  existing `Contact`. Zero or several primary rows, or a row pointing at no Contact record, names no
  legal party and is refused; the platform never guesses from a person's name or email address.
- **Statuses and owners are Site data.** The adapter validates that a status is present, not that the
  Site has that status. A wrong value is refused by the Site and surfaces as a permanent error.
- **Contacts are framework records.** A CRM contact is a `Contact` linked from the deal's child table;
  the adapter reads and writes the link, not the contact record itself.
- **No webhooks.** Frappe webhooks are per-Site configuration the platform cannot assume. The CRM is
  read when a workflow needs it.
- **No CRM UI is built here.** Agency staff use Frappe CRM's own interface.
