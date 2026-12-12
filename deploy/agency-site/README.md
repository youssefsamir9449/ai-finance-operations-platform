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

## Create a reproducible Agency Bench

Use a clean host/virtual machine with Python 3.14 and the database/cache prerequisites required by
Frappe Bench. These commands prepare the app source and install the three apps on **one Agency Site**.
They do not provision secrets or configure production credentials.

```bash
bench init --python python3.14 --frappe-branch version-16 agency-bench
git -C agency-bench/apps/frappe checkout --detach 314dec450f578db4f4cd1987b152563648b32010
cd agency-bench
bench get-app --branch version-16 https://github.com/frappe/erpnext.git
git -C apps/erpnext checkout --detach 316a03a7b660b672b40f23c75c920128a924669e
bench get-app --branch v16.8.0 https://github.com/frappe/crm.git
git -C apps/crm checkout --detach b625726a5a02a1610c8e4d79ddc907a5a7220638
bench setup requirements
bench build
bench new-site agency.example.test
bench --site agency.example.test install-app erpnext
bench --site agency.example.test install-app crm
bench --site agency.example.test migrate
```

CRM and ERPNext are installed on the same Agency Site because CRM 16.8.0 includes ERPNext hooks
and DocType events. Do not split them across Sites.

Verify the sources with `git -C apps/{frappe,erpnext,crm} rev-parse HEAD`; each must match the
40-character SHA in the lock. Do not deploy from moving refs alone.

Verify the environment against [environment.lock.json](environment.lock.json) before installing
anything on top of it:

```bash
python3 --version                 # CPython 3.14.11
bench --version                   # 5.31.1
mariadb --version                 # 11.8.10
redis-server --version            # 8.6.10
node --version                    # v24.24.0
yarn --version                    # 1.22.22
docker inspect --format '{{index .RepoDigests 0}}' mariadb:11.8.10   # ...@sha256:f9c8e149…fc24
docker inspect --format '{{index .RepoDigests 0}}' redis:8.6.10-alpine  # ...@sha256:5624857f…6ab22
```

Verify the JavaScript dependency locks are the ones the pins carry, and that they are actually
enforced:

```bash
for app in frappe erpnext crm; do
  git -C agency-bench/apps/$app rev-parse HEAD
  head -3 agency-bench/apps/$app/yarn.lock    # must say: yarn lockfile v1
done
bench setup requirements                      # installs each app's pyproject dependencies with uv
```

`yarn install --frozen-lockfile` fails on a lockfile that does not match `package.json`, which is the
point: a drifted JavaScript lock is visible instead of silently resolved. Python dependencies have
no such lock upstream, which is why the lock records them as unresolved rather than pretending
otherwise.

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
