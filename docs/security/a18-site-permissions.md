# A18: Site-side permissions for the agency integration user

Gate A18 asks whether the agency's Site itself stops a credential from doing what the platform's code
says it must not. The platform can refuse a request; only the Site can refuse a request the platform
never saw, and only the Site decides what its own credential may read, write and submit.

**Status: `BLOCKED`.** No staging Site exists in this environment, so nothing on this page has been
applied, inspected or verified. It is the configuration to deploy and the evidence to collect, not
evidence that it works. The code that depends on it refuses rather than assumes: a Company-scoped
update needs the Site-side conditional update to exist (see below), and a Site without it cannot write
those documents at all.

## What the credential is, and what it is not

| Property | Value |
| --- | --- |
| Identity | one dedicated integration user for the agency, e.g. `finplat-agency@<agency domain>` |
| Authentication | a Frappe API key/secret pair for that user |
| Roles | least privilege, listed below - never `System Manager`, never `Administrator` |
| Company | restricted to the agency's own Company through a User Permission, not by convention |
| Storage | the secret lives in a secret manager and reaches the process as a reference (`env:`, `openbao:`); never in the repository, a fixture, a log or a chat message |

`System Manager` and `Administrator` are excluded by the platform as well as by this document: the
staging configuration refuses a user whose roles include either, and the Site extension refuses to
assign either (`ASSIGNABLE_ROLES` in `deploy/site-extension/finance_platform_staging/api.py`).

## Roles and DocType permissions

| DocType | Read | Write | Submit | Cancel | Why |
| --- | --- | --- | --- | --- | --- |
| Customer | yes | yes | n/a | n/a | the agency's own customers are created as drafts |
| Project | yes | yes | n/a | n/a | pre-reads and draft creation |
| Task | yes | yes | n/a | n/a | pre-reads and draft creation |
| Quotation | yes | yes | **no** | no | the platform creates drafts; a human submits |
| Timesheet | yes | yes | **no** | no | as above |
| Sales Invoice | yes | yes | **no** | no | as above |
| Payment Entry | yes | yes | **no** | no | as above |
| Everything else | **no** | **no** | no | no | not used by the platform |

Submit is deliberately absent. The transport this credential drives has no submit operation at all
(`AgencySiteTransport.SUBMIT_OPERATION = None`), and the Site must not grant one: a permission the
platform does not use is a permission an attacker who obtains the credential does.

The roles that carry those permissions are the stock ERPNext ones - `Accounts User`, `Sales User`,
`Purchase User`, `Stock User` where a DocType needs them - with DocType-level overrides that remove
submit and cancel. Do not use a role that carries `System Manager`, `Accounts Manager` with submit
rights, or any role with "All DocTypes" access.

## Company restriction

A User Permission on the integration user for `Company` = the agency's own Company, with
`apply_to_all_doctypes` set. This is the control that makes a foreign document invisible rather than
merely refused: with it, a read that names another Company returns nothing, and a write into another
Company is refused by the Site.

Two things must be verified on a real Site rather than assumed from the setting:

- that a list read scoped to the agency's Company returns no row of another Company;
- that a write naming another Company is refused by the Site even when the platform does not refuse it
  first.

The second is the one that matters: the platform's own refusal is already tested, and a control that
only works when the platform is correct is not a control.

## Company-scoped conditional update

`finance_platform_staging.company_update.conditional_update` is the only way a Company-scoped
document is updated. On Frappe 15, the method first verifies that the DocType table is InnoDB, then
loads the document with `frappe.get_doc(doctype, name, for_update=True)`. Frappe's
`Document.load_from_db()` passes that flag to the database read, so the document object used by the
operation is loaded by the locking read, not by an ordinary read before or after a separate lock.

The Company is checked on that locked object. The Site then checks
`frappe.has_permission(doctype, "write", doc=document)` against that same object, applies only the
existing allowlisted fields, and calls normal `document.save()` without bypassing permissions. After
save, the Company is verified with a second `SELECT ... FOR UPDATE` current read while the first row
lock is still held. There is no name-only permission check before lock, no ordinary stale reload, and no
manual commit in the endpoint. An exception leaves Frappe's POST request lifecycle to roll the
transaction back.

The endpoint refuses non-MariaDB storage and any table engine other than InnoDB. It also
checks that the active session has autocommit disabled and that MariaDB reports an active transaction
before acquiring the document. This matters because an InnoDB `FOR UPDATE` lock is transaction-scoped;
under autocommit it could be released at statement end, before the POST request finishes. Frappe 15's
REST v2 update implementation also uses `frappe.get_doc(..., for_update=True)`; this is the supported
locking load mechanism, not an assumption that a separate raw lock protects a later ordinary document
read.

## One bounded permission-aware complete agency read

`finance_platform_staging.agency_reads.complete_read` is the one named POST operation used by every
completeness-required agency pre-read and operation-key reconciliation. It is not a generic RPC. It
validates the fixed DocType allowlist and field/filter shapes, then calls permission-aware
`frappe.get_list()` exactly once with deterministic `name asc` ordering, `start=0` and
`page_length=501`. The server-side accepted maximum remains fixed at 500: 0–500 visible rows are
returned, while 501 or more cause immediate refusal. There is no OFFSET loop, page accumulation,
second COUNT, or overflow query. `list_page()` remains a separate ordinary pagination API and makes no
completeness claim.

