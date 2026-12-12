# Staging Site extension

`finance_platform_staging` is the Frappe app the deployment kit checks on a staging Site so the
Site-dependent gates (A18, C10, C11, C12) can be verified against that Site rather than against a mock.

**Nothing in this repository installs it, and it cannot install itself.** A Site API call cannot put
Python on a bench, so installing it is an operator step on the staging host:

```bash
bench --site staging.example.test get-app /path/to/finance_platform_staging
bench --site staging.example.test install-app finance_platform_staging
bench --site staging.example.test migrate
```

`deploy` verifies that the app is present at the declared version and, when it is not, refuses and prints
those commands. There is no `install` or `remove` method: an endpoint that claimed to install the app
would be a mock of a capability the framework does not have.

What it is:

- `hooks.py` - no fixtures, no scheduler, no DocType. It changes no schema, so removing it leaves the
  Site as it was.
- `api.py` - the whitelisted methods the kit calls. `version`, `user_roles`, `company_permissions`,
  `isolation` and `user_state` answer questions. `apply_permissions` and `restore_state` converge the
  integration users' roles and Company permissions, and `restore_state` puts back the snapshot the
  journal captured.

Every method checks the session's authority before it answers. A caller knowing a method name is not
authorization, and the check is the Site's own, not a flag the caller passes.

What it deliberately does not do:

- It never assigns `System Manager` or `Administrator`: `ASSIGNABLE_ROLES` is an allowlist, and a
  request for anything outside it raises.
- It creates and submits no financial document. `C10`, `C11` and `C12` read the result of a posting that
  a staging run made through the platform's own workflow. A method that posted on request would let the
  kit manufacture the evidence it is supposed to check.

The kit treats the extension as absent until a Site reports it in `frappe.utils.change_log.get_versions`,
which is why `preflight` fails on a Site where it is not installed.

The kit's assumptions about a real Site - the Frappe major, the installed version, the precision method's
answer shape, the count and paged-read endpoints, and that a posted voucher's GL entries can be read - are
asserted in `tests/integration/test_frappe_site_contract.py`. Those tests are marked `live` and skip
unless a Site is configured, so they prove nothing in this repository; they are the check to run on the
staging host before a gate status is believed.
