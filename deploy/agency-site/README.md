# Agency Site: Frappe 16 stack

This lock applies only to the agency's own Frappe Site. It does not pin, upgrade, or otherwise
change any customer's ERPNext Site. Each customer Site keeps its own supported Frappe/ERPNext
version and its own adapter configuration and credentials.

## Exact pins

The machine-readable source of truth is [apps.lock.json](apps.lock.json). The current baseline is:

| App | Version | Ref | Exact commit |
|---|---:|---|---|
| Frappe | 16.65.0 | `version-16` | `314dec450f578db4f4cd1987b152563648b32010` |
| ERPNext | 16.63.0 | `version-16` | `316a03a7b660b672b40f23c75c920128a924669e` |
| Frappe CRM | 16.8.0 | `v16.8.0` | `b625726a5a02a1610c8e4d79ddc907a5a7220638` |
| finance_platform_staging | 0.5.0 | in-repository package at `deploy/site-extension` | sha256 `5d6c340249c321487d0183e4de1c025cc9fe4528db9e41a33b36a7388dd5e4f5` |

Frappe 16.65.0 satisfies the declared dependency ranges of ERPNext 16.63.0 and CRM 16.8.0.
The shared Bench must use Python 3.14 because the pinned Frappe source requires
`>=3.14,<3.15`.

## The Agency extension: why it exists and how it is locked

The Customer Lifecycle refuses to establish a Customer's originating Deal through a pre-read plus
a REST PUT, because two concurrent provisioning requests would both read an empty `Customer
.crm_deal` and each overwrite the other's origin. The only write path is the atomic Site-side
claim `finance_platform_staging.customer_origin.claim_origin`, which the `finance_platform_staging`
app provides, so that app is a hard runtime dependency of the Agency Site, not an optional extra.

It is deployed on the Agency Site only. Customer Sites never receive it, and the Agency lock never
applies to them; the same package also serves the separate Frappe 15 staging deployment by hand
(see `deploy/site-extension/README.md`), which is why its hooks declare no `required_apps` and its
declared Frappe range is `>=15.0.0,<17.0.0` - a range the pinned Frappe 16.65.0 satisfies and that
`pyproject.toml` declares for bench to enforce at install time.

Because the app's source lives inside this repository, the lock pins it by content rather than by a
remote commit:

- **Version**: `0.5.0`, from the one authoritative `__version__` in
  `deploy/site-extension/finance_platform_staging/__init__.py`.
- **Artifact identity**: a sha256 content digest over every file under `deploy/site-extension`
  (excluding `.git`), computed by the one implementation,
  [extension_digest.py](extension_digest.py). The lock records it, CI recomputes it on every run
  (`tests/contracts/test_agency_environment_lock.py`), and a checkout that drifts from the lock
  fails the suite.
- **Compatibility**: `frappe_dependency >=15.0.0,<17.0.0` and `python_requirement >=3.10`; the
  validator refuses a running Frappe outside the contract even if the app imports.

There is deliberately no circular commit reference: the lock does not pin this repository's own
HEAD (which would change on every platform commit); it pins the extension directory's content,
which changes only when the app changes.

### How provisioning installs it

On a new Agency Bench, `provision.sh`:

1. stages the locked app source into a temporary directory outside this repository and outside
   the Bench,
2. verifies the staged copy's sha256 against the lock and refuses on mismatch,
3. turns the verified copy into a self-contained single-commit git repository - the artifact shape
   bench 5.31.1's `get-app` can install - and registers it through
   `bench get-app --skip-assets <staged-path>`, which clones it into `apps/`, editable-installs it
   into the Bench environment and adds it to the Bench app registry,
4. verifies the installed copy's digest, package identity and `__version__` against the lock,
5. installs ERPNext, then CRM, then the extension on the new Site (`install-app` in that order,
   one `migrate` afterwards), and
6. verifies through the Site that the app is installed, that both its module `__version__` and its
   installed distribution version equal the lock, and that
   `finance_platform_staging.customer_origin.claim_origin` exists and is callable - without calling
   it. Only then does the CRM settings step remain available under its existing explicit opt-in.

