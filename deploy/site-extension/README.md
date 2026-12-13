# Staging Site extension

`finance_platform_staging` is a Frappe app for `>=15.0.0,<17.0.0` exposing the narrow, fully qualified
API contract used by the staging deployment kit and the Agency Site. The declared range is
verified against the installed Frappe at `bench get-app` time through
`[tool.bench.frappe-dependencies]` in `pyproject.toml`, and the framework surface the app uses was
read at the pinned `frappe@314dec450f` (16.65.0) and at the Frappe 15 line this app also supports.

Two deployments install this one app:

- The existing Frappe 15 staging deployment, installed manually by an operator:

```bash
bench --site staging.example.test get-app /path/to/finance_platform_staging
bench --site staging.example.test install-app finance_platform_staging
bench --site staging.example.test migrate
```

- The Frappe 16 Agency Site, where the app is a locked, checksum-verified component installed by
  `deploy/agency-site/provision.sh` from the lock entry in `deploy/agency-site/apps.lock.json`. See
  that directory's README for the Agency provisioning and validation contract; the app is never
  installed on a customer Site.

A Site API request cannot put Python on a Bench. There is no `install` or `remove` endpoint.

## Frappe app metadata

Frappe 15's and Frappe 16's `frappe.utils.change_log.get_versions()` both read `app_title` and
`app_description` from the
hooks. Both versions obtain the application version from `finance_platform_staging.__version__`
via `frappe.get_attr(app + ".__version__")`. All three values are non-empty. The `version` method is
the sole method that needs no deployment authority, so preflight can discover the installed package
before administrative authority is exercised. `hooks.py` imports `app_version` from that single authoritative `__version__`, and
`pyproject.toml` declares a dynamic version derived from the same attribute.

## Site-side security configuration

The app requires two independent lists in the Site configuration:

```json
{
  "finance_platform_staging_agency_company": "Agency Legal Company",
  "finance_platform_staging_deployment_users": [
    "staging-deployer@example.test"
  ],
  "finance_platform_staging_integration_users": [
    "finplat-agency@staging.example.test",
    "finplat-customer@staging.example.test"
  ]
}
```

The API caller must be a member of the deployment-principal list. The target usernames must exactly equal
the separately configured integration-account list. These lists must be disjoint. A deployment principal
is not automatically allowed to administer arbitrary ordinary users. Requests cannot extend the
allowlist; unknown targets and protected identities (`Administrator`, `Guest`, and `frappe`) are
refused.

Every administrative read and mutation method requires an authenticated Desk user through the
framework's own `frappe.permissions.is_system_user()` - present in both the Frappe 15 and the Frappe 16
sources this app declares - and then requires the Site-side deployment authority, so the configured
principal is an enabled Desk/System User by construction. It does not need the generic `System Manager` role because the extension's narrowly scoped write
path is guarded by the independent deployment-principal and integration-target lists. The
`version` method is the sole exception and is readable only by an authenticated non-Guest caller, so
preflight can discover the installed package before administrative authority is exercised.

The small set of writes uses `ignore_permissions=True` only after the authenticated deployment principal
and exact Site-side target allowlist are verified. It writes only the target User's roles and Company
User Permission rows using fixed field names and values. The endpoint accepts no arbitrary DocType,
document body, field list or shell command, and cannot be used to administer unregistered users.

The caller-side contract in `src/finance_platform/staging/config.py` defines each method's fully
qualified name, arguments, response shape, authorization and mutating/read-only classification.
Configuration loading rejects stale or incomplete method lists. Preflight uses only the methods marked
read-only; the deployment path alone invokes `apply_permissions` and `restore_state`. Contract tests
compare every extension function signature against that shared declaration.

The extension's assignable role ceiling is `ASSIGNABLE_ROLES`, shared with the staging
configuration and contract-tested for exact equality. Roles outside it, including `System Manager` and
`Administrator`, are refused. Before any mutation, the extension also checks every target's current role
set and refuses the whole operation when a baseline contains an unassignable role, so deployment never
captures a role snapshot that this same restricted endpoint cannot later restore.

## Exact method contract

Callers must use these fully qualified method names and arguments:

| Method | Arguments | Response / behavior |
| --- | --- | --- |
| `finance_platform_staging.api.version` | none | `{app, version}`. |
| `finance_platform_staging.api.user_roles` | `user` | Role-name list for one allowlisted integration user. |
| `finance_platform_staging.api.company_permissions` | `users` | Exact user map to full Company User Permission rows. |
| `finance_platform_staging.api.isolation` | `users` | Strict per-user comparison of expected and actual permission rows. |
| `finance_platform_staging.api.user_state` | `users` | Exact user map to `{roles, company_permissions}`. |
| `finance_platform_staging.api.non_company_permissions` | `users` | Complete, identity-preserving non-Company User Permission rows for the exact allowlisted targets. |
| `finance_platform_staging.api.mariadb_runtime` | none | Fixed MariaDB version, session isolation, locking-table engines and selected User Permission BTREE index metadata. Refuses non-MariaDB Sites. |
| `finance_platform_staging.api.apply_permissions` | `users` | Converges roles and Company User Permission rows. |
| `finance_platform_staging.company_update.conditional_update` | `doctype`, `name`, `values`, `company` | POST-only, lock-first update of one allowlisted Company-scoped document; checks permission against the locked document and verifies Company with a locking current read. |
| `finance_platform_staging.agency_reads.complete_read` | `doctype`, `filters`, `fields`, `company` | POST-only; exactly one permission-aware `frappe.get_list()` call with `start=0` and `page_length=501`; returns 0–500 visible rows or refuses overflow. |
| `finance_platform_staging.customer_origin.claim_origin` | `customer`, `deal` | POST-only, lock-first conditional assignment of one field (`Customer.crm_deal`); callable only by a Site-side integration-account allowlist member; verifies the named Deal exists and is readable by the caller's own CRM permission; checks write permission against the locked document, writes only when the locked row holds no origin, verifies the persisted value with a locking current read and answers with it. Changes nothing else, ever. |
| `finance_platform_staging.api.restore_state` | `state`, `expected_current` | POST-only compare-and-swap restore; returns `{restored}` or HTTP 409 without mutation. |

The `users` value is a JSON list of structured objects with `user`, `roles` and `companies`. Every
method that accepts target users verifies the requested set against the Site-side allowlist. The restore
method independently validates that its snapshot covers exactly that same target set.

The `finance_platform_staging_agency_company` setting is a separate Site-side authority for
Company-scoped agency operations. It must be one non-empty Company name and must match the agency's
transport binding. The complete-read endpoint refuses when the setting is missing or differs; it does
not trust a Company supplied only by the client.

## Agency complete reads and conditional updates

The agency's completeness-required pre-reads use only
`finance_platform_staging.agency_reads.complete_read`. This endpoint accepts the fixed agency DocType
allowlist and bounded equality/like filters and fields validated against Frappe metadata. It uses
`frappe.get_list()`, not `frappe.get_all()`, so document permissions, User Permissions, shares and
permission-query hooks remain active. It returns at most 500 rows in `name asc` order or refuses. It
does not expose arbitrary RPC, arbitrary SQL or caller-controlled ordering.

The complete-read endpoint proves its existing prerequisites on the active request connection
before reading document rows: MariaDB, session `REPEATABLE READ`, autocommit disabled, an active
Frappe request transaction, and InnoDB for the DocType and permission tables. It then calls
`frappe.get_list()` exactly once with deterministic `name asc` ordering, `start=0` and
`page_length=501`. The accepted maximum is fixed at 500; a returned 501st row causes immediate
refusal. There is no OFFSET loop, second page, COUNT, or separate overflow query.

Frappe's normal `DatabaseQuery.execute()` path checks read permission, builds role/User Permission,
sharing and permission-query conditions, applies field-level read permissions, and executes the list
query. One call prevents page-to-page re-evaluation of those effective conditions. It does not snapshot
Redis caches or arbitrary permission-hook state inside MariaDB; the conditions are those Frappe evaluates
during that single call. If field-level permissions remove a requested field, the endpoint refuses the
incomplete row rather than bypassing the restriction. Malformed prerequisites, foreign Company rows,
duplicate/missing identities, missing requested fields and visible result 501 or greater refuse the
entire call.

The conditional-update endpoint uses Frappe's supported
`frappe.get_doc(doctype, name, for_update=True)` locking load - a keyword Frappe 15 and Frappe 16
both pass through to the parent row and child-table reads as a real `SELECT ... FOR UPDATE` on
MariaDB. It checks Company and document-level
write permission against that same locked object, applies only the existing field allowlist, calls
normal `save()`, then verifies Company with a `SELECT ... FOR UPDATE` current read. It does not load
the save object before the lock, bypass permissions, reload through an ordinary consistent read, or
commit manually. Both endpoints rely on the Frappe POST request lifecycle to commit on success and roll
back on an uncaught failure.

