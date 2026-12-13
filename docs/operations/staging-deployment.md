# Staging deployment

`python -m finance_platform.staging` verifies and converges a Frappe 15 staging Site. It does not install
Python packages onto a Bench, create a financial posting, or substitute local fixtures for Site evidence.

This is the existing **Frappe 15 staging** verification kit, not the Agency Site version definition. The Agency Site runs the separately pinned Frappe 16 stack in [deploy/agency-site/apps.lock.json](../../deploy/agency-site/apps.lock.json). Customer Sites remain independently versioned; the customer extension continues to declare its own supported Frappe/ERPNext range in [site_extension/pyproject.toml](../../site_extension/pyproject.toml).

This repository currently has no configured live Frappe Site. A CI pass or a unit test against a test
double is not proof that the extension is installed or that a real Site satisfies a gate.

## Gate and evidence semantics

| Status | Meaning |
| --- | --- |
| `CLOSED` | The required checks passed through the authenticated live HTTPS Site transport after Site identity, Frappe major and extension version were verified. |
| `OPEN` | The live Site answered and one or more required checks failed. |
| `BLOCKED` | The Site evidence or an essential prerequisite could not be obtained. |
| `IMPLEMENTED_NOT_VERIFIED` | The gate is not a Site capability this kit verifies. |

The only accepted production origin is the concrete `HttpSiteOperator` using its normal authenticated
transport, after it successfully probes the configured Site URL and reports the pinned Frappe major and
extension version. The pinned Frappe 15 `frappe.utils.change_log.get_versions()` endpoint calls
`validate_desk_user()`, so the Site credential must belong to an enabled Desk/System User, not merely a
Website User or an anonymous session. Injected HTTP clients, subclasses, FakeSite, fixtures and canned responses are
test-double sources. They can exercise validation and convergence code, but every Site-dependent gate
they run remains `BLOCKED`. They cannot produce a production-origin `CLOSED` result.

Evidence origin is derived from that successful probe. The CLI does not infer it from whether an operator
object exists and callers cannot pass an `origin="site"` flag. A report that contains a `CLOSED` result
but lacks matching authenticated Site provenance is rejected.

## Commands

```bash
python -m finance_platform.staging preflight        [--config PATH] [--offline]
python -m finance_platform.staging deploy           [--config PATH] [--dry-run] [--journal PATH]
python -m finance_platform.staging verify           [--config PATH] [--gate all|A18|C10|C11|C12]
python -m finance_platform.staging collect-evidence [--config PATH] [--out DIR] [--gate ...]
python -m finance_platform.staging rollback         [--config PATH] [--journal PATH] [--dry-run]
```

`--offline` does not contact a Site. Site-dependent gates remain `BLOCKED`.

| Exit code | Meaning |
| --- | --- |
| `0` | The requested command completed and, for verification, every requested gate closed. |
| `1` | A Site was unavailable, a prerequisite was missing, deployment/rollback was refused, or a gate remained outstanding. |
| `2` | Configuration or command input was invalid. |

### preflight

Preflight only reads. It checks the configuration and credentials, Site identity and Frappe major, installed
extension version, Companies and integration users, exact configured roles, exact Company permission state,
and the read-only extension method contracts. It sends the structured user objects expected by the
extension, never a list of bare usernames. It does not call `apply_permissions` or `restore_state`.

### deploy

The app is installed by a Bench operator, not by an API call. If it is absent or its version differs from the
pinned version, deployment stops and prints the operator commands:

```bash
bench --site staging.example.test get-app /path/to/finance_platform_staging
bench --site staging.example.test install-app finance_platform_staging
bench --site staging.example.test migrate
```

Before changing permissions, deployment captures each target account's roles and complete Company
User Permission records. It journals intent before the mutation, then reads the roles and complete
permission state back from the Site. A successful HTTP response is not confirmation. A mismatch is
`FAILED`; a failed read-back after a mutation is `UNCERTAIN`, because the change may have happened but
cannot be established.

### Gate profiles

