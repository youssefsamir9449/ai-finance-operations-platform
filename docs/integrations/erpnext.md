# ERPNext integration contract

Upstream: `frappe/erpnext`, reviewed at commit `58f9eef4af9a05a9a37e20d095716f0da49e7edf`
(default branch `develop`), licence GPL-3.0. Consumed over its HTTP API. No source code copied.

The HTTP API itself belongs to the **Frappe framework**, a separate project. Its surface is
reviewed and pinned in the next section, because the submit path this adapter uses is defined there,
not in ERPNext.

## Two access paths to the same Site

ERPNext is both our system of record and the customer's accounting application (ADR-0010). Two
distinct paths reach the same Site, and they are kept separate in identity, credentials and audit.

| | Human path (customer) | Platform path |
| --- | --- | --- |
| Who | Customer users, and authorized agency staff with their own accounts | The platform, through one service account per customer Site |
| Where | The Site's native web interface, at that customer's URL | The HTTP API (`/api/resource`, `/api/v2`) |
| Authenticated by | An individual ERPNext account in that Site's user store (session login; SSO only if separately approved) | A Frappe API key/secret pair, stored in OpenBao under a customer-specific path |
| Authorized by | ERPNext role permissions plus Company-scoped `User Permission` entries | The platform gateway first (customer → Site mapping, legal entity, operation allowlist), then the same ERPNext permission layer |
| Credentials in OpenBao | **No.** Customer passwords are never platform secrets | Yes, per customer |
| Initial capability | Read-only: view records, reports, statements, permitted attachments; no create, write, submit, cancel | The operations the approved workflows need: read, create draft, submit after approval, read back |
| Audit | ERPNext's own document history and access logs | Platform evidence chain plus ERPNext document history |

The platform's gateway does **not** protect the human path. A customer's browser talks to ERPNext
directly, so ERPNext's permission layer is the only control there. The verification matrix for that
layer is `docs/security/customer-access-verification-matrix.md`.

## Role in the platform

ERPNext is the accounting system of record. One Site and one database per customer, plus one for
the agency. ERPNext owns the chart of accounts, the general ledger, journal entries, purchase and
sales invoices, payments, suppliers and customers inside the accounting environment, taxes, bank
accounts, reconciliation, accounting periods and financial statements.

The platform creates drafts, submits only after an authorised approval, and verifies the result by
reading it back. It stores no balances.

## What was verified in the source

| Fact | Where |
| --- | --- |
| Purchase Invoice is a full document controller with validation and submit hooks | `erpnext/accounts/doctype/purchase_invoice/purchase_invoice.py` (`validate`, `before_submit`, `on_submit`), `purchase_invoice.json` (schema) |
| Journal Entry has its own submit and GL entry path | `erpnext/accounts/doctype/journal_entry/journal_entry.py` (`validate`, `submit`, `on_submit`) |
| Shared accounting controller performs GL entries and period checks | `erpnext/controllers/accounts_controller.py` |
| Test records exist for purchase invoices, so the document model is exercised upstream | `erpnext/accounts/doctype/purchase_invoice/test_purchase_invoice.py`, `test_records.json` |
| Licence is GPL-3.0 | `license.txt` |

The REST surface itself is provided by the Frappe framework (`/api/resource/<DocType>`,
`/api/method/<dotted.path>`), not by this repository. That behaviour is documented by Frappe but
was **not** verified against a running Site in this bootstrap, because no Site exists yet.

## The Frappe framework: version, API versions, submit path

| Fact | Value |
| --- | --- |
| Repository | `frappe/frappe` |
| Pinned commit | `fcf94125c523f1eecbd84f5fa4d59233a096b2b9` (tip of `develop` on 2026-12-11) |
| Version at that commit | `17.0.0-dev` (`frappe/__init__.py`) |
| Licence | MIT (`LICENSE`) |
| Compatibility with the pinned ERPNext | ERPNext's `pyproject.toml` declares `[tool.bench.frappe-dependencies] frappe = ">=17.0.0-dev,<18.0.0"`, which is the 17 development line this commit is on |