An existing Bench or Site is never given or upgraded the app silently. A Bench that lacks it is
refused with instructions (same policy as ERPNext and CRM); an existing Site missing it in
`list-apps` is refused with instructions. Retries within a provisioning run are safe: the staged
copy is re-verified against the lock, and an already-installed copy is digest-checked instead of
reinstalled.

### How validation verifies it

`validate.sh` treats the extension as an installed runtime dependency, not an importable file:

- it is a registered Bench app (`apps/finance_platform_staging`, `sites/apps.txt`),
- it is installed on the Agency Site (`list-apps` and `frappe.get_installed_apps()`),
- its content matches the locked sha256 (`extension_digest.py --verify`),
- its installed version is exactly the lock's, in both the module and the distribution
  (`importlib.metadata`),
- the running Frappe is exactly the Agency pin and satisfies the declared `>=15.0.0,<17.0.0`
  contract,
- its modules import and `claim_origin` exists and is callable,
- `Customer.crm_deal` exists as a custom field, `tabCustomer` uses InnoDB, and the live MariaDB
  session reports autocommit disabled inside an active transaction - the state the row lock needs.

The validator is read-only and never calls the endpoint. Its success does not claim the race was
tested.

### The real MariaDB race test

The fake-Site tests prove the client and lifecycle handling; they cannot prove the row lock. The
only evidence that closes the origin race is
`tests/integration/test_agency_customer_origin_concurrency.py`, which runs on the self-hosted
Agency bench host against the pinned Frappe 16 stack, the installed extension, the real Customer
DocType and MariaDB, in two layers that prove different things:

- **Layer A, the database race**: two claims for the same Customer, synchronized at a barrier
  immediately before the locking read, each in its own `frappe.connect()` connection with a distinct
  `CONNECTION_ID()`. Exactly one claim wins, the loser receives the persisted winner, an independent
  connection re-reads the row, the origin is never overwritten and no second Customer appears; a
  repeat claim is idempotent; a missing Customer, a malformed Deal, a well-formed but nonexistent
  Deal, an unauthorized caller and an unverifiable storage engine are refused; and an interrupted
  request persists nothing, with a clean retry claiming exactly once.
- **Layer B, the HTTP endpoint**: the real `POST /api/method/finance_platform_staging
  .customer_origin.claim_origin` through Frappe's request dispatcher with the integration
  account's real credentials: authentication, argument validation, the integration-allowlist
  authorization boundary, the POST-only method enforcement, the refused cases, the documented
  three-field response shape, and two racing HTTP claims whose outcome the row lock alone decides.
  The HTTP layer needs the Site URL and the integration token, and an authorized mutating run
  without either fails closed instead of skipping.

Run it by hand on the disposable Agency host (all six values plus both attestations):

```bash
export FINPLAT_AGENCY_SITES_PATH=/srv/frappe/agency-bench/sites
export FINPLAT_AGENCY_SITE=agency.example.test
export FINPLAT_AGENCY_COMPANY='the-exact-existing-company-name'
export FINPLAT_AGENCY_INTEGRATION_USER=finplat-agency@example.test
export FINPLAT_AGENCY_BASE_URL=http://127.0.0.1:8000
export FINPLAT_AGENCY_INTEGRATION_TOKEN='api-key:api-secret'
export FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS=1
export FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED=1
pytest tests/integration/test_agency_customer_origin_concurrency.py -m live -q
```

#### Dispatching it from the workflow

The `site-extension` workflow protects the mutating job with a guard that answers a question the
old job condition could not: *was the test requested and was it confirmed?* A requested race
without the disposable-Site confirmation used to appear as a skipped job on a green run. It is
now a configuration failure of the dispatch, and the run fails at the guard:

| Test requested | Disposable confirmation | Result |
|---|---|---|
| No | Not confirmed | No execution (the guard and the mutating job are skipped) |
| No | Confirmed | No mutation (the request alone starts nothing) |
| Yes | Not confirmed | **The dispatch fails at the guard**, before any Agency host is contacted |
| Yes | Invalid value | **The dispatch fails at the guard** |
| Yes | Confirmed | The self-hosted acceptance job may start |

