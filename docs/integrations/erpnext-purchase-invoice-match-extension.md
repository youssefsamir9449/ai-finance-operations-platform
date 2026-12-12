# Purchase Invoice identity: the required Site-side capability

## Status

The app that implements this contract is in this repository at
`site_extension/finance_platform_erpnext`. **It is not installed on any customer Site, and nothing in
this repository has run it against a Frappe bench.** No customer Site has been verified.

Until the app is installed, its backfill has run, and the concurrency tests in
`tests/integration/test_purchase_invoice_identity_concurrency.py` pass on the target Frappe version
and database engine, release gate C14 stays open and the platform treats the capability as absent.

## Why the previous design was not enough

`ErpNextClient.ensure_draft()` used to prove the absence of a matching Purchase Invoice with a
complete read, and then create one with a POST. Two HTTP requests are two decisions. Between them:

- another platform worker could create the same invoice under a different idempotency key;
- a Desk user could create it;
- a REST client could create it;
- a retry after a lost response could create it.

The platform's durable idempotency store cannot see any of those. It protects one logical operation
by its key, and the race is between different keys - or between the platform and a human. The only
component that can arbitrate is the customer Site's database, so the guarantee has to live there.

A complete List is also not a completeness proof: `frappe.get_list` applies the integration
principal's permissions and the Site's permission-query conditions, so a matching invoice hidden by a
User Permission is absent from a valid, empty response. That is why the read-only method still uses
one narrowly scoped `frappe.get_all` after its own authorization, and why the write path no longer
depends on a read at all.

## The reservation

`Finance Platform Purchase Invoice Identity` holds one permanent row per identity:

| Field | Meaning |
| --- | --- |
| `reservation_key` (primary key) | `sha256(canonical(company, bill_no, supplier))` |
| `identity_tuple` | the exact canonical serialisation the key was derived from |
| `company`, `bill_no`, `supplier` | the identity, used exactly as given |
| `purchase_invoice` | the Purchase Invoice that owns it |

The canonical serialisation is length-prefixed (`3:Acme|5:INV-1|5:SUP-1`), so no two different
tuples can produce one string. Nothing is trimmed, case-folded or normalised: two values that differ
by a space are two identities, because they are two different supplier invoice numbers to an
accountant.

**The uniqueness primitive is the primary key.** Not a `SELECT` followed by an `INSERT`, not a Python
lock, not an advisory lock. Two transactions that try to reserve one identity both attempt an insert;
the database commits one and rejects the other. A DocType name is the primary key in Frappe. This release's supported ERPNext v15/v16 runtime is
MariaDB only; PostgreSQL is rejected by the capability contract.

The stored tuple is always checked against the requested tuple after loading. The hash is a key, not
a proof: a row whose `identity_tuple` does not reproduce its key is refused, not trusted.

## How the reservation is enforced

`hooks.py` registers one document event:

```python
doc_events = {
    "Purchase Invoice": {
        "validate": "finance_platform_erpnext.identity.reserve_on_validate",
    }
}
```

Verified against the framework source for both supported releases
(`frappe/model/document.py`, version-15 and version-16), `Document.insert()` runs
`before_insert` → `set_new_name` → `run_before_save_methods` (which runs `validate`) → `_validate`
→ `db_insert` → `after_insert`. So at `validate` the document already has its name and has not been
written: the reservation is inserted in the same transaction, before the invoice row, and a failure
after it takes the reservation with it.

Because every supported creation path runs the document lifecycle - Desk, REST v1, REST v2, imports
that build documents, and this app's endpoint - one hook covers all of them.

What it does:

1. Skips a document with an incomplete identity. ERPNext allows a Purchase Invoice with no supplier
   invoice number, and such a document is outside this contract. Skipping is what keeps the hook from
   refusing ordinary Site work.
2. Reserves the identity of a document that has one, inside the request's transaction.
3. Refuses a different Purchase Invoice that tries to claim a reserved identity, with a validation
   error naming the owning invoice.
4. Lets the owning invoice save again without a second row.
5. Keeps the previous reservation when an invoice's identity changes: the old identity stays reserved
   by that invoice and is never silently freed.
6. Never releases a reservation on submit, cancel or delete. Cancelling a document is not the same as
   the supplier invoice never having existed.

## The atomic endpoint

```
POST /api/method/finance_platform.api.ensure_purchase_invoice_draft
     { "company": ..., "bill_no": ..., "supplier": ..., "document": { ... } }
```

Authorization, in this order, before anything is written:

1. The session user is the configured `integration_user`. `Guest`, `Administrator` and any other user
   are refused. Knowing a method name is not authorization.
2. The principal holds both the configured `match_role` and `ensure_role`.
3. The requested Company is an exact member of the Site-side `companies` allowlist. The request cannot
   widen it.
4. The identity is complete, and the payload's `company`, `bill_no` and `supplier` equal it exactly.
5. The payload carries no lifecycle or identity field: `doctype`, `name`, `docstatus`, `status`,
   `owner`, `creation`, `modified`, `modified_by`, `amended_from`, `parent*` are refused. The endpoint
   creates a Draft; it does not accept one.

