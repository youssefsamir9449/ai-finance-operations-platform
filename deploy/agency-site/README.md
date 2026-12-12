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

These are source-contract and mock-transport checks. They do not prove that a real Agency Site has
been provisioned, the apps installed, or a live financial document posted. Run acceptance on a
disposable real Bench/Site before production rollout.

The existing Frappe 15 staging verifier under `deploy/staging/` remains a separate staging path.
