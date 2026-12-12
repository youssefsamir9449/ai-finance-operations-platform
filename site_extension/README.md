# `finance_platform_erpnext` - the customer-Site app

A small Frappe app that gives a customer Site one thing: a database-enforced reservation of each
Purchase Invoice's supplier invoice identity, `(company, bill_no, supplier)`.

The platform's `ErpNextClient.ensure_draft()` used to match an existing Purchase Invoice with a GET
and then create one with a POST. Two requests are not one decision: another worker, another platform
process, or a Site user could create the same invoice in between, and the platform's local
idempotency store cannot see them. This app closes that gap on the Site, where the database can
arbitrate.

**Not installed anywhere.** No customer Site has run it, and nothing in this repository has executed
it against a Frappe bench. See "What is proven, and what is not" at the end.

## What it adds

| Piece | What it is |
| --- | --- |
| `Finance Platform Purchase Invoice Identity` | One row per identity. Its primary key is the SHA-256 of the length-prefixed tuple, so the database decides which transaction owns an identity. |
| `Purchase Invoice.validate` hook | Reserves the identity of every Purchase Invoice with a complete one, inside the same transaction as the invoice write. Covers Desk, REST v1, REST v2 and the atomic endpoint, because all of them run the document lifecycle. |
| `finance_platform_erpnext.api.ensure_purchase_invoice_draft` | `POST /api/method/...` - reserve, create, or adopt, in one transaction, with an explicit `created`/`existing` outcome. |
| `finance_platform_erpnext.api.find_purchase_invoice_matches` | `GET` - the read-only complete match the platform still uses for initial adoption. |
| `finance_platform_erpnext.api.purchase_invoice_identity_capability` | `GET` - what this Site implements and how uniqueness is enforced, so the platform can refuse a Site that cannot honour the contract. |
| Backfill patch | Reserves identities for invoices that existed before the app was installed, and refuses to run if the Site already holds duplicates. |

## Install

On the staging host, as the bench user:

```bash
bench get-app /path/to/site_extension          # or a git URL
bench --site staging.example.test install-app finance_platform_erpnext
bench --site staging.example.test migrate       # runs the backfill patch
```

Then configure the Site. `site_config.json`:

```json
{
  "finance_platform_purchase_invoice": {
    "integration_user": "finplat-integration@example.test",
    "match_role": "Finance Purchase Invoice Matcher",
    "ensure_role": "Finance Purchase Invoice Creator",
    "companies": ["Example Company"]
  }
}
```

The app refuses to answer anything without that block. The integration user is a normal user with
those two roles and create permission on Purchase Invoice; it is never `Administrator` and never
holds `System Manager`. The Company allowlist is the only source of Company authority - the request
cannot widen it.

## The migration

`bench migrate` runs `backfill_purchase_invoice_identities` after the DocType exists. It:

1. reads every Purchase Invoice with a complete identity;
2. **stops before writing anything** if two invoices share an identity, and names every conflicting
   document and its tuple in the error and the Error Log. It does not pick a winner, merge, cancel or
   edit anything;
3. otherwise reserves one identity per invoice, verifying that each reservation names the invoice it
   was derived from;
4. reports how many invoices carry an incomplete identity and are therefore not reserved (an invoice
   with no supplier invoice number is outside the platform's matching contract).

It is safe to rerun: an existing reservation is verified and left alone. If a reservation names an
invoice that no longer matches its tuple, the patch fails closed instead of rewriting it.

### Resolving pre-existing duplicates

An operator resolves a duplicate group the way an accountant would, and this app does not do it for
them:

1. read the conflicting documents the error names;
2. decide which one is the real supplier invoice - usually by comparing the supplier's own document,
   the amounts and the posting date;
3. cancel and delete the duplicate through the normal ERPNext workflow, or amend it to its correct
   identity;
4. run `bench --site <site> migrate` again.

A cancelled invoice keeps its identity reserved: cancelling is not the same as the supplier invoice
never having existed.

## Rollback

```bash
bench --site staging.example.test uninstall-app finance_platform_erpnext
```

Uninstalling removes the hook and the DocType with its reservations. That re-opens the race, so it is
a deliberate act: do it only when the platform no longer creates Purchase Invoices on that Site. The
platform fails closed when the capability is absent - `ensure_draft` refuses rather than falling back
to match-then-create.

## What is enforced, and what can bypass it

Enforced: every Purchase Invoice that goes through Frappe's document lifecycle - Desk, REST v1, REST
v2, imports that build documents, and this app's endpoint - because the reservation is created in
`validate`, in the same transaction, before the row is written.

Not enforced, and stated here so nobody assumes otherwise:

- **Direct SQL or bulk inserts** that write `tabPurchase Invoice` without constructing a document.
  They bypass `validate` and therefore the reservation.
- **Database restores** that copy invoice rows without the reservation table, or copy the reservation
  table without its invoices.
- **A Site where the app is not installed**, or where the patch has not run: the platform refuses to
  create in that case, but a Desk user still can.

## What is proven, and what is not

The app's logic - key derivation, tuple verification, authorization, payload validation, the
reservation protocol, the patch's duplicate refusal - is covered by tests that run without a Site, in
`tests/unit/test_site_extension_identity.py`.

The property that actually matters - two independent transactions cannot commit two Purchase
Invoices with the same identity - can only be shown against a real Frappe bench with MariaDB or
PostgreSQL. Those tests are in `tests/integration/test_purchase_invoice_identity_concurrency.py` and
skip unless a bench is configured. **Until they have run against the target Frappe version and
database engine, the race is not proven closed, and release gate C13 stays open.**
