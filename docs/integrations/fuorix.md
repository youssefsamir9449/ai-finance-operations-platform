# Fuorix integration contract

Upstream: `ahmadshahzadl/agency-ops` ("Fuorix"), reviewed at commit
`4237e223377564f1bc3fbbc4e944d259ea48608d` (default branch `main`), licence GPL-3.0.
Consumed over its HTTP API. No source code copied.

## Role in the platform

Fuorix is the agency's operational system: leads, customers and contacts, quotations, agreements,
service projects and milestones, operational tasks, staff and teams, time tracking, the client
portal, and operational billing for agency services. The platform reads what it needs and creates
operational tasks. It never mirrors Fuorix records and never writes accounting data into Fuorix.

## Authentication: one mechanism

Fuorix authenticates **users** with email and password and issues an access token and a refresh
token (`backend/app/api/v1/auth.py`: `POST /login`, `POST /refresh`, `POST /logout`; response shape
`Token{access_token, refresh_token, token_type}` in `backend/app/schemas/auth.py`). There is no
machine-credential type in the reviewed source.

The platform therefore uses **one dedicated Fuorix service account** — a user account created for
the platform alone, never an employee's account and never an administrator:

| Aspect | What it is |
| --- | --- |
| Identity | `svc-platform@<agency-domain>`, one account, owned by the platform's operations team |
| Role | The narrowest role that can read clients, projects and tasks and create operational tasks. No finance module, no expenses, no user or role administration, no credentials vault, no email sending |
| Where the credentials live | OpenBao, `secret/data/platform/fuorix`, fields `email` and `password` |
| Where they are configured | `FINPLAT_FUORIX__SERVICE_EMAIL`, `FINPLAT_FUORIX__SERVICE_PASSWORD` (local development only) |
| Where tokens live | Memory, for the lifetime of the client. Never written to disk, never logged, never in a prompt |
| Rotation | Rotate the service account password in Fuorix, write a new version to OpenBao, restart the adapter. No code change |

### Token lifecycle, as implemented

1. On the first call the client logs in with the service account (`POST /api/v1/auth/login`).
2. It reads the access token's `exp` claim (without verifying the signature — this is only used to
   schedule a refresh) and refreshes when the token is within 30 seconds of expiry
   (`POST /api/v1/auth/refresh` with `refresh_token`).
3. A `401` on any call triggers **exactly one** re-authentication: refresh first, then a fresh login
   if the refresh token is no longer accepted. The original call is then retried once.
4. A `403` is a permission the service account does not hold. It is refused immediately and never
   retried, because retrying cannot grant a permission.
5. If the account is revoked or the password is wrong, login fails and the client raises
   `AuthenticationError` without looping (a re-entrant re-auth attempt is refused).

This behaviour lives in `integrations/fuorix/client.py` and `integrations/base.py` (the
`_reauth()` hook). Configuration, adapter and this document describe the same mechanism.

## What was verified in the source

| Fact | Where |
| --- | --- |
| FastAPI application with a versioned router tree | `backend/app/main.py` (imports 36 routers under `app.api.v1`) |
| Email/password login returning an access and a refresh token | `backend/app/api/v1/auth.py`, `backend/app/schemas/auth.py` (`LoginRequest`, `RefreshRequest`, `Token`) |
| Refresh endpoint and refresh-token validation | `backend/app/api/v1/auth.py:104`, `backend/app/services/auth_service.py::refresh_access_token` |
| Token versioning revokes every session on password reset | `backend/app/api/v1/auth.py` (`token_version` increment), `deps.py::get_current_user` |
| Connector (MCP) tokens are restricted to an allowlist of routes, default closed | `backend/app/core/mcp_policy.py` |
| Role-based access with row-level scoping (Admin, Manager, Employee, QA, Client) | `backend/app/models/user.py`, `role.py`, README "RBAC" |
| Finance records are operational billing, not a ledger | `backend/app/models/finance.py` (`Invoice`, `InvoiceItem`, `Payment`, `Expense`) |
| Client, project, task, quote and agreement endpoints | `backend/app/api/v1/{clients,projects,tasks,quotes,agreements}.py` |
| A thin MCP server that calls the REST API as the signed-in user | `mcp/server.py` |
| A substantial backend test suite | `backend/tests/` (includes `test_finance_integrity.py`, `test_permissions.py`) |

## Contract implemented by this platform

Base URL `FINPLAT_FUORIX__BASE_URL`; paths under `/api/v1`.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Authenticate the service account | `POST /auth/login` | Obtain access and refresh tokens |
| Refresh | `POST /auth/refresh` | Extend a session before expiry |
| Read a customer | `GET /clients/{client_id}` | Resolve the Fuorix client behind a platform customer |
| List projects | `GET /projects` | Find the service project an engagement runs under |
| Read a task | `GET /tasks/{task_id}` | Confirm a task exists before referencing it |
| Search tasks | `GET /tasks?project_id=&search=` | Idempotency check before creating a task |
| Create an operational task | `POST /tasks` | Ask a human to act (for example, request a corrected invoice) |

`POST /tasks` is the only write. The platform never calls Fuorix's finance writes, never deletes
anything, and never touches users, roles, teams or the credentials vault.

## Behaviour the platform must respect

- Fuorix enforces its own RBAC and row scoping; a call succeeds only within the service account's
  role. A denial is permanent.
- `POST /tasks` has no native idempotency key, so the platform searches for an existing open task
  with the same process reference before creating one. Residual race documented in the adapter.
- Deletes are never called.

## Gaps and unverified areas

- **No machine credential upstream.** A service user account is a workaround: it is a real user
  row in Fuorix, subject to password policy and to being disabled like any user. A purpose-built
  API credential (scoped token or service principal) is the correct long-term shape and is a gap to
  raise upstream. Until then, the service account is locked down by role, owned by operations, and
  its password rotates on a schedule.
- **No outbound event stream.** `backend/app/api/v1/webhooks.py` implements a Calendly receiver
  only. Change detection needs polling or a future Fuorix feature.
- **Rate limits** exist in the source (`backend/app/core/rate_limit.py`) but the published limits
  for API clients were not established.
- **No live instance** was exercised. Every Fuorix call in the tests is served by a mocked
  transport (`tests/contracts/test_fuorix_adapter.py`).

## Adapter

`src/finance_platform/integrations/fuorix/client.py`. Read-mostly; the only write is operational
task creation. Contract tests cover: first-call authentication, proactive refresh from the token's
`exp`, refresh-then-retry on `401`, fallback to a fresh login when the refresh token is stale, a
revoked account failing closed without looping, and a `403` refused without retry.