The confirmation is an explicit operator selection on the dispatch form
(`CONFIRM_DISPOSABLE_SITE`), never an inferred default or a repository variable. The guard runs
on the hosted runner (`ubuntu-latest`), where nothing can reach an Agency host; the mutating job
needs the guard and keeps its own full condition, so it cannot start unless the guard passed. On
the self-hosted runner, a fail-closed preflight runs before any mutating test: every required
variable must be present (the values are never printed), the configured Site directory must exist
under the configured sites path, and the checked-out commit must equal the dispatched SHA.

The mutating job needs these repository variables and the secret, configured by the repository
operator:

| Variable | Used for |
|---|---|
| `FINPLAT_AGENCY_SITES_PATH` | the Bench sites directory of the persistent Agency Bench |
| `FINPLAT_AGENCY_SITE` | the disposable acceptance Site hostname |
| `FINPLAT_AGENCY_COMPANY` | the exact Agency Company (or the explicitly identified test Company on a disposable Site) |
| `FINPLAT_AGENCY_INTEGRATION_USER` | the designated integration account |
| `FINPLAT_AGENCY_BASE_URL` | the running Site URL the HTTP layer calls |
| `FINPLAT_AGENCY_INTEGRATION_TOKEN` (secret) | the integration account's `api-key:api-secret` |

The evidence gate (`deploy/agency-site/agency_origin_evidence_gate.py`) re-reads the JUnit report
and the persisted evidence after the run and refuses every way a run could look like acceptance
without being one: a missing or malformed evidence file, a missing or duplicated scenario, evidence
from another run or commit, an observed runtime that does not match this repository's lock, two
racing connections that are not proven distinct, a loser that reports a different origin than the
persisted winner, more than one Customer on the winning origin, a failed or skipped test, or a
cleanup that did not happen. The observed runtime versions are compared against the committed
locks - the evidence is produced from actual observation, and the gate is where the observation
is held against the contract. The evidence and the JUnit report are preserved as the
`agency-customer-origin-mariadb-<run-id>` artifact.

### What has actually been tested

- Structure and packaging: the lock's extension entry, its sha256 against the real content, the
  declared ranges, provisioning and validation contracts, the dispatch guard's truth table, the
  self-hosted preflight, and the evidence gate against synthetic honest and dishonest evidence -
  all machine-checked in CI.
- Client behavior: payload validation, refusal handling, timeout reconciliation and race adoption,
  including the propagation of the nonexistent-Deal refusal - fake-Site tests.
- Endpoint rules: the integration-allowlist boundary, the Deal existence and read-permission
  verification, the immutable origin and the fail-closed branches - tested against a scripted
  Frappe module, not a Bench.
- Live Frappe 16 / MariaDB: implemented end to end (both the database race and the HTTP layer)
  and wired into the guarded self-hosted workflow, but **not run in this environment** - no
  authorized disposable Agency Site, no self-hosted Frappe Bench runner, and no repository
  variables or secret for the Agency job have ever been observed on this repository. The live
  race remains reported as not executed and its gate stays open.

## The environment those apps are installed into

Application commits alone do not make a Bench reproducible: the interpreter, the Bench CLI, the
database, the cache, Node, the JavaScript package manager and the operating system all decide what
gets installed. They are pinned separately in
[environment.lock.json](environment.lock.json), which `apps.lock.json` references. Neither file is
complete on its own, and the lock states what is still floating.

| Component | Pinned | Where it comes from |
|---|---|---|
| Python (Bench runtime) | CPython 3.14.11 | newest 3.14 patch; the pinned Frappe source requires `>=3.14,<3.15` |
| Frappe Bench CLI | `frappe-bench` 5.31.1, tag `v5.31.1`, commit `660bc2898500dc33828056c1228e5a1d538573b1` | bench's own release tag |
| MariaDB | 11.8.10 | the 11.8 line the pinned Frappe source tests against; the upstream image digest is recorded in the lock as a reference, not as the deployed artifact |
| Redis | 8.6.10 | standalone Bench-managed Redis runtime; two processes with exact endpoints and live health checks |
| Node.js | 24.24.0 | the pinned Frappe `package.json` requires `>=24` |
| Yarn | 1.22.22 (classic) | the three git-checkout apps ship a v1 `yarn.lock`; the extension package ships no JavaScript |
| Operating system | Debian 13 (trixie), Linux x86_64 / dpkg amd64 | enforced by the Agency host preflight |

