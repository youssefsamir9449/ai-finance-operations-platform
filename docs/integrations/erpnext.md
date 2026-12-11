# ERPNext integration contract

Upstream: `frappe/erpnext`, reviewed at commit `58f9eef4af9a05a9a37e20d095716f0da49e7edf`
(default branch `develop`), licence GPL-3.0. Consumed over its REST API. No source code copied.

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

## Contract implemented by this platform

Base URL `FINPLAT_ERPNEXT__BASE_URL` (one per customer Site). Auth:
`Authorization: token <api_key>:<api_secret>`, read from OpenBao per customer.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Read a document | `GET /api/resource/{doctype}/{name}` | Read-back verification, existence checks |
| Create a draft | `POST /api/resource/{doctype}` | Create the Purchase Invoice draft from the approved payload |
| Update a draft | `PUT /api/resource/{doctype}/{name}` | Correct a draft before approval |
| Submit | `POST /api/method/frappe.client.submit` with `{"doc": {...}}` | Submit after approval |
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

## Gaps and unverified areas

- No ERPNext Site exists in this bootstrap. Every ERPNext call in tests is served by a mocked
  transport.
- The exact JSON shape of `Purchase Invoice` fields (`bill_no`, `bill_date`, `credit_to`,
  `items[].expense_account`, tax rows) was read from the schema file, not validated against a live
  Site. Field mapping is provisional and must be confirmed on the first real Site.
- Multi-company Sites: the platform passes `company` explicitly on every document; behaviour when a
  Site has several companies was not exercised.