### Two API versions exist at the same time

| | API v1 | API v2 |
| --- | --- | --- |
| Base | `/api/resource/<DocType>[/<name>]`, `/api/method/<dotted.path>` | `/api/v2/document/<DocType>[/<name>]`, mounted as a submount in `frappe/api/__init__.py` |
| Read a document | `GET /api/resource/<DocType>/<name>` | `GET /api/v2/document/<DocType>/<name>` |
| Create | `POST /api/resource/<DocType>` | `POST /api/v2/document/<DocType>` |
| Update | `PUT /api/resource/<DocType>/<name>` | `PUT /api/v2/document/<DocType>/<name>` |
| Run a document method (submit, cancel) | `POST /api/method/frappe.client.submit` | `POST /api/v2/document/<DocType>/<name>/method/<method>` (`frappe/api/v2.py::execute_doc_method`) |
| Authentication | `Authorization: token <api_key>:<api_secret>` (or a session cookie) | same |
| Permissions | the calling user's role permissions and document-level rules | same, plus `doc.check_permission(...)` before the method runs (`frappe/api/v2.py:453`) |
| Error shape | HTTP status with a JSON body carrying `exc_type`, `exception`, and `_server_messages` for validation failures | same family |

### `frappe.client.submit` is deprecated

At the pinned commit, `frappe/client.py:392` defines `submit(doc)` and calls:

```
deprecation_warning("2026-12-03", "v18",
    "frappe.client.submit is deprecated, use POST /api/v2/document/<doctype>/<name>/method/submit.")
```

So the RPC still works today and is scheduled for removal in v18. Pinning a new integration on it
would be pinning on a deprecated call. The adapter therefore uses the **v2 document method by
default** and keeps the v1 RPC only as an explicit compatibility path.

## Contract implemented by this platform

Base URL `FINPLAT_ERPNEXT__BASE_URL` (one per customer Site). Auth:
`Authorization: token <api_key>:<api_secret>`, read from OpenBao per customer. Which API the
adapter speaks is `FINPLAT_ERPNEXT__API_VERSION` (`v2` by default, `v1` only for a Site that does
not expose v2). Reads use `/api/resource` in both modes: it is not deprecated and it is the shape
the verification step depends on.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Read a document | `GET /api/resource/{doctype}/{name}` | Read-back verification, existence checks |
| Create a draft | `POST /api/resource/{doctype}` | Create the Purchase Invoice draft from the approved payload |
| Update a draft | `PUT /api/resource/{doctype}/{name}` | Correct a draft before approval |
| Submit (default) | `POST /api/v2/document/<DocType>/<name>/method/submit` | Submit after approval, on a Site that exposes v2 |
| Submit (v1 compatibility) | `POST /api/method/frappe.client.submit` with `{"doc": {...}}` | Submit on a Site without v2; deprecated upstream, removed in v18 |
| List with filters | `GET /api/resource/{doctype}?filters=[...]` | Duplicate detection (existing supplier invoice number) |
| GL entries for a document | `GET /api/resource/GL Entry?filters=[["voucher_no","=",name]]` | Verify the accounting effect, not just the document |

## Posting verification (the part that matters)

A stored external id is not proof of posting. After a submit call the platform performs a read-back:

1. `GET` the document. `docstatus` must be `1` (submitted).
2. The document's `grand_total`, `currency` and `supplier` must equal the approved payload's values.
3. At least one `GL Entry` must reference the document as `voucher_no`, and the sum of debit minus
   credit across those entries must be zero (double entry balanced).
4. Only then is the operation recorded as posted, with the document name, the GL entry names, the
   read-back timestamp and the correlation id.

Any failure produces `VerificationError`, and the process stops in a state that requires human
attention. It never reports success on the basis of the submit response alone.

## Posting lifecycle, actor recording and reconciliation hooks

Verified at the pinned commits:

| Fact | Where |
| --- | --- |
| `submit` and `cancel` are distinct permission types; `submit` additionally requires `meta.is_submittable` | `frappe/permissions.py` (ptype list, `has_permission`) |
| Document actions check the corresponding permission server-side, on the UI and API paths alike | `frappe/model/document.py`, `frappe/api/v2.py::execute_doc_method` |
| Submitting runs the document's `on_submit` hook; cancelling runs `on_cancel` | `frappe/model/document.py` (`run_post_save_methods`) |
| A Purchase Invoice creates its GL entries in `on_submit` and reverses them in `on_cancel` | `erpnext/accounts/doctype/purchase_invoice/purchase_invoice.py` (`on_submit` → `make_gl_entries`, `on_cancel` → `make_gl_entries_on_cancel`) |
| A `GL Entry` carries `voucher_type`, `voucher_no`, `voucher_detail_no`, `company`, `account`, `debit`, `credit`, `account_currency`, `party`, `cost_center`, `project`, `against_voucher_type`, `against_voucher`, `is_cancelled`, `posting_date`, `fiscal_year` | `erpnext/accounts/doctype/gl_entry/gl_entry.json` |
| An amended document points back at its original | `frappe/model/document.py` (`amended_from`, validated on insert) |
| Frappe records the document's owner, `modified` timestamp and version history per document | document fields and the Version log |

**What this does not give us.** Frappe records *that* a document was submitted and by whom, but it does
not tell us whether the submission came from our workflow or from a person in the UI. Document hooks and
events are useful for prompt observation, and they are not a completeness guarantee: a missed event, a
failed receiver or a direct database-level change leaves no reliable trace. That is why ADR-0011 pairs
event-driven observation with a periodic sweep of ERPNext's own documents and GL entries.

## Idempotency

ERPNext has no idempotency header. The platform therefore:

- derives a deterministic key per (customer, process instance, doctype, business reference);
- before creating a draft, queries for an existing document with the same supplier invoice number
  in the same Site and reuses it;
- stores an idempotency record with the request hash and the resulting document name;
- documents the residual race (two concurrent creations) as a known limitation, mitigated by the
  workflow's single-instance-per-invoice guarantee.

## What the platform never does

- Never writes to a Site other than the one bound to the customer in the client-site registry.
- Never mutates a submitted document. A correction is a reversal or amendment document.
- Never reads or stores a ledger balance as its own record.
- Never uses an ERPNext credential shared between customers.

## Mock-tested vs needing a real Site

| Behaviour | State |
| --- | --- |
| v2 submit route selection and request shape | mock-tested (`tests/contracts/test_erpnext_adapter.py`) |
| v1 compatibility submit | mock-tested |
| Draft creation and duplicate reuse by business identity | mock-tested |
| Read-back verification: `docstatus`, totals, currency, supplier, balanced GL entries | mock-tested |
| `_server_messages` surfaced as a readable error | mock-tested |
| Authentication with a real API key/secret pair | **needs a real Site** |
| Whether the v2 route exists and behaves as read in the source | **needs a real Site** |
| Actual `Purchase Invoice` field acceptance (`bill_no`, `bill_date`, `credit_to`, `expense_account`, `taxes[].account_head`) | **needs a real Site** |
| GL entry shape and the trial-balance effect | **needs a real Site** |
| Multi-company Sites (the platform sends `company` explicitly) | **needs a real Site** |
| Customer read-only role, Company restriction, private-file access, report scoping | **needs a real Site**; see the verification matrix |

## Gaps and unverified areas

- No ERPNext Site exists in this bootstrap. Every ERPNext call in tests is served by a mocked
  transport.
- The exact JSON shape of `Purchase Invoice` fields (`bill_no`, `bill_date`, `credit_to`,
  `items[].expense_account`, tax rows) was read from the schema file, not validated against a live
  Site. **Field mapping is provisional** and stays provisional until it is confirmed against a real
  Site (tracked in `docs/roadmap.md`, phase 1).
- The v2 response envelope was not exercised against a live Site. The adapter therefore does not
  trust the submit response for anything: it reads the document back.
- Frappe's permission model was reviewed at the call site (`doc.check_permission`), not exercised.
  Which role the platform's API user needs for `submit` on a Purchase Invoice is a question for the
  first real Site.