The origin-claim endpoint exists because a pre-read followed by a plain REST PUT is not atomic: two
provisioning requests for one legal identity would both read an empty `Customer.crm_deal` and each
overwrite the other's originating Deal. `finance_platform_staging.customer_origin.claim_origin`
applies the same locking discipline as the conditional update to that one field, with the extension's
own site-side authority model in front of it: the caller must be one of the Site's configured
integration accounts (`finance_platform_staging_integration_users`, the same allowlist the
administrative methods use), so a user that merely happens to hold generic Customer write access
cannot use the endpoint as a general-purpose Customer mutation mechanism; the framework's document
permissions are still checked afterwards, against the locked document. The named Deal is verified,
not trusted: it must exist as a CRM Deal (`frappe.db.exists`, a boolean the database answers) and the
caller must hold the framework's own read permission for that Deal, so an origin never points at a
nonexistent Deal and the verification never bypasses the CRM permission boundary. The endpoint then
takes a row lock on the named Customer with `frappe.get_doc("Customer", customer, for_update=True)`,
requires the `crm_deal` field to exist in the DocType's metadata, checks write permission against the locked
document, and then writes the requested Deal **only when the locked row holds no origin**. An
existing origin is returned and never replaced, whoever asks and whatever two concurrent requests
send. The answer reports the persisted value and whether this request's Deal was the one written, so
the platform's client adopts the winner of a concurrent race instead of failing or overwriting. A
Customer that does not exist is a `DoesNotExistError` document refusal, distinct from the unknown-
method 404 of a Site without the extension; a nonexistent Deal is refused the same way. In both
cases the platform's client refuses the assignment outright rather than falling back to a read-then-PUT.

These are code-level requirements and fail-closed checks, not a claim that a real Site has passed them.
The complete-read, conditional-update and origin-claim methods must be exercised on a real
Frappe 15 / MariaDB InnoDB staging Site - or, for the Agency endpoints, on the disposable Frappe
16 Agency Site through the acceptance path in `deploy/agency-site/README.md` - before Gate A18 can close.

## Company User Permissions

The extension manages only User Permission rows with `allow="Company"`. Unrelated User Permission rows
are left untouched. The authenticated `non_company_permissions` read returns the complete fixed permission
fields for the exact Site-side integration allowlist so a live test can compare row identities and values
before apply, after apply and after restore. It accepts no DocType or field selection from the caller.

The converged row contract is:

- `user`: the allowlisted integration account.
- `allow`: `Company`.
- `for_value`: one of the configured Company names.
- `apply_to_all_doctypes`: `1`.
- `applicable_for`: blank, so the restriction is global.
- `is_default`: `0`.
- `hide_descendants`: `1`, so nested-set descendants are not implicitly added.

In Frappe, a non-empty `applicable_for` scopes a User Permission to the named DocType; such a row does
not prove global Company isolation. The User Permission loader expands descendants for nested-set
DocTypes when `hide_descendants` is false. Default rows also participate in default-document selection.
The API and the kit therefore compare these behavior fields, not only the Company value.

There must be exactly one canonical Company row per expected Company. Missing, unexpected, duplicate,
DocType-specific, default or descendant-visible rows make isolation false.

## Snapshot and rollback behavior

The deployment journal stores snapshot schema version `2`. Each target captures its exact role set and
the complete Company permission rows, including:

`name`, `user`, `allow`, `for_value`, `apply_to_all_doctypes`, `applicable_for`,
`is_default` and `hide_descendants`.

The journal also records the complete post-change read-back and a per-user diff of permission rows
created, removed or changed, including before/after values for changed row identities. The apply response
must match the independent read-back before deployment is confirmed.

Rollback is compare-and-swap, not unconditional snapshot replay. The caller supplies the original
captured `state` separately from `expected_current`, which must be the exact post-deployment `user_state`
read-back in the confirmed journal. Both maps must cover the exact Site allowlist and contain complete,
version-2-compatible role/permission records.

Inside one Frappe request transaction, the extension locks all target state, reads current roles and
Company permission records using locking reads, and compares exact identities and values against
`expected_current`. If any user differs, the endpoint raises HTTP 409 with a conflict description and
performs no User or User Permission mutation. It does not continue with other targets after one conflict.
The client preserves and reports the conflict; an operator must inspect and reconcile the Site.

