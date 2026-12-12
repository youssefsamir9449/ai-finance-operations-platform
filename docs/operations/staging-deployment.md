# Staging deployment

`python -m finance_platform.staging` is the kit that takes a Frappe Site and leaves it in the state the
Site-dependent gates need: the extension installed by an operator, the integration users holding only the
roles the configuration names, and evidence written for every gate it can actually check.

It is a runnable kit, not a document. It is also **not a claim that any of this has run**: this
repository's environment has no Frappe Site, no identity provider and no PostgreSQL server, so nothing
below has been executed against a real Site, and no gate that needs one is closed by it.

## What it will and will not say

| Situation | What the kit does |
| --- | --- |
| No Site configured or reachable | `preflight` and `deploy` exit non-zero; `verify` reports `BLOCKED`; nothing is written as a pass |
| Site reachable, extension absent | `preflight` fails the `extension:installed` check; `deploy` stops and prints the operator's `bench` commands |
| Site reachable, a check fails | that gate reports `OPEN`, and its reason names the failing checks |
| Every check taken and passed on the Site | that gate reports `CLOSED` |
| No posting under test configured | `C11` and `C12` are `BLOCKED`, with that as the reason |
| A gate that is not a Site verification (`A12`, `A13`, `A19`) | `IMPLEMENTED_NOT_VERIFIED`, with the reason stated; the kit does not guess |

There is no mode in which a mock, a fixture, a canned response, an unimplemented endpoint or an
assumption produces `CLOSED`. A gate is `CLOSED` only when the checks that ran were taken against the
Site the report names.

## The five commands

```
python -m finance_platform.staging preflight        [--config PATH] [--offline]
python -m finance_platform.staging deploy           [--config PATH] [--dry-run] [--journal PATH]
python -m finance_platform.staging verify           [--config PATH] [--gate all|A18|C10|C11|C12]
python -m finance_platform.staging collect-evidence [--config PATH] [--out DIR] [--gate ...]
python -m finance_platform.staging rollback         [--config PATH] [--journal PATH] [--dry-run]
```

`--offline` refuses to contact a Site at all. It is the mode for a laptop, and it is the mode that
produces the honest report: everything Site-dependent comes back `BLOCKED`.

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | what the command was asked for happened: preflight ok, dry run printed, deploy confirmed, every gate ran and closed, rollback performed or nothing to undo |
| `1` | it did not: a refused step, an unreachable Site, a missing credential, a gate left outstanding, an evidence run with outstanding gates |
| `2` | the input was unusable: the configuration does not parse, or the gate name is not one this kit knows |

A gate name the kit does not know is a usage error rather than a `BLOCKED` gate, so a typo cannot look
like a gate that exists and could not be taken. A credential that does not resolve is a refusal and not
a run with no Site: the two produce different reports, and only one of them is true.

### preflight

Reads, and only reads. It checks that the configuration parses and that its secret references resolve in
this run, that the Site answers, that its Frappe major matches the configuration, that the extension is
installed at the declared version, that each integration user exists and holds exactly the configured
roles, that each user is restricted to its Company, and that the extension declares every method the kit
calls.

It never calls `apply_permissions` or `restore_state`: those change the Site, and a preflight that changed
the Site would make `deploy` meaningless. When a credential cannot be resolved, or when no Site operator
exists at all, preflight fails. It does not pass by default.

### deploy

Plans, journals, then applies. The plan is idempotent: an extension already at the declared version is not
installed again, and the permission step always runs because it converges rather than toggles.

Each step is written to the journal before it is applied, so a run that fails halfway leaves a record of
exactly what to undo. A failed step is journalled as uncertain - the request may have reached the Site -
and re-raised; the command exits non-zero.

`--dry-run` prints the plan, touches nothing and writes no journal.

**The kit does not install the app.** A Frappe Site cannot put Python on a bench over its own API, so
`deploy` refuses with the commands the operator has to run:

```bash
bench --site staging.example.test get-app /path/to/finance_platform_staging
bench --site staging.example.test install-app finance_platform_staging
bench --site staging.example.test migrate
```

### verify

Runs the checks each gate needs, on the Site.

| Gate | What it checks on the Site | Status here |
| --- | --- | --- |
| `A18` | each integration user's roles match the configuration, and each is restricted to its Company | takes evidence; `CLOSED` only on a real Site |
| `C10` | an approval cannot be used twice: a second use and a replay are both refused, and concurrent claims are one | `BLOCKED`: it needs the platform's durable approval store and a posted document, and this kit has neither |
| `C11` | a posted voucher's GL entries hold exactly the effect the approved snapshot implies, at the Site's own precision | `BLOCKED` without a configured posting; `OPEN`/`CLOSED` against a real Site |
| `C12` | the precision came from the Site and reproduces, and the GL set for the posting is complete and attributable to one Company | `BLOCKED` without a configured posting; `OPEN`/`CLOSED` against a real Site |

`C11` and `C12` need one posted voucher, named in the configuration's `posting` block, plus the snapshot
the posting was approved from:

```json
"posting": {
  "company": "Example Company",
  "currency": "EGP",
  "voucher_type": "Sales Invoice",
  "voucher_no": "SINV-2026-0001",
  "snapshot_path": "/etc/finplat/approved/sinv-2026-0001.json"
}
```

The snapshot is the approved document, not a rendering of the ledger: the expected entries are computed
from it by the platform's own `domain.gl.expected_gl`, at the precision the Site reports for each field.
Reading the ledger back and comparing it with a copy of itself would prove nothing.

`C10` stays `BLOCKED` because the capability it needs does not exist: a single-use claim, a refused
replay and one winner out of concurrent claims are properties of the platform's approval store and the
Site's posting path together, and the kit has neither. A run here could only produce a canned success. It
is listed in `PROFILES` so that asking for it says why it cannot be taken.

