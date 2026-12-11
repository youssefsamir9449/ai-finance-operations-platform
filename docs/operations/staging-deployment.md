# Staging deployment

`python -m finance_platform.staging` is the kit that takes a bare Frappe Site and leaves it in the state
the Site-dependent gates need: the extension installed, the integration users holding only the roles the
configuration names, and evidence written for every gate it can actually check.

It is a runnable kit, not a document. It is also **not a claim that any of this has run**: this
repository's environment has no Frappe Site, no identity provider and no PostgreSQL server, so nothing
below has been executed against a real Site, and no gate that needs one is closed by it.

## What it will and will not say

| Situation | What the kit does |
| --- | --- |
| No Site configured or reachable | `preflight` and `deploy` exit non-zero; `verify` reports `BLOCKED`; nothing is written as a pass |
| Site reachable, extension absent | `preflight` fails the `extension:installed` check; `deploy` installs it |
| Site reachable, a check fails | that gate reports `OPEN` with the failing check named |
| Every check taken and passed on the Site | that gate reports `CLOSED` |
| A gate that is not a Site verification (`A12`, `A13`, `A19`) | `IMPLEMENTED_NOT_VERIFIED`, with the reason stated; the kit does not guess |

There is no mode in which a mock, a fixture or a canned response produces `CLOSED`.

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

### preflight

Reads, and only reads. It checks that the configuration parses and that its secret references resolve in
the environment, that the Site answers, that its Frappe major matches the configuration, that the
extension is installed at the declared version, that each integration user exists and holds exactly the
configured roles, that each user is restricted to its Company, and that the extension declares every
method the kit calls.

It never calls `install`, `remove` or `ensure_permissions`: those change the Site, and a preflight that
changed the Site would make `deploy` meaningless. When a credential cannot be resolved, or when no
Site operator exists at all, preflight fails - it does not pass by default.

### deploy

Plans, journals, then applies. The plan is idempotent: an extension already at the declared version is
not installed again, and the permission step always runs because it converges rather than toggles.

Each step is written to the journal before it is applied, so a run that fails halfway leaves a record of
exactly what to undo. A failed step is journalled with `applied: false` and re-raised; the command exits
non-zero.

`--dry-run` prints the plan, touches nothing and writes no journal. Without a Site the dry run assumes
the extension is absent, so its plan includes the install step, and it says so.

### verify

Runs the checks each gate needs, on the Site.

| Gate | What it checks on the Site |
| --- | --- |
| `A18` | each integration user's roles match the configuration, and each is restricted to its Company |
| `C10` | an approval cannot be used twice: a second use and a replay are both refused, and concurrent claims are one |
| `C11` | a posted document's effect on the ledger matches what was expected |
| `C12` | the general-ledger entries for a posting are complete |

`A12`, `A13` and `A19` are not Site verifications. Asking for them returns `IMPLEMENTED_NOT_VERIFIED`
with the reason, rather than a status the kit has no evidence for.

### collect-evidence

Runs `verify`, then writes one JSON report per gate and a `summary.md`, under a directory stamped with
the run's UTC time. The reports are written whether or not the news is good. Exit is non-zero when any
gate is outstanding, which is the normal case in this environment.

### rollback

Reads the journal and undoes the applied steps newest first. `--dry-run` prints what it would send and
sends nothing. With no journal it refuses rather than assuming there is nothing to undo.

## Secrets

No key, password or token belongs in the configuration, in Git, or in a message. The configuration holds
*references*, and the kit refuses a file that carries a literal instead.

| Reference | Where the value comes from |
| --- | --- |
| `env:NAME` | the process environment, injected by the runner |
| `openbao:secret/path#field` | OpenBao, read at run time by the runner |

In CI, the values come from the platform's protected secrets and are exported into the environment of
the step that runs the kit. On a laptop, they come from the operator's own secret manager. A reference
that does not resolve is a refusal: `SecretUnavailable`, and no request is sent.

`deploy/staging/staging.example.json` is the template to copy. It names two Companies and two
integration users, and it uses a reference for every secret.

## The Site extension

`deploy/site-extension/finance_platform_staging` is a Frappe app that does one thing: it exposes the
whitelisted methods the kit calls, and nothing else. It installs no DocTypes, changes no schema, runs no
scheduled job and loads no fixtures, so removing it leaves the Site as it was.

`ASSIGNABLE_ROLES` is the allowlist of roles it may ever assign. `System Manager` and `Administrator` are
not in it, and the kit refuses a configuration that asks for either.

The extension is **not installed anywhere**. It has not been through `bench get-app`, `bench
install-app` or a Frappe test run, and no test in this repository executes it against a Site: the tests
in `tests/staging/` parse it, check its declared methods against the configuration, and check its
allowlist, and that is all they prove. Installing it is the first step of `deploy` on a real Site.

## Running it against a real Site, when there is one

1. Copy `deploy/staging/staging.example.json` to a path outside Git, and set the Companies, the users,
   the Site URL and the secret references for that Site.
2. Export the secrets into the environment of the shell or the CI step.
3. `preflight` and read every `[FAIL]` line. A preflight that is not ok is the end of the run.
4. `deploy --dry-run`, then `deploy`. Keep the journal.
5. `collect-evidence`. Read `summary.md` before reading any gate as closed.
6. If the run has to be undone, `rollback --journal <path> --dry-run`, then without `--dry-run`.

## What this kit does not close

Nothing in this repository closes `A18`, `C10`, `C11` or `C12`. They stay `BLOCKED` until the kit runs
against a Site that has the extension installed and the checks pass there. `A12`, `A19` are `OPEN` and
`A13` is `BLOCKED` for reasons that have nothing to do with staging: they need a durable store and an
identity provider that this environment does not have.
