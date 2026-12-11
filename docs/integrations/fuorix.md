# Fuorix integration contract

Upstream: `ahmadshahzadl/agency-ops` ("Fuorix"), reviewed at commit
`4237e223377564f1bc3fbbc4e944d259ea48608d` (default branch `main`), licence GPL-3.0.
Consumed over its HTTP API. No source code copied.

## Role in the platform

Fuorix is the agency's operational system: leads, customers and contacts, quotations, agreements,
service projects and milestones, operational tasks, staff and teams, time tracking, the client
portal, and operational billing for agency services. The platform reads what it needs and creates
operational tasks. It never mirrors Fuorix records and never writes accounting data into Fuorix.

## What was verified in the source

| Fact | Where |
| --- | --- |
| FastAPI application with a versioned router tree | `backend/app/main.py` (imports 36 routers under `app.api.v1`) |
| JWT bearer authentication, access + refresh tokens, token versioning | `backend/app/api/v1/auth.py` (`POST /login`, `POST /refresh`, `POST /logout`), `backend/app/api/deps.py::get_current_user`, `app/core/security.py::decode_token`, `token_version_matches` |
| Connector (MCP) tokens are restricted to an allowlist of routes, default closed | `backend/app/core/mcp_policy.py`, enforced in `deps.py::_enforce_connector` |
| Role-based access with row-level scoping (Admin, Manager, Employee, QA, Client) | `backend/app/models/user.py`, `role.py`, README "RBAC" section |
| Finance records are operational billing, not a ledger | `backend/app/models/finance.py` (`Invoice`, `InvoiceItem`, `Payment`, `Expense`; `Numeric(14,2)`, status `draft/sent/paid/overdue`) |
| Client, project, task, quote and agreement CRUD endpoints | `backend/app/api/v1/{clients,projects,tasks,quotes,agreements}.py` |
| A thin MCP server that calls the REST API as the signed-in user | `mcp/server.py` (module docstring: "This process is a thin API client") |
| A substantial backend test suite | `backend/tests/` (includes `test_finance_integrity.py`, `test_money_visibility.py`, `test_permissions.py`) |

## Contract implemented by this platform

Base URL `FINPLAT_FUORIX__BASE_URL`; all paths under `/api/v1`.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Authenticate a service user | `POST /auth/login` | Obtain an access token for a scoped service account |
| Read a customer | `GET /clients/{client_id}` | Resolve the Fuorix client behind a platform customer |
| List a customer's projects | `GET /projects` | Find the service project an engagement runs under |
| Create an operational task | `POST /tasks` | Ask a human to act (for example, request a corrected invoice) |
| Read a task | `GET /tasks/{task_id}` | Confirm the task exists before referencing it |

Authentication: `Authorization: Bearer <access token>` obtained from `/auth/login` with a dedicated
service user. The service user holds the narrowest role that permits the operations above; the
platform never uses an admin account. Tokens are held in `SecretStr`, refreshed on 401 once, and
never logged.

## Behaviour the platform must respect

- Fuorix enforces its own RBAC and row scoping; a platform call succeeds only within the service
  user's role. A denial is a permanent error, not something to retry.
- `POST /tasks` is a write without a native idempotency key. The platform derives an idempotency key
  from (customer, process instance, step) and checks for an existing open task with the same
  reference before creating a second one. Residual race documented in the adapter.
- Deletes are never called. The platform does not delete Fuorix records.
- The platform does not call `/finance/*` writes: Fuorix billing is Fuorix's, and the agency's
  statutory accounting is in the agency's own ERPNext Site.

## Gaps and unverified areas

- No dedicated machine-to-machine credential was found in the reviewed source: authentication is a
  user login producing a JWT. A long-lived service identity (or a documented API-key mechanism) is
  an open question for Fuorix. Until it exists, the platform stores a service-user credential in
  OpenBao and refreshes it, which is a workaround, not a design.
- Webhooks: `backend/app/api/v1/webhooks.py` implements a Calendly receiver; there is no general
  outbound event stream the platform can subscribe to. Fuorix-side change detection therefore needs
  polling or a future feature. Recorded as a gap.
- Rate limits: `backend/app/core/rate_limit.py` exists but the published limits for API clients were
  not established from the source.

## Adapter

`src/finance_platform/integrations/fuorix/client.py`. Read-mostly; the only write is operational
task creation. Contract tests in `tests/contracts/test_fuorix_adapter.py` cover timeout, 401
refresh, 403 permanent failure, duplicate task creation and 5xx retry.