Frappe 15's `frappe.get_list()` delegates to `DatabaseQuery.execute()`. In that one execution,
Frappe checks DocType read permission, builds role/User Permission, ownership, sharing and registered
permission-query conditions, applies field-level read permissions, and executes the bounded list
query. Since the endpoint does not invoke another page query, it does not rebuild those effective
conditions page by page. The Site does **not** claim that this makes Redis cache entries, permission
invalidation, or arbitrary hook state part of a MariaDB transaction snapshot. Frappe evaluates its
normal authorization inputs during the single call; a custom permission hook must remain safe and
deterministic for that invocation. If a requested field is removed by field-level permissions, the
endpoint detects the missing field and refuses rather than weakening the permission check.

The endpoint retains these runtime prerequisites on the active request connection:

- MariaDB;
- session isolation exactly `REPEATABLE READ`;
- autocommit disabled and an active Frappe request transaction;
- InnoDB for the requested DocType table and the existing permission-related tables checked by the
  endpoint.

For Company-scoped DocTypes, the Site independently requires
`frappe.conf["finance_platform_staging_agency_company"]` to name the agency Company and checks the
request's Company equality filter against that value. The transport also injects its own bound Company.
This setting does not replace Frappe User Permissions; the single permission-aware list query must still
enforce the integration user's effective access. Missing or malformed identities, duplicates, omitted
requested fields, foreign Company rows, a result beyond 500, or unverifiable prerequisites refuse the
entire operation.

These are code-level requirements, not live evidence. No Frappe 15 Site or MariaDB instance has been
tested in this PR. The endpoint does not fall back to separate HTTP count/page calls.

## Network policy

The Site's API is reachable only from the platform's egress addresses, over HTTPS, with a TLS
certificate the platform validates. Anything else - a public API, an IP allowlist that includes the
world, plain HTTP - is not a staging Site for this purpose.

`deploy/staging/staging.example.json` refuses a plain-HTTP Site URL unless it is loopback, which is a
check on the platform's side. The policy itself is a Site and network concern, and verifying that it is
active is one of the evidence items below.

## Rotation

- The API secret is rotated on a documented schedule and immediately on any suspicion of exposure.
- Rotation is two-step: create the new key, deploy it to the secret manager, restart the process,
  confirm a read succeeds, then revoke the old key. A rotation that revokes first is an outage.
- Nothing about rotation may require a code change: the credential is a reference, resolved at run
  time.

## Evidence that would close A18

None of this exists yet. Each item names what it proves, because a checklist that can be satisfied by
a screenshot of a settings page is not evidence.

| Evidence | Proves |
| --- | --- |
| The Site's identity and Frappe version | which Site was tested, and against which version the extension was written |
| The integration user's roles, and the effective DocType permissions for the seven agency DocTypes | the credential cannot submit, cancel, or touch another DocType |
| The User Permission on `Company`, the configured `finance_platform_staging_agency_company`, and a read showing another Company's document is invisible | both the site configuration and Frappe's effective User Permission restrict Company scope |
| A complete read with MariaDB, session `REPEATABLE READ`, autocommit off, active request transaction and InnoDB evidence | the endpoint's existing database prerequisites are satisfied on the tested Site |
| A captured execution trace showing one `frappe.get_list()` call with `start=0`, `page_length=501`, and no further page/count query | one bounded Frappe permission evaluation produced the complete visible result |
| A 500-row result accepted and a 501-row result refused by the real endpoint | the fixed 500-row acceptance boundary and immediate overflow refusal work on the Site |
| A read with and without applicable role/User Permissions, ownership restrictions and document shares | Frappe's actual list permission behavior is retained by the one `get_list()` call |
| Permission-query hooks for the tested DocTypes, including their returned conditions and any external/cache dependencies | the real hooks used by the Site are safe for one bounded invocation; no Redis snapshot is claimed |
| Missing/duplicate identities, missing requested fields, a foreign Company and malformed list output | the endpoint refuses every incomplete or misattributed result |
| A foreign-Company update attempt refused by the Site, with the Site's own error | the Site enforces Company isolation, not only the platform |
| A Company-reassignment attempt refused by the Site | a document cannot be moved between Companies |
| A two-transaction update test where transaction B commits an unrelated field change before transaction A obtains the lock | the locked document is loaded after the wait and the unrelated committed value is preserved |
| A write-permission refusal exercised against the locked document by the actual Site user | document-level permissions are applied to the same locked document instance |
| A failed post-save Company verification with the request transaction rolled back | no partial or invalid update is committed |
| A non-InnoDB DocType table refused by the conditional update | its row lock is not assumed to exist |
| A conditional update refused when autocommit is enabled or no request transaction is active | the row lock remains held until the POST request commits/rolls back |
| A submit attempt refused by the Site | the credential has no submit path anywhere |
| The network policy, shown from outside the allowlist | the API is not public |
| A rotation performed end to end | the credential can be replaced without an outage or a code change |

The staging kit (`python -m finance_platform.staging verify --gate A18`) checks what can be checked
from the platform's side: the user's roles, the Company isolation the extension reports, and the
extension's version. It reports `BLOCKED` when there is no Site, and it cannot produce any of the
evidence above on its own.
