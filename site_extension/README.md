# `finance_platform_erpnext` - the customer-Site app

A small Frappe app that gives a customer Site one thing: a database-enforced reservation of each
Purchase Invoice's supplier invoice identity, `(company, bill_no, supplier)`.

The implementation is a candidate Site-side uniqueness boundary, not yet a proven production guarantee.
It must not be described as race-safe until the real MariaDB Frappe Bench suite passes.

The platform's `ErpNextClient.ensure_draft()` used to match an existing Purchase Invoice with a GET
and then create one with a POST. Two requests are not one decision: another worker, another platform
process, or a Site user could create the same invoice in between, and the platform's local
idempotency store cannot see them. This app moves the uniqueness decision to the Site database, where a primary-key reservation can
arbitrate the competing writes once installed and verified.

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

## Supported runtime and Site readiness

The capability contract accepts Frappe major versions **15 and 16 only**. It reads the installed
`frappe.__version__`; it does not infer the version from a configured label.

The current database checks are explicit:

| Frappe / ERPNext major | Supported database | Minimum database version |
| --- | --- | --- |
| 15 | MariaDB | 10.6.6+ |
| 16 | MariaDB | 11.8 |

**PostgreSQL is not a supported database for the released ERPNext v15/v16 combinations.** Frappe
contains a PostgreSQL adapter, but that does not establish ERPNext compatibility. Frappe's current
installation matrix lists MariaDB for v15 and v16, and an ERPNext maintainer explicitly stated that
PostgreSQL is unsupported on v16 and available only on `develop`. This extension therefore rejects
PostgreSQL for these supported ERPNext releases rather than advertising an unverified database as
ready. Revisit PostgreSQL only after ERPNext officially supports it on a released branch and this
project adds that release to its tested version matrix.

The MariaDB v15/v16 minimums above follow the current Frappe installation prerequisites. Isolation
detection is version-aware: MariaDB releases before 11.1 are queried through `tx_isolation`, while
11.1 and later are queried through `transaction_isolation`. The selected value is read from the
active session; an unknown version, missing value or database error fails readiness.

Winner recovery uses current locking reads for both the reservation and its owning Purchase Invoice.
MariaDB's `innodb_snapshot_isolation` changes that behavior: when the variable is ON, a locking
read for a row outside the transaction's earlier read view can raise `ER_CHECKREAD` and roll back
the transaction. The implementation does not change a server setting automatically. Where the
variable exists, the deployment must explicitly configure `innodb_snapshot_isolation=OFF` and
Capability verifies the actual session value. Releases before the variable's introduction report
`not_available` only when that release is known not to contain it. MariaDB 11.8 defaults this
setting to ON, so an unconfigured 11.8 Site is not ready for this capability.

The read-only `purchase_invoice_identity_capability` endpoint verifies the real framework version,
database engine/version/isolation/snapshot-isolation state, installed DocType metadata, physical
table columns and primary key, runtime-merged Purchase Invoice validate hook, and successful
backfill Patch Log entry. The hook check reads Frappe's merged runtime
`get_hooks("doc_events", {})` registry and resolves the exact handler; it does not treat the
presence of `hooks.py` as proof the running Site loaded it. The endpoint then scans current
Purchase Invoices and reservations to prove every current complete identity has the reservation
naming that invoice. Historical reservations are allowed to remain after an invoice identity
changes or the invoice is deleted; they continue to lock the old identity.

Capability contract v3 returns `ready=true` only after these checks, including
`innodb_snapshot_isolation=OFF` where that variable exists. The endpoint does not run or repair a
migration. Call it with the configured integration principal through
`GET /api/method/finance_platform_erpnext.api.purchase_invoice_identity_capability`. The Platform
also checks every required field and fails closed if any fact is absent, inconsistent or unsupported.

The complete-match endpoint uses contract v2. It retrieves at most three rows in one query: at most
two are returned as candidates, and a third is only an overflow sentinel. When overflow is true,
`match_count` is null and `match_count_lower_bound` is 3. An overflow or incomplete result is never
a valid single-candidate adoption response.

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

Frappe's patch runner commits before a patch, runs it, records the Patch Log entry only after success,
and commits the successful patch; an exception rolls back the patch's database writes and leaves no
successful Patch Log entry. The duplicate scan happens before the first reservation insert, so a
duplicate-group failure writes no reservations. DocType installation/schema DDL is a separate
migration concern and must not be assumed to roll back with the data transaction. The capability
probe requires the successful Patch Log entry **and** re-verifies live invoice-to-reservation
coverage; a stale Patch Log alone is insufficient.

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

Frappe v15 and v16's app-removal code drops the non-single DocType table before deleting
its DocType metadata. Uninstalling therefore removes the hook **and destroys the reservation rows**;
existing Purchase Invoice rows remain. The framework Patch Log is not the reservation table and can
remain after uninstall. Reinstalling and running `bench migrate` is not, by itself, proof that the
old reservations were restored.

A safe rollback sequence is:

1. stop Platform invoice writes and prevent Desk/REST creation paths from creating complete invoice
   identities while the app is absent;
2. take and verify a full Site database backup (and the files backup needed by the Site);
3. decide whether to restore the complete pre-change Site backup or intentionally remove the app;
4. if uninstalling, use `bench --site <site> uninstall-app finance_platform_erpnext` only after
   approving the loss of the reservation table and the temporary loss of identity protection;
5. do not re-enable writes after a reinstall until the reservation table has been fully backfilled
   and the capability endpoint reports readiness.

There is no tested data-preserving uninstall/downgrade procedure in this change. After a successful
install has been uninstalled, the prior Patch Log row may prevent the old patch from running again;
the coverage scan will correctly keep readiness false if any current complete invoice is missing a
reservation. Restore the full pre-uninstall backup or use a separately reviewed recovery procedure.
Do not manually delete Patch Log rows or claim that an ordinary reinstall repairs the data.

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



Upstream compatibility references:

- [Frappe installation prerequisites](https://docs.frappe.io/framework/user/en/installation) list MariaDB 10.6.6+ for v15 and MariaDB 11.8 for v16.
- [ERPNext issue #56865](https://github.com/frappe/erpnext/issues/56865) records the maintainer statement that PostgreSQL is not supported on v16 and is develop-only.

## What is proven, and what is not

The app's logic - key derivation, tuple verification, authorization, payload validation, the
reservation protocol, the patch's duplicate refusal - is covered by tests that run without a Site, in
`tests/unit/test_site_extension_identity.py`.

The property that actually matters - two independent transactions cannot commit two Purchase
Invoices with the same identity - can only be shown against a real Frappe Bench with the supported
MariaDB configuration and `innodb_snapshot_isolation=OFF` where that variable exists. PostgreSQL
is explicitly rejected for ERPNext v15/v16 and is not a release target. The live harness uses
version-aware isolation inspection shared with Capability, records the actual snapshot setting,
runtime hook state, worker connection IDs, persisted counts, workflow run ID and commit SHA, and
requires five scenarios exactly once. The hosted structure job does not run this job; the
concurrency job is manual-dispatch-only on the configured self-hosted Bench runner and fails on
skips or missing/invalid evidence.

The live harness currently invokes the Site Python API directly and races it against native
`Document.insert()`; it does not prove the real Platform HTTP boundary, Frappe REST
authentication, Desk/REST routing, customer-Site installation or a customer Backfill. No real
Bench evidence has been obtained in this review. **The race is not yet proven closed and release
gates C13 and C14 stay open.**