Then, in one transaction:

| State | Behaviour |
| --- | --- |
| No reservation | create the Purchase Invoice through the normal lifecycle; the hook reserves |
| Reservation, owner is a Draft | return it with `outcome: existing` |
| Reservation, owner is Submitted or Cancelled | refuse; never create a replacement |
| Reservation names a missing invoice | fail closed |
| Reservation whose owner no longer carries the tuple | fail closed |
| Concurrent insert won | roll back to the savepoint, read the winner, prove it, return `existing` |

The concurrency case is the delicate one. A duplicate reservation primary key raises
`frappe.DuplicateEntryError`. The insert runs inside a savepoint; after the collision the loser
rolls back to that savepoint, then reads the reservation with `for_update=True` and validates
its exact tuple. It then reads the named Purchase Invoice directly with `cache=False` and
`for_update=True`, without an ordinary `db.exists()` prerequisite, and verifies the returned
name, Company, supplier invoice number, Supplier and Draft `docstatus == 0`. The endpoint's
creation attempt is protected by its own savepoint. A missing or inconsistent winner fails closed.

These current reads are intended for MariaDB REPEATABLE READ with
`innodb_snapshot_isolation=OFF`. If `innodb_snapshot_isolation=ON`, MariaDB can reject a
locking read for a row outside the transaction's earlier read view with `ER_CHECKREAD`; the
transaction is rolled back. Capability therefore reports the real setting and refuses readiness
when it is ON. The app does not change global or session settings on behalf of the customer.

`frappe.db.commit()` is never called in the endpoint or the hook: the reservation and the invoice
share the request's transaction, and the framework commits it once.

### The response

```json
{
  "contract": "finance-platform.purchase-invoice-ensure.v1",
  "outcome": "created",
  "authorized": true,
  "authorized_as": "finplat-integration@example.test",
  "authorized_role": "Finance Purchase Invoice Creator",
  "company": "Example Company",
  "identity": {"bill_no": "INV-1", "supplier": "SUP-1"},
  "doctype": "Purchase Invoice",
  "name": "PI-0001",
  "docstatus": 0
}
```

`outcome` is the Site's statement about the transaction it committed, and the platform reports
`DraftResult.created` from it alone. Nothing about amounts, child rows, attachments or supplier data
is returned.

The platform validates every field before it believes any of it. A response that cannot be validated
after a successful POST is an ambiguous write: the idempotency key becomes `uncertain`, no second
create is sent, and reconciliation may later adopt the invoice after a fresh authorized read.

## The read-only methods

`GET /api/method/finance_platform.api.find_purchase_invoice_matches?company=&bill_no=&supplier=`
returns the complete match set for one identity, with the versioned
`finance-platform.purchase-invoice-match.v1` envelope. It exists for adoption and reconciliation, not
as a duplicate-prevention mechanism.

`GET /api/method/finance_platform.api.purchase_invoice_identity_capability` answers with the contracts
the Site implements, the DocType that holds the reservations and how uniqueness is enforced. Readiness
probes it per customer and fails closed on a missing endpoint, a wrong contract version, a different
uniqueness primitive or a database engine this guarantee is not written for.

## Installation

```bash
bench get-app /path/to/site_extension
bench --site staging.example.test install-app finance_platform_erpnext
bench --site staging.example.test migrate
```

`site_config.json`:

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

The integration principal is a normal user holding those two roles and create permission on Purchase
Invoice. It is never `Administrator` and never holds `System Manager`, and the roles are grants to
this narrow capability, not general invoice administration. The app grants no write permission on the
reservation DocType to anyone: the rows are written by the app, with its own bounded bypass.

## The migration

`bench migrate` runs `backfill_purchase_invoice_identities`. It:

1. reads every Purchase Invoice with a complete identity;
2. stops before writing anything if two invoices share an identity, and names every conflicting
   document and its tuple in the error and the Error Log;
3. otherwise reserves one identity per invoice, verifying each reservation against the invoice it was
   derived from;
4. reports how many invoices carry an incomplete identity and are not reserved.

It is idempotent. If a reservation names an invoice that no longer matches its tuple, the patch fails
closed instead of rewriting it.

### Resolving pre-existing duplicates

The operator resolves them; the app does not choose. Read the named documents, decide which one is
the real supplier invoice from the supplier's own document and the amounts, cancel and delete the
duplicate through the normal workflow or amend it to its correct identity, then run `bench migrate`
again.

## Rollback

`bench --site <site> uninstall-app finance_platform_erpnext` removes the hook and the reservation
DocType, which re-opens the race. The platform fails closed when the capability is absent:
`ensure_draft` refuses rather than falling back to match-then-create. Removing the app is therefore a
deliberate act, taken when the platform no longer creates Purchase Invoices on that Site.

## What is enforced, and what is not

Enforced: every Purchase Invoice created through Frappe's document lifecycle.