The whole repository is on one Python line: the finance platform declares the same `>=3.14,<3.15` as
the Bench, and `.python-version` pins 3.14. The platform is deployed separately from the Bench, but not
on a different interpreter.

### What is not locked

Frappe, ERPNext and CRM declare their Python dependencies as ranges and ship no lockfile, so the
resolved set floats inside those ranges; bench resolves it with `uv~=0.13.5`, which is itself a
range. Upstream installs Yarn without a version. The standalone host's Debian system packages
are not pinned to exact package revisions. `environment.lock.json` records this operating-system package gap under `unresolved` with its
effect. Do not describe an installation as fully reproducible while that gap remains.

## Provision the Agency Bench and Site

The executable entry point is [provision.sh](provision.sh). It reads all application refs and
commits from the two lock files; it does not vendor, fork, or add CRM as a submodule. Run it on a
dedicated Linux host with the exact locked prerequisites already installed. It does not install
OS packages, Docker, Python, Bench, Node, Yarn, MariaDB or Redis for you.

Before provisioning, the same versions can be checked directly:

```bash
python3.14 --version
bench --version
mariadb --version
redis-server --version
node --version
yarn --version
for app in frappe erpnext crm; do
  head -1 "/srv/frappe/agency-bench/apps/$app/yarn.lock"
done
```

Each app lockfile must begin with `# yarn lockfile v1`; the provisioning script enforces it
through `yarn install --frozen-lockfile`.

Before any Bench creation, both scripts enforce `ID=debian`, `VERSION_ID=13`,
`VERSION_CODENAME=trixie`, `uname -s=Linux`, `dpkg --print-architecture=amd64`, and
`uname -m=x86_64`. The script checks CPython 3.14.11, Bench 5.31.1, Node 24.24.0, Yarn 1.22.22,
the MariaDB client and server (11.8.10, `utf8mb4`, `utf8mb4_unicode_ci`,
`skip_character_set_client_handshake=ON`, and `innodb_snapshot_isolation=OFF`). It checks Redis
8.6.10 against the binary and both running Redis instances. The Bench is created outside this
repository, so upstream source never enters the platform tree.

### Standalone Bench Redis topology

This deployment uses the Redis topology generated by the pinned standalone Bench, not the
Docker Compose service layout. The contract lives in `environment.lock.json` under
`services.cache`; `runtime_validation.py` reads it from there and fails closed when the lock is
missing, malformed or unsupported, so the lock and the checks cannot drift apart. Bench creates
exactly two Redis processes:

- `redis_cache`: endpoint from `sites/common_site_config.json:redis_cache`, config
  `config/redis_cache.conf`.
- `redis_queue`: a separate endpoint from `sites/common_site_config.json:redis_queue`, config
  `config/redis_queue.conf`.
- `redis_socketio`: must be identical to `redis_cache`; Socket.IO shares cache Redis and has
  no third Redis process.

The effective settings combine common-site configuration, an optional Site-level
`site_config.json` override, and Frappe's `FRAPPE_REDIS_CACHE` / `FRAPPE_REDIS_QUEUE`
environment overrides. The checker requires local loopback endpoints, database 0, a distinct
queue endpoint, and exact cache/Socket.IO endpoint identity. It does not assume Docker service
names such as `redis-cache` or `redis-queue`.

Bench's generated cache config disables both RDB snapshots and AOF and uses `allkeys-lru`
eviction. The queue config retains Redis' RDB snapshot policy, disables AOF, and stores
`redis_queue.rdb` in `config/pids`. The validator checks both generated files and live
`CONFIG GET` values, obtains each running instance version through `INFO SERVER`, and sends
`PING` to cache, queue, and the effective Socket.IO endpoint. Credential-bearing URLs are
never printed.

