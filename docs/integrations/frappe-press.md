# Frappe Press integration contract

Upstream: `frappe/press`, reviewed at commit `f8fd8382f5e10ab9a50f1d3f56d161ff3375da46`
(default branch `develop`), licence AGPL-3.0. Consumed over its API, deployed unmodified.

## Role in the platform

Press owns ERPNext Site infrastructure: site creation, bench management, app deployment and
updates, backups, restore and monitoring. The platform coordinates provisioning through Press and
records the mapping. It does not manage benches, servers or databases itself.

## What was verified in the source

| Fact | Where |
| --- | --- |
| Whitelisted site lifecycle methods, including creation | `press/api/site.py` (`@frappe.whitelist() def new(site)`, `def jobs`, `def job`, `def running_jobs`, `def backup_history`) |
| Internal creation path, including private-bench creation | `press/api/site.py` (`_new`, `create_site_on_private_bench`, `_is_plan_allowed_on_server`, `validate_plan`) |
| Bench management API | `press/api/bench.py` (`new(bench)`, `get`, `all`, `exists`, `bench_tags`) |
| Site doctype with backup, pool and SaaS helpers | `press/press/doctype/site/{site.py,backups.py,pool.py,saas_site.py,erpnext_site.py,site.json}` |
| Licence is AGPL-3.0 | `license.txt` |

## Contract implemented by this platform

Base URL `FINPLAT_FRAPPE_PRESS__BASE_URL`. Auth: `Authorization: token <api_key>:<api_secret>`.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Create a Site | `POST /api/method/press.api.site.new` with `{"site": "<name>"}` | Provision a customer's Site |
| Read Site state | `GET /api/resource/Site/<name>` | Confirm the Site exists, its plan and status |
| List backup history | `POST /api/method/press.api.site.backup_history` with `{"name": "<site>"}` | Evidence that a backup policy is running |
| Read a job | `POST /api/method/press.api.site.job` with `{"job": "<name>"}` | Follow an asynchronous provisioning job |

Provisioning is asynchronous: the platform records the job reference and treats the Site as
provisioned only when a read-back shows it in a serving state.

## Boundary

Press state is Press's. The platform stores `site_name`, `site_url`, `plan_reference`,
`secret_path` and `press_job_id`, all marked derived, plus the customer binding. The platform does
not store bench names, server assignments, database names or deployment state.

## Role boundary and licence

Press is **internal infrastructure for the platform's operations team only**. Customers see our
portal, never Press's UI, and the platform reaches Press through its API without modifying its code
(ADR-0008).

Press is AGPL-3.0. AGPL section 13 concerns offering the Corresponding Source to users who interact
with a **modified** version remotely over a network. Running unmodified Press as an internal service
does not by itself create an obligation to publish its source merely because it is reachable over a
network. That reading covers exactly this deployment shape and nothing more: modifying Press,
distributing it, or exposing it to customers each needs separate legal review before it happens.

## Gaps and unverified areas

- No Press instance exists in this bootstrap; nothing was executed against Press.
- `press.api.site.new` performs plan and server validation whose inputs (plan names, server groups)
  are installation-specific. The adapter sends only a site name and lets Press apply defaults; the
  real call shape must be confirmed against a running Press.
- Whether Press's own team/organisation model can express "one customer = one isolated Site with
  independent backup policy" was inspected only at the doctype level. This is an open question that
  blocks relying on Press for customer isolation evidence.