Database locking is deliberately bounded to verified configurations:
- MariaDB: Frappe v15 supports MariaDB 10.6.6 and later. MariaDB 11.1.1 introduced
  `transaction_isolation` to replace the legacy `tx_isolation` session variable. One shared helper is
  used by both `mariadb_runtime` and `restore_state`: it probes the current variable first and probes
  the legacy name only when the current-name `SHOW SESSION VARIABLES LIKE` result is empty. SQL
  execution errors are not treated as absence and never trigger fallback. Missing, ambiguous,
  malformed, empty or unsupported values fail closed. The normalized session isolation must be
  `REPEATABLE READ`. The tables `tabUser`, `tabHas Role` and `tabUser Permission` must use InnoDB.
  Before locking reads, the endpoint inspects the active database's `information_schema.STATISTICS`
  metadata and deterministically selects a valid BTREE index whose leading column is `user`. It
  validates the index identifier before using it in `FORCE INDEX`; no suitable, malformed or
  ambiguous metadata causes fail-closed refusal before mutation. No fixed index name is assumed. The
  endpoint then locks parent User rows, uses locking reads for Has Role rows, and performs
  `FOR UPDATE` current/next-key reads on the discovered User Permission `user` range.
- PostgreSQL: the session must be `READ COMMITTED`; the endpoint takes
  `SHARE ROW EXCLUSIVE` locks on User, Has Role and User Permission before reading current state.

The locks remain held until Frappe commits the successful request. Other database engines, table
engines or isolation levels are refused before mutation. This is the implemented concurrency boundary;
it has not yet been verified against a real live Site in this PR.

On success, the extension restores roles and exact Company permission row names/attributes, then returns
the resulting state for an independent client read-back. If the actual state is already identical to
the desired original snapshot, it is a no-op. An attempted/failed/uncertain deployment without a
confirmed post-deployment read-back cannot be blindly restored: the caller first reconciles the Site and
only accepts a no-op when the original state is already present. A v1 or incomplete snapshot is rejected
rather than guessed. Non-Company User Permission rows are not changed.

## Deliberate limits

- The extension creates and submits no financial document.
- It does not implement durable approvals or atomic posting claims. C10 and C11 remain `BLOCKED` until
  the platform exposes authoritative durable approval state and an exact posting claim.
- C12 requires an actual submitted voucher and a non-empty, complete, stable GL Entry set. Zero GL rows
  are never success evidence.
- Unit tests use doubles for response validation and refusal behavior. Only the live integration tests
  against an installed Frappe 15 staging Site - or, for the Agency endpoints, the self-hosted Frappe
  16 Agency race test described in `deploy/agency-site/README.md` - can establish actual app/API
  compatibility. Skipped tests are not
  live verification.

The extension defines no custom DocType, fixture or scheduler. Its explicit methods write only normal User
and User Permission records when the authorized deployment call is made.

## Live acceptance tests

The authenticated, read-only `mariadb_runtime` method returns only the MariaDB server version, current
session isolation, the engines of `tabUser`, `tabHas Role` and `tabUser Permission`, and the chosen
User Permission BTREE index name/type/ordered columns. It calls the same index metadata validator and
deterministic selector as `restore_state`. This diagnostic is not proof that the locking SQL executed;
the real `restore_state` path must also complete successfully.

The authenticated `non_company_permissions` method returns all fixed permission fields and row identities
for the exact integration-account allowlist. It accepts no arbitrary DocType, field list or SQL. Live
tests compare these records before apply, after apply, and after restore. Preservation is not claimed when
the disposable Site has no non-Company rows for the configured integration accounts.

Mutating live tests include the direct CAS round-trip, two independently authenticated concurrent restore
requests synchronized at a start barrier, and the actual client-side `deploy.rollback` implementation
using a confirmed journal and a separate Site read-back. Each test keeps an explicit list of states it
has actually produced or submitted as valid concurrent targets. Cleanup restores only when the full
current Company state exactly matches the original state or one of those known test outcomes, and a
separate read confirms all non-Company User Permission rows still match their captured baseline. Unknown
Company drift, unrelated permission drift, malformed/failed reads or a CAS conflict refuse cleanup and
require manual reconciliation. A cleanup restore is accepted only after validating its response and
independently reading back both permission domains.

Every mutating test requires both:

- `FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1`
- `FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1`

The second value is an explicit operator attestation that the configured Site is isolated and disposable,
the extension version is correct, the deployment credential is authorized, and the configured integration
accounts are dedicated test accounts. It must never be set merely because the hostname looks like staging
or because authentication succeeded. Normal pull-request CI does not receive these Site credentials or
enable the mutating tests.
