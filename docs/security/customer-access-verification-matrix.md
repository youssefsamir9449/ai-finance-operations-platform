# Customer direct access: verification matrix

Companion to ADR-0010. Everything here is **design-only** until a real customer Site exists. No
customer has logged in, no permission set has been configured, and nothing in this document is a
claim that a control works.

## Permission mechanisms verified in the pinned source

Read at `frappe/frappe` commit `fcf94125c523f1eecbd84f5fa4d59233a096b2b9` (`17.0.0-dev`, MIT) and
`frappe/erpnext` commit `58f9eef4af9a05a9a37e20d095716f0da49e7edf`. Verified means the code path was
read; it does not mean it was exercised.

| Mechanism | Where | What it actually does | Sufficient alone? |
| --- | --- | --- | --- |
| Role permissions per DocType and permission type | `frappe/permissions.py::has_permission`, `get_role_permissions`; ptypes include `read`, `write`, `create`, `submit`, `cancel`, `delete`, `amend`, `report`, `export`, `print`, `email`, `share`, `import` | Resolves the caller's roles into per-DocType rights. `submit` is a distinct ptype and requires `meta.is_submittable` | Yes for "cannot submit" **if** no role granted to the customer carries `submit`/`cancel`. Must be configured and verified, not assumed |
| Company restriction per user | `User Permission` doctype (`allow`, `for_value`, `applicable_for`, `apply_to_all_doctypes`, `hide_descendants`) applied by `frappe/permissions.py::has_user_permission` | Restricts documents whose link field matches the allowed value. `allow = "Company"`, `for_value = <company>` is the mechanism for limiting a user to one Company inside a multi-Company Site | Only when configured for every doctype that matters, and when strict mode (`System Settings.apply_strict_user_permissions`) is set deliberately. Without configuration, a user sees every Company |
| Document-level access | `has_user_permission` (strict), `if_owner` role permissions, document sharing (`share` ptype, disabled by `disable_document_sharing`) | Per-document restrictions and owner-scoped rights | Partially. `if_owner` is coarse; per-document sharing is a grant, not a restriction |
| Report access | `frappe/core/doctype/report/report.py::is_permitted(user)` | Report-level role check | Yes for standard reports, provided every report the customer can see is role-scoped. Report *contents* still depend on DocType permissions |
| File and attachment access | `frappe/core/doctype/file/file.py`: `is_private`, `attached_to_doctype/name`, `check_permission("read")`, `has_permission(File, "read")` for private files | Private files are permission-checked on read; public files are not | Yes for private files. Public files are reachable by URL and must not hold customer documents |
| API authentication | `frappe/auth.py`: `Authorization` header parsing, `validate_auth_via_api_keys`, OAuth bearer token path | API key/secret or OAuth token resolves to a **User**, so the same role and User Permission checks apply to API calls | Yes: an API call is not a way around permissions. It *is* a way around the gateway, which is the next row |
| Submit and cancel enforcement | `frappe/model/document.py` (`check_permission` on document actions), `frappe/api/v2.py::execute_doc_method` (`doc.check_permission(PERMISSION_MAP[method])`) | Document actions check the corresponding ptype server-side, on UI and API paths alike | Yes, as a permission check. It does not distinguish "posted by our workflow" from "posted manually" |
| User disabling and session revocation | `frappe/core/doctype/user/user.py` (`enabled` change → `clear_sessions(user, force=True)`), `frappe/sessions.py::clear_sessions`, `delete_session` | Disabling a user clears their sessions | Yes for session revocation. It does not revoke a leaked API key held by that user; that requires rotating or removing the key |

### Where the default model is not enough

1. **No distinction between workflow postings and manual postings.** Frappe's permission layer cannot
   tell them apart. The platform's approval authority is only authoritative for transactions that go
   through the platform; anything a human posts directly is outside it until reconciliation exists.
   The platform's own service account is the only submit credential the platform controls, and it
   submits only documents the platform created and a human approved against an exact canonical payload,
   claimed for one posting operation and revalidated at the submission boundary (Phase 1). A human
   holding submit rights is the case this row is about, and that is what Gate C withholds. None of this
   is verified against a real Site: it is mock-level evidence about platform controls.
2. **Company restriction is opt-in per doctype.** `User Permission` with `apply_to_all_doctypes` and
   strict mode must be configured deliberately; a new DocType added later can widen visibility
   silently.
3. **The gateway does not protect the UI path.** Every control in `security/context.py` applies to
   platform calls. A customer's browser talks to ERPNext directly, so ERPNext's own permission layer
   is the only control on that path.
4. **Public files bypass document permissions.** Only private files are checked.

## The ten acceptance tests

Every row is **design-only**. None has been executed; there is no Site, no user and no customer.

| # | Acceptance test | Enforcing mechanism (planned) | Status |
| --- | --- | --- | --- |
| 1 | Customer A logs into their own Site | Individual ERPNext account on A's Site, HTTPS, customer-specific URL | design-only |
| 2 | Customer A cannot access customer B's Site | Separate Site and database, separate user store, separate URL; no shared credentials | design-only |
| 3 | Customer A cannot see an unauthorized Company inside the same Site | `User Permission` on `Company` for every relevant DocType, strict mode, verified per doctype | design-only |
| 4 | Customer A can view permitted records and reports | Read role permissions plus report-level roles (`Report.is_permitted`) | design-only |
| 5 | Customer A cannot retrieve unauthorized private attachments | Private files only; `File.check_permission("read")`; no public URLs for customer documents | design-only |
| 6 | Customer A cannot submit or post under the read-only role | No `submit`/`cancel`/`create`/`write` ptype on any customer role; verified in the UI **and** through the API | design-only |
| 7 | Customer A cannot gain privileges by calling the API directly | API keys resolve to a User, so role and User Permission checks apply; test both `/api/resource` and `/api/v2` | design-only |
| 8 | The service account performs only its authorized operations | Per-customer API credentials in OpenBao, minimal role, gateway scope checks | design-only (gateway scope checks exist in code and are unit tested; the ERPNext-side role is not configured) |
| 9 | Revoking a user stops access | Disable the user (clears sessions) and rotate or remove any API key they hold | design-only |
| 10 | Agents cannot use customer human credentials or reach another customer's Site | Agents hold no ERPNext credentials; tool scopes are minted per run for one Site; no browser access | design-only (scope minting unit tested, no live path) |

## What "verified" will mean

A row moves from design-only to verified only when, on a real Site, the test was executed, the
observed result recorded, and the evidence attached to the process instance that produced it. Until
then this document and ADR-0010 say design-only, and no customer is onboarded.