| Gate | What is checked | Current prerequisite/status |
| --- | --- | --- |
| `A18` | Exact roles, no unexpected privileged roles, exact global Company permission rows, and consistent `user_roles`, `company_permissions`, `isolation` and `user_state` responses for every integration account. | Can close only against the authenticated live Site. |
| `C10` | Durable single-use approval claim, refusal of replay and one winner for concurrent claims. | `BLOCKED`: the required durable approval/posting claim path is not implemented by this kit. |
| `C11` | The posted ledger matches the financial effect in the exact approved snapshot bound to the approval identity and posting operation. | `BLOCKED`: no authoritative durable ApprovalStore is available to read and bind. |
| `C12` | Configured voucher exists in the configured DocType, belongs to the configured Company, is Submitted, and has a non-empty, complete, stable, Company- and voucher-attributed GL Entry set; debit/credit precision is re-derived from the Site. | Can close only against the authenticated live Site, with a configured voucher and non-empty GL evidence. |

A C12 posting block contains only the voucher identity and Site attributes:

```json
"posting": {
  "company": "Example Company",
  "currency": "EGP",
  "voucher_type": "Sales Invoice",
  "voucher_no": "SINV-2026-0001"
}
```

C12 reads the voucher through the configured DocType and checks its exact name, Company and Submitted
(`docstatus=1`) state. It then obtains the GL count, requires at least one row, pages the whole result
within the configured 500-row maximum, checks each row's voucher type/number/Company, probes one row past
the reported count, and obtains the count again. A zero count, missing page, duplicate row identity,
additional row, oversized set, changing count, malformed response or wrong attribution cannot be
completeness evidence.

The page size is 100 and the maximum verifiable set is 500 rows. The kit refuses an oversized set; it does
not silently truncate it or call it complete.

### C11 approval provenance

C11 never treats a local JSON file as an approved snapshot. A file being present, parseable, or containing
valid accounting lines does not prove that the content was approved, that the payload hash matches, or
that the approval belongs to the customer, Company, voucher and posting claim being examined.

The domain approval implementation currently has an `InMemoryApprovalStore` with `durable=False`.
No production durable store can be read by this staging verifier. C11 therefore stays `BLOCKED` until a
durable authoritative record and a verifiable binding among approval identity, decision, payload hash,
customer/process/Site/Company context and exact voucher/posting claim exist. This PR does not invent a
second approval service or a speculative database.

`C10` has the same durable claim prerequisite and remains `BLOCKED`.

### collect-evidence

The command writes one JSON report per gate and a `summary.md`, including the exact gate status, checks,
prerequisites and provenance. The report origin is one of:

- `site`: authenticated live HTTP transport passed Site URL, Frappe major and extension-version checks.
- `test-double`: a test object or injected transport answered, but it is not Site evidence.
- `no-site`: no operator answered.

A test-double or offline report cannot claim a Site-origin gate result. A skipped live test is not a pass.

## Extension endpoint contract

All staging callers use the fully qualified `finance_platform_staging.api` methods. The arguments are:

The single caller-side contract is `EXTENSION_API_CONTRACT` in
`src/finance_platform/staging/config.py`. It records every fully qualified method, argument list,
response shape, authorization requirement, and whether the method mutates. Configuration loading rejects
missing, duplicate or stale endpoint names; preflight derives its read-only methods from that contract,
and deployment/verification build method names through the same helper. Contract tests compare the live
extension function signatures with the declared argument lists.

| Method | Arguments | Response | Authorization | Behavior |
| --- | --- | --- | --- | --- |
| `version` | none | `{app, version}` | Authenticated non-Guest user | Read-only |
| `user_roles` | `user` | Role-name list | Deployment principal; target allowlisted | Read-only |
| `company_permissions` | `users` | Exact user map of full Company permission rows | Deployment principal; exact integration target set | Read-only |
| `isolation` | `users` | `{isolated, per_user}` with full comparison details | Deployment principal; exact integration target set | Read-only |
| `user_state` | `users` | Exact user map of `{roles, company_permissions}` | Deployment principal; exact integration target set | Read-only |
| `non_company_permissions` | `users` | Complete non-Company User Permission rows for the exact integration allowlist | Deployment principal; exact integration target set | Read-only |
| `mariadb_runtime` | none | MariaDB server version, session isolation, required table engines and selected User Permission index metadata | Deployment principal | Read-only; MariaDB only |
| `apply_permissions` | `users` | `{applied, state}` | Deployment principal; exact integration target set | Mutating |
| `restore_state` | `state, expected_current` | `{restored}` or HTTP 409 conflict | Deployment principal; exact integration target set | Mutating, POST only |