The checks split in two. The generated files (`config/redis_cache.conf`,
`config/redis_queue.conf`), the effective endpoints and the Procfile are configuration checks. The
running processes are checked by introspection: `INFO SERVER` for the version, `CONFIG GET bind`
and `CONFIG GET port` for what each instance actually listens on, and `CONFIG GET` for AOF, the
RDB save schedule, the RDB directory and file name, and the eviction policy. A successful `PING`
is never taken as proof of anything else: a process bound to a wildcard, to `0.0.0.0` or to an
extra interface fails, and so does one whose live port differs from the configured endpoint.
Whatever answers on the endpoint has to report the contracted values, so a foreign listener on the
port fails the same checks. If `CONFIG GET` is refused, the run fails closed with the command and
the process named, because an unverifiable runtime is not a passing one; grant the validating user
`CONFIG GET` instead of skipping the check.

The queue's RDB schedule is exact: `3600 1 300 100 60 10000`, recorded in the lock and compared
pair by pair against the running queue. Bench writes no `save` directive into
`config/redis_queue.conf`, so a stock redis-server 8.6.10 applies those defaults, and a host that
changes them fails validation instead of silently keeping a different persistence window.

Cache `maxmemory` is informational, not enforced. Bench derives it at `bench init` from
`cache_maxmemory`, or 5% of host RAM with a 50 MB floor, so the value differs per host and cannot
be a stable contract. The lock marks it `informational`, and the enforced cache property is the
`allkeys-lru` eviction policy. That policy is required: the lock must declare it, and a lock without
it is rejected rather than validated with the check switched off. It is checked in
`config/redis_cache.conf` and on the running cache through `CONFIG GET maxmemory-policy`.

Bench's Procfile defines cache and queue processes. In development, `bench start` manages the
Procfile processes; production deployments use the systemd units bench generates
(`<bench>-redis.target` wanting `<bench>-redis-cache.service` and `<bench>-redis-queue.service`,
each running `redis-server` with the generated config). `bench init` writes the Redis configs and
the Procfile but does not start Redis.
Provisioning and validation only inspect and health-check Redis. They never start, stop, restart,
or rewrite its configuration. A first run initializes the Bench and verifies the generated Redis
configuration, then stops with a clear instruction when the Redis processes are not yet running.
Start both configured processes through the chosen service manager, review the Bench, then rerun
with `AGENCY_RESUME_BENCH=1` so provisioning can health-check the live endpoints before creating
the Site. The same explicit resume guard applies to any interrupted provisioning attempt on an
existing Bench. An unavailable endpoint is a hard failure, not an invitation to fall back to an
assumed port.

Provide secrets through the environment or the deployment secret manager. Do not put them in
`.env`, shell history, command output, or committed files. The Bench CLI receives the database
root and Administrator passwords as command arguments during first-time Site creation, so run it
only on a trusted host with process inspection restricted.

Example first-time invocation:

```bash
export AGENCY_BENCH_PATH=/srv/frappe/agency-bench
export AGENCY_SITE=agency.example.test
export FRAPPE_DB_ROOT_USERNAME=root
export FRAPPE_DB_ROOT_PASSWORD='from-your-secret-manager'
export FRAPPE_ADMIN_PASSWORD='from-your-secret-manager'

bash deploy/agency-site/provision.sh
```

The script initializes a new Bench only when the target path does not exist, checks out all three
exact locked commits, runs the frozen JavaScript lock installs and Bench dependency/build steps,
creates the Agency Site, installs ERPNext and CRM on that one Site, and migrates it. It never runs
these operations against an existing Site. An existing Bench is not modified unless the operator
explicitly sets `AGENCY_RESUME_BENCH=1` after reviewing its state and starting its configured
Redis services; mismatched app commits remain refused. Existing Sites are only inspected unless
the explicit `AGENCY_APPLY_CRM_SETTINGS=1` settings update is requested.

### ERPNext Company and CRM settings

