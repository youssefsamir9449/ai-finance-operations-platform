# Approvals: A12, A13 and C10

Three gates ask related questions about one thing: can a financial approval be recorded, attributed to a
real person, and consumed exactly once?

| Gate | Question | Status |
| --- | --- | --- |
| A12 | Is the approval record durable, and is a claim on it atomic? | **IMPLEMENTED_NOT_VERIFIED** |
| A13 | Is the approver's identity verified against a real provider? | **BLOCKED** |
| C10 | Is single-use proven against the real staging Site and durable backend? | **BLOCKED** |

A12's code and tests exist and are the reason its status moved off `OPEN`. It does not close until the
durable backend is configured in the target staging environment and state survives a real process
restart there. A13 cannot go further here: there is no identity provider in this environment, so the
verifier is written, tested against keys the tests control, and never exercised against a provider. C10
depends on both, and on a real Site.

## What is verified, what is only shipped, and what is still missing

Three different things are easy to read as one, so they are separated here:

| Layer | What it is | What it proves | What it does not |
| --- | --- | --- | --- |
| SQLite, automated tests | `storage/sql_approvals.py` driven by the test suite: create-or-get on the primary key, compare-and-set on the version, transition history, `ApprovalStoreUnavailable` on a store that cannot answer, and the contention runner over real threads and one file | the store's contract as the code implements it, on SQLite, in this repository | nothing about another database engine, a staging deployment, or a real Site |
| PostgreSQL DDL, shipped not executed | `migrations/0002_approvals.sql` - the same schema for the Postgres deployment | that the schema is written and reviewed | that it has ever been run: **no PostgreSQL server has executed it here**, so PostgreSQL compatibility is unverified, not proven |
| Staging, not performed | a durable backend configured in the target staging environment, a restart survived, the contention check run there | would show the store durable and atomic where it actually runs | it has not been done, and no result from it exists |
| Production path and Site evidence, missing | an approval recorded through the production path and read back after a worker restart, one approval claimed by two posting attempts at once from the staging backend, a replay and a second operation refused, the same cases against the Site's own posting path, and the audit trail for each | would close A12 and C10 | none of it exists yet, which is why both gates stay open |

Nothing in this repository is evidence that PostgreSQL, a staging deployment or a Site behaves like the
SQLite store the tests exercise. Where this page says "verified", it means a test in this repository
ran and passed, and nothing more.

## A12: the durable approval store

`finance_platform/storage/sql_approvals.py`, with the same DDL shipped in
`migrations/0002_approvals.sql` for the Postgres deployment.

Two properties are the database's, not the code's:

- **one approval per row**, on the primary key, so `create_or_get` is atomic across processes;
- **compare-and-set on the version**, so two posting attempts cannot both consume one approval. The
  read and the write happen inside one `BEGIN IMMEDIATE` transaction, which is why the version check
  is not itself a race.

Every transition is appended to `approval_transitions` in the same transaction as the state change, so
the history is a record of what happened rather than something reconstructed from a final state. The
store checks the lifecycle table itself rather than trusting its caller, and a transition can only
carry `record`, `claim`, `superseded_by` and `detail` - a caller cannot move an approval and change its
payload hash in one write.

A store that cannot answer raises `ApprovalStoreUnavailable`. It never returns "no approval": an
authorization that cannot be read must stop the posting, not be reported as absent.

Composition: `temporal/worker.py:approval_store(settings)` uses `FINPLAT_APPROVALS_DB_PATH` when it is
set, uses the in-memory store in Local and CI only, and refuses to compose in Staging or Production
without a durable store. Settings validation reports the same gap before a process starts.

What is not proven here: that the file survives a real process restart in staging, that the Postgres
DDL behaves like the SQLite one under real concurrency, or that the deployment's backup and restore
cover the approvals table. `migrations/0002_approvals.sql` has never been executed against a PostgreSQL
server in this environment, so its compatibility is shipped, not verified. Those are the staging items,
and they are why A12 is `IMPLEMENTED_NOT_VERIFIED` rather than `CLOSED`.

## A13: the approver identity verifier

`finance_platform/security/oidc.py` is a configurable OIDC verifier. It refuses to construct without an
issuer, an audience and trusted keys, and then validates, in order:

1. the assertion is a signed JWT with three parts and a non-empty signature;
2. the algorithm is one the deployment allows, and symmetric algorithms are not in that set - with
   HS256 the verifier's own configuration would be the signing key;
3. the key identifier names a key the deployment trusts, so a rotated key stops verifying and a revoked
   one has to be removed from configuration;
4. the signature verifies against that key;
5. `exp`, `nbf` and `iat` are within the configured leeway, and the assertion is not older than the
   configured maximum age;
6. `iss` equals the configured issuer, and `aud` contains the configured audience;
7. the subject is present, the required roles are held, and the principal is scoped to at least one
   customer and one legal entity;
8. the resulting claims carry only permissions the deployment's role map grants.

Nothing is logged but the name of the check that failed: no assertion, no header, no key. Errors never
carry the token, and a test asserts that.

What is not proven: that a real provider's assertions verify, that key rotation works against a live
JWKS endpoint, or that the provider's role and tenant claims have the shape this verifier expects. Those
need a configured staging provider, which this environment does not have. A13 stays `BLOCKED`.

## C10: single-use and concurrency against the real Site

The evidence C10 needs, none of which exists yet:

| Evidence | Proves |
| --- | --- |
| an approval recorded through the production path, and read back after a worker restart | the record is durable in the deployment, not just in a test |
| one approval claimed by two posting attempts at once, with one winner and one refusal, from the staging backend | the claim is atomic where it runs |
| a replay of the same approval after `posted` refused | single-use |
| a second operation attempting to consume a `posted` approval refused | one approval, one posting |
| the same three cases against the Site's own posting path | the Site refuses the duplicate too, not only the platform |
| the audit trail for each case, showing the transitions in order | what happened is recorded |

The runnable part that does not need a Site:

```
python -m finance_platform.storage.approval_contention --db /path/to/approvals.sqlite3 --attempts 8
```

It seeds an approval, starts the attempts at once, then reads the approval back and prints the winners,
the refusals, the final status and the claim that was persisted. It exits non-zero unless exactly one
attempt won **and** the store's own state proves it: one winner, every other attempt refused with
`ConcurrentModification`, a final status of `posting_claimed`, a persisted claim whose operation id and
`claimed_by` name that same winner. A worker that raises anything else fails the check instead of being
counted as a refusal, so a store that cannot answer cannot look like a store that answered "someone else
won".

It proves the store and nothing else. Run against SQLite it is a property of this code; run against the
staging database it becomes one line of the C10 evidence, and still not the gate.

## What refuses today

- A Staging or Production worker without `FINPLAT_APPROVALS_DB_PATH` refuses to compose.
- An approval store that cannot be read raises instead of reporting that there is no approval.
- A verifier without an issuer, an audience or trusted keys refuses to construct.
- The default production verifier refuses every assertion, so no approval can be recorded until a
  provider is configured.