The `users` argument is a JSON list of objects:

```json
[
  {
    "user": "integration@example.test",
    "roles": ["Accounts User"],
    "companies": ["Example Company"]
  }
]
```

The Site method accepts only the exact target set registered independently in Site configuration. It
rejects missing, additional or unknown targets, protected identities, roles outside the extension's
assignable-role allowlist, and Companies that do not exist. The staging configuration uses the same
`ASSIGNABLE_ROLES` set as the extension, and contract tests compare both sets. Before the first mutation,
the extension also checks every target's baseline roles: if any current role is outside that allowlist,
deployment is refused without changing any target. This ensures the captured role snapshot remains
restorable through the same restricted API. The caller's authority does not turn it into a general-purpose
user-administration endpoint.

## Site-side principals and target allowlist

Configure these two independent Site configuration values (for example in the site's `site_config.json`):

```json
{
  "finance_platform_staging_deployment_users": [
    "staging-deployer@example.test"
  ],
  "finance_platform_staging_integration_users": [
    "finplat-agency@staging.example.test",
    "finplat-customer@staging.example.test"
  ]
}
```

The authenticated caller must pass Frappe 15's `validate_desk_user()` check and be in the
deployment-principal list. Every target must belong to the integration-account list, and the lists must
be disjoint. The API cannot expand either list through a request. The deployment principal is therefore
an enabled Desk/System User, but does not need the generic `System Manager` role: the extension's narrow
write path is separately guarded by the two Site-side lists.

The extension's explicit writes bypass Frappe DocType permission checks only after the caller is
authenticated as a configured deployment principal and the requested target set matches the independent
Site allowlist. The permitted mutations are hard-coded: replace the target User's role child table, and
create/update/delete only that target's Company User Permission rows with fixed fields. The API accepts no
generic DocType, field, document or operation parameter. This is not a reusable endpoint for administering
arbitrary Site users. `Administrator`, `Guest` and the protected framework identity are refused as targets. The
configured integration usernames must exactly match the `users` in the staging JSON.

## Frappe 15 Company permission semantics

Frappe 15 User Permission rows carry `user`, `allow`, `for_value`,
`apply_to_all_doctypes`, `applicable_for`, `is_default` and `hide_descendants`.

For this kit, a valid isolation row must be:

- `allow="Company"` and `for_value` equal to one expected Company.
- `apply_to_all_doctypes=1` and blank `applicable_for`, so the Company restriction applies globally rather
  than only to a selected DocType.
- `is_default=0`, so the row is not a default Company selection.
- `hide_descendants=1`, so nested-set descendants are not expanded from the permitted Company.

A Company row with a non-empty `applicable_for` is scoped to the applicable DocType in Frappe's permission
queries; its existence is not proof of global Company isolation. When `hide_descendants` is false, Frappe
15's User Permission loader expands descendants for nested-set DocTypes. Default rows also participate
in the framework's default-document selection behavior. The verifier therefore checks all of these
fields, not just the Company name.

There must be exactly one canonical row for every configured Company and no unexpected Company rows.
Missing, additional, duplicate, scoped, default or descendant-visible rows fail isolation. Non-Company
User Permission records are outside this convergence contract and are not silently deleted.

## Journal and exact rollback

Journal snapshots use schema version `2`. For every integration account they preserve the exact role set
and each Company permission's identity and access-relevant fields:
`name`, `user`, `allow`, `for_value`, `apply_to_all_doctypes`, `applicable_for`,
`is_default`, and `hide_descendants`.

Each journal entry also stores the complete post-mutation `user_state` read-back and a per-user
permission diff. The diff identifies Company permission rows `created`, `removed` and `changed` by
their original row names, includes before/after values for changed rows, and records before/after role
sets. The apply response is compared with this independent read-back before an entry can be confirmed.

Rollback is a compare-and-swap operation. The caller sends two separate complete state maps:
the original captured `state` to restore, and `expected_current` taken verbatim from the last confirmed
post-deployment journal `readback`. The Site does not derive the expected current state from the original
snapshot or from the intended deployment request.

The extension validates both maps, then compares every target's exact roles and complete Company User
Permission rows (identity and all behavior fields) before making the first mutation. A missing, extra,
malformed, renamed, or changed row, or a changed role set, raises HTTP 409 with the affected user and
difference. No target is changed if any user conflicts. The caller surfaces that conflict as a failed
rollback and leaves the journal intact for operator reconciliation. The CLI prints expected
`SiteUnavailable` and `ProvisioningRequired` rollback refusals to standard error, preserves the actual
Site conflict detail, and exits with code `1` without reporting success or printing a traceback.
The journal remains available for inspection and reconciliation. A non-conflict Site failure does not
by itself prove that a mutation did not occur; the operator must use the reported state and journal to
reconcile before retrying.

The compare and restore run inside one Frappe request transaction. Frappe v15 supports MariaDB
10.6.6 and later. MariaDB 11.1.1 introduced the session variable `transaction_isolation` and replaced
the older `tx_isolation` name. The extension uses one shared read-only discovery helper for both
`mariadb_runtime` and the locking path: it prefers `SHOW SESSION VARIABLES LIKE
'transaction_isolation'` and probes `tx_isolation` only when the current name returns no rows.
A SQL execution error, malformed/ambiguous response, missing value, or unsupported isolation is a
fail-closed refusal; an unexpected query error is never hidden by fallback. Values are normalized
before comparison, and the MariaDB locking path still requires exactly `REPEATABLE READ`.

For MariaDB, `tabUser`, `tabHas Role` and `tabUser Permission` must use InnoDB. Before locking reads,
the endpoint inspects `information_schema.statistics` in the active database and verifies the table,
schema, index name, index type and indexed-column order. It selects a usable BTREE index whose leading
column is `user` deterministically, validates the identifier before quoting it in `FORCE INDEX`, and
uses that index for the `FOR UPDATE` next-key range read. The implementation does not assume a fixed
index name such as `user` or `user_index`; missing, malformed, ambiguous or unsuitable metadata causes
rollback to be refused before mutation. For PostgreSQL, it requires `READ COMMITTED` and takes
`SHARE ROW EXCLUSIVE` locks on all three tables before the current-state reads; that locking path
remains distinct and unchanged. These locks remain held through the Site request's commit. Other
database engines, storage engines, or isolation levels are refused before mutation. This is the
implemented conflict-safety boundary; no live Site test has yet verified it.

After a successful restore, the endpoint returns its restored state and the caller obtains a separate
`user_state` read-back and compares it with the original snapshot. If the Site is already at the original
state, the endpoint performs no destructive rewrite.

An `ATTEMPTED`, `FAILED`, or `UNCERTAIN` journal without a confirmed post-deployment read-back cannot
trigger automatic restoration. The caller reconciles current Site state first: it reports a no-op only
when the original state is already present; otherwise it refuses and requires manual inspection. It never
invents an expected post-deployment state.

Frappe 15's `Document.insert(set_name=...)` preserves each original User Permission `name` during
restoration. Older snapshots that lack the full state or version marker are rejected. Non-Company User
Permission rows are not changed. Journal writes remain atomic.

## Secrets

No key, password or token belongs in configuration, Git, evidence, a journal or a message. Configuration
values are secret references only:

| Reference | Source |
| --- | --- |
| `env:NAME` | Process environment. |
| `openbao:secret/path#field` | OpenBao KV, read through the platform's existing client. |

An OpenBao reference must name its field. The client uses `OPENBAO_ADDR`, `OPENBAO_TOKEN` and optionally
`OPENBAO_KV_MOUNT`.

The deployment authority API key/secret is the only credential used to mutate Site state. Each
`users[].secret_ref` is an integration user's credential reference; it is not promoted to deployment
authority.

## App metadata and installation

Frappe 15's `frappe.utils.change_log.get_versions()` reads `app_title` and
`app_description` from app hooks and reads the app version from
`finance_platform_staging.__version__`. These hook values must be non-empty. The package version in
`pyproject.toml` is dynamic and is derived from that same `__version__`; there is one authoritative
version value.

The extension defines no custom DocType, schema migration, fixture, scheduler or financial posting. It
does create/update normal Frappe User and User Permission records when its explicit deployment methods are
called. It cannot install itself.

## Tests and live prerequisites

| Layer | What it proves |
| --- | --- |
| Unit/staging | Validation, response schemas, permission contract, journal round-trip, gate refusal and domain calculations against test doubles. These are not Site attestations. |
| CLI | Offline exit codes and evidence-source labelling. |
| Live integration | Actual installed Frappe 15 app metadata, authenticated endpoint access, User Permission state, voucher/GL count and pages, both precision fields. These tests require a real Site and skip otherwise. |

Live tests require `FINPLAT_FRAPPE_SITE_URL`, `FINPLAT_FRAPPE_API_KEY` and
`FINPLAT_FRAPPE_API_SECRET`. The read-only `mariadb_runtime` endpoint reports the fixed MariaDB
metadata used by the CAS path; its result is diagnostic evidence only and does not prove the locking
queries executed. The `non_company_permissions` endpoint reads only complete non-Company User Permission
rows for the exact configured integration allowlist, without accepting arbitrary DocTypes or fields. Optional tests also require `FINPLAT_FRAPPE_COMPANY`,
`FINPLAT_FRAPPE_CURRENCY`, `FINPLAT_FRAPPE_VOUCHER_TYPE`, `FINPLAT_FRAPPE_VOUCHER`,
`FINPLAT_STAGING_USERS`, `FINPLAT_FRAPPE_UNREGISTERED_USER`, and the optional unauthorized-principal
API credentials.

The real `apply_permissions` / `restore_state`, concurrent CAS and client rollback tests are additionally
opt-in through both `FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1` and
`FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1`. The second variable is an explicit operator attestation,
not an inference from the hostname or successful authentication. Set it only after confirming that the
Site is isolated and disposable, the extension version is correct, the deployment principal is authorized,
and all target accounts are dedicated integration users. Run them only against that disposable Site.

Before any cleanup write, each test records its exact original state, the apply result and independent
post-apply read-back, and any valid restore state actually returned and independently verified. The
concurrent test also records both complete target states submitted by its synchronized workers. Cleanup
then reads complete Company state and non-Company User Permission rows independently. It may restore only
when the current Company state exactly matches the original state or one of those explicitly recorded test
outcomes, and the non-Company rows still exactly match the original baseline. Unknown roles, Company row
identities/values, unrelated User Permission drift, incomplete responses or read failures cause cleanup
to refuse without sending `restore_state`. An allowed restore must return the original state and pass
independent Company and non-Company read-backs. CAS conflicts are reported as cleanup refusals, not
successful cleanup.

The concurrency test starts two independent authenticated HTTP requests behind a barrier using distinct
valid target maps and expects one winner and one HTTP 409 loser. The client rollback test invokes the real
`deploy.rollback` with a confirmed journal, verifies stale and attempted-journal refusal, then checks the
original state independently. A non-Company preservation test skips when the Site has no such rows, rather
than treating an empty set as demonstrated preservation. Skipped tests are not reported as passing.

## Current external prerequisites

- A real Frappe 15 staging Site with the app installed at the pinned version.
- Independent Site-side deployment-principal and integration-account allowlists.
- The deployment principal's restricted API credentials and the configured precision endpoint role.
- A real configured Company, submitted voucher and non-empty GL set for C12.
- A durable authoritative approval store and an atomic posting claim that C10/C11 can inspect. These
  remain outside this PR; C10 and C11 stay `BLOCKED`.


## Manual Live Frappe 15 / MariaDB Acceptance

The dedicated workflow is .github/workflows/staging-live-acceptance.yml. Its only trigger is
workflow_dispatch; it is not attached to push or pull_request, and the existing offline CI
workflow is unchanged. The workflow checks out the selected ref, verifies it equals github.sha,
and prints the full ref and commit. Live runs are serialized and are not cancelled mid-test.

**Default-branch prerequisite:** GitHub only accepts `workflow_dispatch` events when this
workflow file is present on the repository's default branch. PR #7 remains open and unmerged,
so this PR's copy is not manually dispatchable yet. Do not attempt a live run from this PR alone.
After the workflow definition has been added to the default branch through the repository's
normal release process, select `feat/staging-deployment-kit` (or the exact reviewed ref) in the
Run workflow branch selector. This platform requirement does not add any automatic trigger and
does not authorize merging this PR.

### GitHub Environment and secret names

Create the GitHub Actions Environment named staging-live-acceptance. Configure these
Environment secrets there:

| Environment secret | Required | Purpose |
| --- | --- | --- |
| FINPLAT_FRAPPE_SITE_URL | Yes | HTTPS root URL of the dedicated Site. |
| FINPLAT_FRAPPE_API_KEY | Yes | API key of the dedicated deployment principal. |
| FINPLAT_FRAPPE_API_SECRET | Yes | API secret of that same principal. |
| FINPLAT_STAGING_USERS | Yes | JSON list of exact target users, each with user, roles and companies. |
| FINPLAT_FRAPPE_COMPANY | Optional | Company evidence and precision context. |
| FINPLAT_FRAPPE_CURRENCY | Optional | Currency for the GL precision check. |
| FINPLAT_FRAPPE_VOUCHER | Optional | Existing submitted voucher for complete GL evidence. |
| FINPLAT_FRAPPE_VOUCHER_TYPE | Optional | Voucher DocType; defaults to Sales Invoice. |

The extension version is pinned to 0.4.0, not a dispatch override. Never put credentials in
FINPLAT_STAGING_USERS. The API credentials must authenticate an enabled Desk/System User in
the Site-side finance_platform_staging_deployment_users list. FINPLAT_STAGING_USERS must
exactly match finance_platform_staging_integration_users on the Site; the two lists must be
disjoint. Enable Environment protection and required reviewers where available. Keep these
secret names scoped to this Environment; do not configure duplicate names at repository or
organization scope. Missing secrets fail by variable name only; values are never printed,
serialized, included in evidence, or uploaded.

### Manual dispatch

1. Open Actions, select staging-live-acceptance, and choose Run workflow.
2. Select the exact branch/ref.
3. Select read-only or mutating.
4. For read-only, leave both confirmations as NOT_CONFIRMED.
5. For mutating, explicitly select CONFIRM_MUTATING_TESTS and CONFIRM_DISPOSABLE_SITE.
6. Review the checked-out full SHA, test statuses, skip reasons, evidence and cleanup outcomes.

The guard job runs before jobs with Environment secrets. It rejects absent/mismatched dispatch
confirmations. The read_only job does not define either mutation authorization variable. The
two existing negative-authorization probes call apply_permissions and/or restore_state, so
they are excluded from the strictly read-only suite and reported NOT RUN.

### Read-only evidence

These existing tests are mandatory and every skip is a failed acceptance result:

- test_the_site_is_frappe_15_and_reports_the_installed_extension: Frappe major 15 and installed
  extension 0.4.0.
- test_installed_extension_exposes_exact_authorized_user_state: exact integration-user
  allowlist, role sets, full Company User Permission rows and isolation result.
- test_live_mariadb_runtime_reports_the_facts_used_by_restore_state: MariaDB server version,
  active session isolation, InnoDB engines for tabUser, tabHas Role and tabUser Permission,
  and the selected BTREE index whose first column is user.
- test_live_non_company_user_permissions_are_readable_for_the_exact_allowlist: complete
  unrelated User Permission rows for those same integration users. An empty result is a skip,
  not evidence of preservation.

Company, GL precision and submitted voucher/GL Entry checks are selected when corresponding
Environment secrets exist. Missing optional configuration is reported NOT RUN and is not
treated as evidence or gate verification. When configured, skip/failure fails that check.
Voucher evidence requires a submitted voucher and a non-empty, complete, stable GL set
attributed to the exact Company and voucher.

### Mutating acceptance and disposable-Site prerequisites

The mutating job requires both affirmative dispatch confirmations and a successful read-only
preflight. The mutating runner repeats the read-only checks immediately before mutation.
Its read-only pytest process removes both mutation environment variables. Only the separate
mutating pytest process receives:

    FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1
    FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1

Both variables remain mandatory. Neither is bypassed, defaulted or inferred from hostname or
authentication. The Site must be isolated and disposable, have extension 0.4.0 installed,
maintain separate deployment-principal and integration-user allowlists, and use dedicated
integration accounts safe for temporary role changes.

The runner requires at least two integration users and two distinct roles already assigned
within that exact allowlist. It creates a temporary role target using only those existing
allowed roles; only the first two users' role lists change, while user identities and Company
targets remain unchanged. This makes a real state transition for restore, concurrency and
client rollback tests without inventing roles or expanding the allowlist. The four mutating
tests must all execute. A skip for missing Non-Company rows, no state transition, insufficient
race targets or unavailable data fails acceptance.

The mutating tests are test_real_apply_and_restore_round_trip_complete_frappe_permission_state,
test_live_apply_and_restore_preserves_non_company_user_permissions,
test_live_mariadb_concurrent_restore_requests_are_compare_and_swap_serialized (exactly one
winner and one HTTP 409 loser), and
test_live_client_rollback_uses_confirmed_journal_state_and_reads_back_site.

Existing known-test-state cleanup is unchanged. It restores only from the original state or a
complete state observed and recorded by the test, verifies the separate Non-Company baseline,
uses the exact observed CAS expected_current, and independently checks both state domains
after restoration. Unknown role/Company drift, Non-Company drift, incomplete/failed reads,
CAS conflict, or failed independent read-back refuses cleanup and requires manual
reconciliation. No blind restoration or automatic retry is permitted.

### Equivalent local commands

Install the same existing development test setup as offline CI:

    python -m pip install -e ".[dev]"

Set the required variables from a protected local secret source. Do not put credentials in
shell history, Git-tracked files or logs. Read-only acceptance:

    python -m finance_platform.staging.acceptance --mode read-only

Only after independently confirming isolation and disposability, set both opt-ins and run:

    export FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1
    export FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1
    python -m finance_platform.staging.acceptance --mode mutating

The runner validates required Site URL/credentials, extension pin, exact integration-user
schema and mutation confirmations without echoing values. It runs pytest with -rs
and collects each selected test's outcome and skip reason in memory. Every selected test must
execute exactly once and pass; a skip, failure, missing result or missing evidence fails
acceptance. Skip reasons are printed after redacting Site identifiers and credentials. Pytest
output is captured and discarded; no JUnit report, test output file or artifact is created.
Only the fixed-field safe evidence JSON is written temporarily and deleted when the run ends.

### Evidence, failures and gates

The evidence summary is tied to the exact checked-out SHA. It contains only Site/extension
versions, user/role/permission counts, MariaDB version/isolation, table engines, chosen BTREE
index metadata, configured Company/voucher/GL/precision facts, Non-Company row count, actual
concurrent winner and HTTP 409 loser, client rollback facts, and cleanup outcomes.

- PASS means selected tests executed and passed without skips; it does not mean optional
  evidence was configured.
- NOT RUN means optional evidence was not configured or a write-based negative probe was
  deliberately excluded. It is not a pass.
- SKIP for a selected test, FAIL, ERROR, missing test result or missing evidence fails acceptance.
- Cleanup refusal is not cleanup success. Stop automatic retries, retain the journal and Site
  state, compare only against the captured original and recorded test outcomes, independently
  inspect Non-Company rows, and reconcile manually with the Site owner. Never guess a new CAS
  expected state.

Gate semantics are unchanged: A18 remains BLOCKED until authenticated live evidence is
accepted; C10/C11 remain BLOCKED; C12 remains BLOCKED until real submitted voucher and complete
stable Company-attributed GL evidence exists; A12/A13/A19 remain IMPLEMENTED_NOT_VERIFIED.
Workflow creation and read-only acceptance do not prove mutation, concurrency, durable
approval-store or posting-claim behavior.