A new ERPNext Site does not have a Company until its setup wizard is completed. The script does not
invent a Company name or create business master data. The first pass provisions the Bench, Site and
apps successfully while leaving CRM integration settings pending; it does not return an error merely
because ERPNext's setup wizard has not created a Company yet. Start the Bench, complete ERPNext's
setup wizard, and then apply the approved CRM integration settings:

```bash
export AGENCY_ERPNext_COMPANY='the-exact-existing-company-name'
export AGENCY_APPLY_CRM_SETTINGS=1
bash deploy/agency-site/provision.sh
```

This saves the upstream singleton `ERPNext CRM Settings` through Frappe's normal document lifecycle
and verifies the selected Company exists first. It sets `enabled=1`,
`create_customer_on_status_change=0`, and `is_erpnext_in_different_site=0`. It does not modify
CRM hooks or implement Customer Lifecycle logic. On an existing Site, the settings write requires
the explicit `AGENCY_APPLY_CRM_SETTINGS=1` opt-in. No database is dropped, overwritten, or
recreated.

The same opt-in step runs in two phases, in a fixed order. **Phase A closes ERPNext's native
Customer-creation gate first**: it reads ERPNext's own `CRM Settings`, refuses a Site whose DocType
or `enable_frappe_crm_data_synchronization` field is missing, clears the gate, saves and commits it
on its own, re-reads the persisted value from the database and aborts unless it is exactly zero.
**Phase B enables the CRM integration only after that confirmation**: it validates the Agency Company,
saves `ERPNext CRM Settings` with `enabled=1`, `create_customer_on_status_change=0` and
`is_erpnext_in_different_site=0`, commits, re-reads every persisted field and aborts on any
mismatch. The order is the control: on an existing Site whose gate was enabled, committing the CRM
integration before the gate would leave an interval in which a Sales Order hook could create a
native Customer - the duplicate this deployment exists to prevent - so the gate is closed, committed
and verified first, and a Site that refuses, drops or loses the gate write never has its CRM
integration enabled at all.

That gate is the control that
actually closes the CRM's native Sales Order and Quotation Customer-creation paths at the pinned
revisions: every native create funnels into `erpnext.crm.frappe_crm_api.create_customer`, whose
`validate_frappe_crm_sync()` throws while the gate is clear, whereas
`create_customer_on_status_change=0` gates only the Deal status-change hook. The gate's pinned
default is already clear; it is written explicitly so the recorded state is deliberate, and the
run refuses to continue if a Site cannot hold it. The operational cost is intentional and
documented: a Sales Order for a Deal the platform never provisioned is refused by the Site
instead of silently creating a Customer, so the operator picks an existing Customer or the
platform provisions one first. The step is idempotent: rerunning it on a correctly configured
Site writes the same values in the same order and changes nothing.

### The dedicated integration account

The origin-claim endpoint is callable only by the Site's configured integration accounts, so the
Agency Site needs a designated integration account before the platform can provision customers on
it. The account is an operator-created record with its own credentials; provisioning and
validation never create or modify user accounts:

1. Create the account on the Site (an enabled Desk/System User) with its own credentials, and
   generate its API key/secret (the user's own API settings, or `bench --site <site> console` and
   `frappe.generate_keys(...)`). The secret goes only to the platform's secret store and to the
   repository secret `FINPLAT_AGENCY_INTEGRATION_TOKEN` used by the self-hosted acceptance job -
   never into the repository, a workflow log, or evidence.
2. Grant it the permissions the claim checks: **Customer write** and **CRM Deal read** (a role set
   that carries both, or role permissions on those DocTypes). The endpoint checks them through
   the framework's own permission machinery and refuses the claim when they are missing.
3. Register it in the Site-side allowlist by rerunning provisioning with the account's username:

```bash
export AGENCY_BENCH_PATH=/srv/frappe/agency-bench
export AGENCY_SITE=agency.example.test
export AGENCY_INTEGRATION_USER=finplat-agency@example.test
bash deploy/agency-site/provision.sh
```