Not enforced, and stated so nobody assumes otherwise:

- **Direct SQL or bulk inserts** that write `tabPurchase Invoice` without building a document bypass
  `validate` and therefore the reservation.
- **Database restores** that copy invoice rows without the reservation table, or copy the reservation
  table without its invoices.
- **A Site without the app**, or where the patch has not run: the platform refuses to write, but a
  Desk user can still create invoices, and they will not be reserved.

## Runtime readiness contract v2

The Site does not return a static declaration of readiness. The GET capability endpoint reports and
validates the actual `frappe.__version__`, active database engine/version/isolation, physical
reservation table columns and primary key, installed DocType metadata, and successful migration state.
It also performs a read-only paged coverage check: every current Purchase Invoice with a complete
`(company, bill_no, supplier)` identity must have a reservation with the same key and owning invoice.
Historical reservations are allowed to remain after a document changes identity or is deleted because
the reservation is intentionally permanent.

The endpoint requires both the successful
`finance_platform_erpnext.patches.v1_0.backfill_purchase_invoice_identities` Patch Log entry and
current coverage. That second check matters because Frappe v15/v16 app uninstall drops the app's
DocType table, while a Patch Log record may survive. The endpoint is read-only; it never performs
backfill work.

Supported Frappe/ERPNext versions are major v15 and v16, with MariaDB only: v15 requires MariaDB
10.6.6+ and v16 requires MariaDB 11.8. PostgreSQL is deliberately rejected. Isolation is detected
using `tx_isolation` before MariaDB 11.1 and `transaction_isolation` from 11.1 onward. The
Capability contract v3 also reports the actual `innodb_snapshot_isolation` session value. On
releases containing that variable, only `OFF` is supported; `ON` refuses readiness. MariaDB
11.8 defaults it to ON, so that release requires an explicit database configuration change before
the Site can be advertised as ready. Older releases that predate the variable report
`not_available` only when the version is a known pre-introduction release. Unknown release lines
or uninspectable values fail closed.

The runtime hook readiness check uses the merged `frappe.get_hooks("doc_events", {})` registry
available in Frappe v15 and v16, requires the exact Purchase Invoice `validate` dotted path once,
and resolves it to the installed app's `identity.reserve_on_validate` function. A source file on
disk is not runtime-registration evidence. The Platform rejects missing or malformed version,
engine, isolation, snapshot setting, hook, schema, Patch Log, coverage and readiness fields. It
does not accept a capability response that only names the expected DocType or uniqueness mechanism.

Upstream compatibility references: [Frappe installation prerequisites](https://docs.frappe.io/framework/user/en/installation), [MariaDB system variables](https://mariadb.com/docs/server/server-management/variables-and-modes/server-system-variables), [MariaDB InnoDB system variables](https://mariadb.com/docs/server/server-usage/storage-engines/innodb/innodb-system-variables), and [ERPNext issue #56865](https://github.com/frappe/erpnext/issues/56865).

## Complete-match response contract v2

The Site uses one bounded query with a limit of three. It returns up to two candidate rows. If a third
row exists, the result is explicitly `overflow=true`, `complete=false`,
`match_count=null`, and `match_count_lower_bound=3`. The Platform refuses an overflow result.
For zero, one or two rows, `match_count` is exact because the entire result was retrieved in that
same query; `match_count_lower_bound` is null. The endpoint never reports a truncated result as
complete and does not fetch an unbounded set.

## What has been proven

- The app's logic - key derivation, tuple verification, the reservation protocol including the
  lost-race recovery, authorization, payload validation, the backfill's refusal - is covered by
  `tests/unit/test_site_extension_identity.py`, which runs against a stand-in framework.
- The platform's side - the request it sends, the response it accepts, `created` coming from the
  Site's outcome, the capability probe and the readiness check - is covered by
  `tests/contracts/test_purchase_invoice_identity.py` and the existing adapter suite.
- The hook's execution point and the duplicate-key behaviour were checked against the Frappe v15 and
  v16 sources, not assumed.

## What has not been proven

That two independent database transactions cannot commit two Purchase Invoices with one identity
and that the loser returns the real winner. That needs a real Bench, a real supported MariaDB
release, REPEATABLE READ, `innodb_snapshot_isolation=OFF` wherever the variable exists, and
concurrent connections. The live workflow is manual-dispatch-only on the self-hosted
`[self-hosted, frappe-bench]` runner. It requires exactly five unique evidence scenarios, validates
the server/version/isolation/snapshot/hook/connection/run/commit metadata and persisted counts, and
fails on skips or absent artifacts.

The harness still invokes the Site Python API directly and races it against native
`Document.insert()`. It does not exercise the real Platform HTTP request to the Site endpoint,
Frappe REST authentication, or actual Desk/REST creation routes. A real customer-Site installation
and Backfill have also not been verified. No live Bench run was obtained in this review. The
database guarantee, HTTP routing/authentication and customer-Site evidence remain outstanding;
C13 and C14 stay open.
