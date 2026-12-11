# Staging Site extension

`finance_platform_staging` is the Frappe app the deployment kit installs on a staging Site so the
Site-dependent gates (A18, C10, C11, C12) can be verified against that Site rather than against a mock.

**Nothing in this repository installs it.** Installing it needs a Frappe bench on the staging host:

```bash
bench --site staging.example.test install-app finance_platform_staging
bench --site staging.example.test migrate
```

What it is:

- `hooks.py` - no fixtures, no scheduler, no DocType. It changes no schema, so removing it leaves the
  Site as it was.
- `api.py` - the whitelisted methods the kit calls. The read-only ones answer questions; `install`,
  `remove` and `ensure_permissions` converge the version record and the integration users' roles.

What it deliberately does not do:

- It never assigns `System Manager` or `Administrator`: `ASSIGNABLE_ROLES` is an allowlist, and a
  request for anything outside it raises.
- It creates and submits no financial document. The C10, C11 and C12 methods are evidence endpoints: a
  staging run posts through the platform's own workflow, and these methods read the result back.

The kit treats the extension as absent until a Site reports it in `frappe.utils.change_log.get_versions`,
which is why `preflight` fails on a Site where it is not installed.