That step verifies the account exists (refusing otherwise - it never creates one), writes
`finance_platform_staging_integration_users: [<account>]` into the Site's `site_config.json`
through the supported `bench set-config --parse` path, re-reads the persisted allowlist, and
re-checks both permissions as the account itself would experience them. A brand-new Site has no
integration account yet, so the first provisioning run leaves this step pending and the follow-up
run completes it. `validate.sh` verifies the account, the allowlist and both permissions on every
run (read-only).

### Real Site validation

Start the Bench web server, then run [validate.sh](validate.sh) with the Site URL, the Company and
the designated integration account:

```bash
export AGENCY_ERPNext_COMPANY='the-exact-existing-company-name'
export AGENCY_INTEGRATION_USER=finplat-agency@example.test
export AGENCY_BASE_URL=http://127.0.0.1:8000
bash deploy/agency-site/validate.sh
```

The read-only validator first verifies the Debian 13 AMD64 host identity and that the Bench path
is outside this repository and has the expected structure. It checks the exact host and Bench
Python patches, Bench CLI, Node, Yarn and MariaDB client versions. It then reads the effective
Bench/Site Redis configuration, verifies the two generated Redis configs and Procfile process
definitions, checks cache/queue/Socket.IO topology, PINGs each required endpoint, checks both
running Redis versions and live persistence settings, and only then verifies all three app Git
SHAs and the Agency Site's installed-app list. Through the live Site database connection it also verifies the MariaDB server version and its
required charset, collation and server settings. It then checks the required CRM DocTypes, Python
imports, CRM Deal and Sales Order event registration, the `/crm` route rule, the exact approved
`ERPNext CRM Settings` values, ERPNext's own `CRM Settings
.enable_frappe_crm_data_synchronization` staying clear (the native Customer-creation gate), and the
required CRM link and platform identity custom fields with their types and unique flags -
`CRM Deal.erpnext_customer`, `Customer.crm_deal`, `Quotation.crm_deal`,
`Customer.platform_crm_organization`, `Customer.platform_crm_contact` and the platform's operation-key
fields - the designated integration account's existence, enabled System User state, Site-side
allowlist entry and its Customer-write and CRM Deal-read permissions - and an HTTP response from
the running CRM route. It is read-only.
It does not create CRM records or mutate customer data, and it never calls the origin-claim
endpoint: a callable endpoint is a prerequisite, not a concurrency result, and only the
self-hosted race test can close that gate.

### What is not locked

The environment is intentionally reported as `partially_locked`. Do not describe it as fully reproducible. Frappe,
ERPNext and CRM the apps ship no lockfile for Python dependencies; Bench resolves declared ranges with a
floating `uv~=0.13.5`. The extension declares no Python dependencies at all, so its content digest
is a complete pin for it. The upstream Bench container recipe installs Yarn without a version, and Debian system package versions float with the distribution repositories. The script
uses the versions recorded in `environment.lock.json` and enforces the JavaScript lockfiles, but
these remaining gaps prevent a claim of bit-for-bit reproducibility.

No live Bench or Site is provisioned by CI. Automated Redis tests use controlled RESP test doubles;
they do not need a Redis daemon. The structural tests check the lock-driven provisioning and
validation contracts. Run the commands above on a disposable Agency host and
retain the command output before declaring the real-Site acceptance gate complete.

## The persistent runtime, operations and recovery

`provision.sh` and `validate.sh` install and verify software; they do not operate a production
service. The operational Agency Bench is a persistent host whose services are managed by the
host's established service manager, and these are the operational prerequisites an operator must
establish there. Each is stated with its current status:

- **Frappe web processes, background workers, the scheduler and Socket.IO**: in development
  `bench start` manages the Procfile processes; a production deployment uses the systemd units
  bench generates (`bench setup production` / `bench setup systemd`): the `bench-web`, worker
  and scheduler units, and the Socket.IO process. *Required host configuration not yet available -
  no Agency host exists to configure.*
- **MariaDB and the two Redis processes**: standalone host services; the Redis pair is
  Bench-managed and validated for exact topology and live health by `runtime_validation.py`
  (read-only). *The checks exist and are machine-tested; the host does not.*
- **Process supervision**: through the host's chosen Supervisor/systemd model - never a second,
  competing process manager started by this repository's scripts. *Required host configuration
  not yet available.*
- **Logs and failure visibility**: the Bench's own logs plus the service manager's unit status;
  the scripts never suppress or rewrite them. Verified in design; not deployed.
- **Backups**: `bench backup` (database) and the Site's `public` and `private` file directories
  must be backed up on the operator's schedule, and the backup retention tested by an actual
  `bench restore` into a scratch Site. *Required host configuration not yet available; no backup
  procedure has been executed on any host.*
- **Recovery**: the documented procedure is `bench restore` plus the file restore, followed by
  the read-only `validate.sh` before the Site is used again. It has not been exercised on a real
  Agency Site.
- **HTTPS and reverse proxy**: required where the deployment is externally reachable (`bench
  setup nginx` and TLS, or the host's own reverse proxy). A loopback-only acceptance run does not
  need it. *Not required for the disposable acceptance topology; required for the persistent
  operational Site.*
- **Credentials and integration-user permissions**: covered by the dedicated integration account
  section above; the secret lives only in the platform's secret store and the repository secret.

### Existing-Site restrictions

`provision.sh` never upgrades an existing Bench or Site, never reinstalls an app that is already
present, never migrates a Site without the explicit authorization the script already demands,
never drops, overwrites or recreates a database, and never touches a customer Site. An existing
Site whose apps mismatch the lock is refused with instructions, not repaired. There is no
automated migration path to a future lock version: moving the Agency stack forward is an
operator-planned operation with a backup taken first.

### Bench readiness, Site readiness and production acceptance are different claims

1. **The Bench host is provisioned**: the exact locked host/runtime versions, apps at the exact
   commits, Redis topology healthy. `provision.sh` plus its output evidence establishes this.
2. **The Agency Site is installed and validated**: the Site exists with the locked apps, the
   ERPNext setup completed with the approved Company, the native gate closed, the CRM settings
   effective, the extension installed and the integration account configured and verified.
   `validate.sh` passing establishes this.
3. **The disposable Site can execute the real atomic-origin test**: the guarded self-hosted
   workflow run with both attestations, whose evidence artifact proves the two-connection race,
   the HTTP endpoint and the cleanup. This closes the origin-race acceptance gate.
4. **The operational Agency Site is accepted for real business operations**: requires 1 and 2 on
   the persistent Site, plus the persistent runtime, backups, recovery and access controls above.

A successful disposable test (3) does not prove (4). None of 1-4 has been executed on this
repository's environment; the workflow, scripts, guards and documentation exist and are
machine-tested, and the exact missing prerequisite is the authorized persistent Agency host
itself.

## Customer Sites stay independent

The customer-side extension declares Frappe and ERPNext support as `>=15.0.0,<17.0.0` in
`site_extension/pyproject.toml`. This is not an instruction to upgrade customers to Frappe 16.
Each customer retains its own supported version, Site URL, credentials and adapter configuration.
Never apply the Agency Site lock to a customer Site.

## Adapter compatibility boundary

`tests/contracts/test_agency_stack_v16_compatibility.py` locks and checks:

- CRM required DocTypes, opportunity identity field and no-submit policy.
- Frappe resource API routes and ERPNext v2 submit/count adapter routes.
- The ERPNext 16 GL Entry field schema requested by the finance adapter.
- The GL and precision source provenance at the v16 pins.

`tests/contracts/test_agency_environment_lock.py` checks the environment lock against the app lock:
that every entry is exact and carries a digest or commit where one exists, that the versions satisfy
the constraints the pinned applications declare, and that each unresolved dependency gap is declared
with its effect.

These are source-contract and mock-transport checks. They do not prove that a real Agency Site has
been provisioned, the apps installed, or a live financial document posted, and they do not prove that
a Bench built from this lock will resolve the same Python dependencies twice. Run acceptance on a
disposable real Bench/Site before production rollout.

The existing Frappe 15 staging verifier under `deploy/staging/` remains a separate staging path.
