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

Frappe 16.65.0 satisfies the declared dependency ranges of ERPNext 16.63.0 and CRM 16.8.0.
The shared Bench must use Python 3.14 because the pinned Frappe source requires
`>=3.14,<3.15`.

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
| MariaDB | 11.8.10, `sha256:f9c8e149…fc24` | the 11.8 line the pinned Frappe source tests against |
| Redis | 8.6.10, `sha256:5624857f…6ab22` | the 8.6 line the upstream container definition pins |
| Node.js | 24.24.0 | the pinned Frappe `package.json` requires `>=24` |
| Yarn | 1.22.22 (classic) | the three pinned apps ship a v1 `yarn.lock` |
| Operating system | Debian 13 (trixie) slim, linux/amd64 | upstream's own Bench container recipe |

The whole repository is on one Python line: the finance platform declares the same `>=3.14,<3.15` as
the Bench, and `.python-version` pins 3.14. The platform is deployed separately from the Bench, but not
on a different interpreter.

### What is not locked

Frappe, ERPNext and CRM declare their Python dependencies as ranges and ship no lockfile, so the
resolved set floats inside those ranges; bench resolves it with `uv~=0.13.5`, which is itself a
range. Upstream installs Yarn without a version. The Debian base image and the distribution packages
are named without versions. `environment.lock.json` lists each of these under `unresolved` with its
effect. Do not describe an installation as fully reproducible while those entries are there.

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

The script checks CPython 3.14.11, Bench 5.31.1, Node 24.24.0, Yarn 1.22.22, the MariaDB client and
server (11.8.10, `utf8mb4`, `utf8mb4_unicode_ci`,
`skip_character_set_client_handshake=ON`, and `innodb_snapshot_isolation=OFF`), and the Redis server binary (8.6.10). The Bench is created
outside this repository, so upstream source never enters the platform tree.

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
these operations against an existing Site. Existing Bench checkouts with mismatched commits are
refused; existing Sites are only inspected unless an explicit settings update is requested.

### ERPNext Company and CRM settings

A new ERPNext Site does not have a Company until its setup wizard is completed. The script does not
invent a Company name or create business master data. The first pass therefore leaves the Site and
apps installed but exits with status 3 when no Company has been configured. Start the Bench, complete
ERPNext's setup wizard, and then apply the approved CRM integration settings:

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

### Real Site validation

Start the Bench web server, then run [validate.sh](validate.sh) with the Site URL and Company:

```bash
export AGENCY_ERPNext_COMPANY='the-exact-existing-company-name'
export AGENCY_BASE_URL=http://127.0.0.1:8000
bash deploy/agency-site/validate.sh
```

The validator first verifies that the Bench path is outside this repository and has the expected
Bench structure. It checks the exact host and Bench Python patches, Bench CLI, Node, Yarn, MariaDB
client and Redis versions, then verifies all three app Git SHAs and the Agency Site's installed-app
list. Through the live Site database connection it also verifies the MariaDB server version and its
required charset, collation and server settings. It then checks the required CRM DocTypes, Python
imports, CRM Deal event registration, the `/crm` route rule, the exact approved `ERPNext CRM Settings`
values, and an HTTP response from the running CRM route. It is read-only.
It does not create CRM records or mutate customer data.

### What is not locked

The environment is intentionally reported as `partially_locked`. Do not describe it as fully reproducible. Frappe,
ERPNext and CRM the apps ship no lockfile for Python dependencies; Bench resolves declared ranges with a
floating `uv~=0.13.5`. The upstream container installs Yarn without a version, and the Debian base image has
no digest here, and system package versions float with the distribution repositories. The script
uses the versions recorded in `environment.lock.json` and enforces the JavaScript lockfiles, but
these remaining gaps prevent a claim of bit-for-bit reproducibility.

No live Bench or Site is provisioned by CI. The structural tests only check the lock-driven
provisioning and validation contracts. Run the commands above on a disposable Agency host and
retain the command output before declaring the real-Site acceptance gate complete.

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