`A12`, `A13` and `A19` are not Site verifications. Asking for them returns `IMPLEMENTED_NOT_VERIFIED`
with the reason, rather than a status the kit has no evidence for.

### collect-evidence

Runs `verify`, then writes one JSON report per gate and a `summary.md`, under a directory stamped with
the run's UTC time. The reports are written whether or not the news is good, and the exit is non-zero
when any gate is outstanding.

Each report records what produced it: the Site and its name, the extension and its version, the origin
(`site` when a Site answered, `no-site` when none did), the time, and the prerequisites a reader has to
know before trusting or dismissing the statuses - that no Site answered, that installing the extension is
an operator step, that no posting was configured. Every gate carries its status, its reason and its
individual checks. A report whose origin is `no-site` cannot describe a deployment, and says so.

### rollback

Reads the journal and undoes the applied steps newest first. `--dry-run` prints what it would send and
sends nothing. With no journal it refuses rather than assuming there is nothing to undo. With no Site it
refuses and claims nothing: an undo that was not performed is not an undo.

## Secrets

No key, password or token belongs in the configuration, in Git, in evidence, in a journal or in a
message. The configuration holds *references*, and the kit refuses a file that carries a literal instead.

| Reference | Where the value comes from |
| --- | --- |
| `env:NAME` | the process environment, injected by the runner |
| `openbao:secret/path#field` | OpenBao, read at run time through the platform's own client |

An `openbao:` reference must name the field as well as the path. A path with no field would make the kit
guess which value in the record is the credential, and guessing a credential is how the wrong one gets
used. The kit does not derive an environment variable name from the path: that would be a second secret
path nobody declared, and its absence would look like a missing credential instead of a missing
configuration.

The OpenBao client is configured by `OPENBAO_ADDR` and `OPENBAO_TOKEN` (and optionally
`OPENBAO_KV_MOUNT`), which are the run's bootstrap credential. When they are absent, an `openbao:`
reference is a refusal naming what is missing.

What each credential is for:

| Reference | Purpose |
| --- | --- |
| `deployment_authority.secret_ref` / `.api_secret_ref` | the Site account the kit acts as: an API key and secret for one user, which `deploy` uses to converge permissions |
| each `users[].secret_ref` | that integration user's password, which the platform's own clients use; preflight checks only that it resolves |

The deployment authority is the only credential the kit uses to change anything. It is named in the
configuration and nowhere else: there is no environment-variable fallback, because a fallback is a
credential the configuration did not choose.

`deploy/staging/staging.example.json` is the template to copy. It names two Companies and two
integration users, and it uses a reference for every secret. It carries no `posting` block, so a copy of
it reports `C11` and `C12` as `BLOCKED` until the operator adds one.

## The Site extension

`deploy/site-extension/finance_platform_staging` is a Frappe app that does one thing: it exposes the
whitelisted methods the kit calls, and nothing else. It installs no DocTypes, changes no schema, runs no
scheduled job and loads no fixtures, so removing it leaves the Site as it was. It has no `install` or
`remove` method: it cannot install itself, and pretending otherwise would be the mock this kit exists to
avoid.

`ASSIGNABLE_ROLES` is the allowlist of roles it may ever assign. `System Manager` and `Administrator` are
not in it, and the kit refuses a configuration that asks for either. A caller knowing a method name is
not authorization: every method checks the session's authority before it answers.

The extension is **not installed anywhere**. It has not been through `bench get-app`, `bench install-app`
or a Frappe test run.

## What is tested, and what that proves

| Layer | Where | What it proves |
| --- | --- | --- |
| Unit | `tests/staging/test_staging_kit.py` | the configuration's refusals, the gate logic against a scripted Site, the GL and precision contracts, the extension's declared methods |
| Command line | `tests/staging/test_staging_cli.py` | the exit codes above, and that a run with no Site never reports a pass |
| Site contract | `tests/integration/test_frappe_site_contract.py` | what the kit assumes about a real Frappe 15 Site: `-m live`, skipped unless `FINPLAT_FRAPPE_SITE_URL`, `FINPLAT_FRAPPE_API_KEY` and `FINPLAT_FRAPPE_API_SECRET` are set |

The scripted Site in the unit layer is a test double, and a `CLOSED` gate produced by it is a statement
about the code, not about a deployment. The contract tests are the only ones that can say anything about
a real Site, and they skip here. A skip is not a pass: the gate statuses stay `BLOCKED` until those tests
have run somewhere real.

## Running it against a real Site, when there is one

1. Install the extension on the Site with the `bench` commands above.
2. Copy `deploy/staging/staging.example.json` to a path outside Git, and set the Companies, the users,
   the Site URL, the secret references and - if `C11` and `C12` are to be taken - the `posting` block.
3. Export the secrets into the environment of the shell or the CI step, including `OPENBAO_ADDR` and
   `OPENBAO_TOKEN` if the references are OpenBao paths.
4. `preflight` and read every `[FAIL]` line. A preflight that is not ok is the end of the run.
5. `deploy --dry-run`, then `deploy`. Keep the journal.
6. `collect-evidence`. Read `summary.md` before reading any gate as closed.
7. If the run has to be undone, `rollback --journal <path> --dry-run`, then without `--dry-run`.

## What this kit does not close

Nothing in this repository closes `A18`, `C10`, `C11` or `C12`. They stay `BLOCKED` until the kit runs
against a Site that has the extension installed and the checks pass there. `A12`, `A19` are `OPEN` and
`A13` is `BLOCKED` for reasons that have nothing to do with staging: they need a durable store and an
identity provider that this environment does not have.
