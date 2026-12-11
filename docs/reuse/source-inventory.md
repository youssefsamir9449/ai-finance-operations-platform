# Source repository inventory

Every repository below was cloned at its default branch and pinned to the exact commit shown.
"Verified" means the fact was read in the checked-out source at that commit, not taken from a
README. Shallow clones (`--depth 1`, tree-only for the largest repositories) were used; the SHA is
the tip of the default branch at review time (2026-12-11).

| # | Repository | Role | Default branch | Pinned commit | Licence | Language |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `ahmadshahzadl/agency-ops` (Fuorix) | Agency operations — **retired, see ADR-0015** | `main` | `4237e223377564f1bc3fbbc4e944d259ea48608d` | GPL-3.0 | Python / TypeScript |
| 2 | `euron-sde-team/euron-open-agent-os` | Agent runtime | `main` | `5b5545edb03871171eaaa1dc78fed252e7c5cf87` | MIT | Python / TypeScript |
| 3 | `frappe/erpnext` | Accounting system of record | `develop` | `58f9eef4af9a05a9a37e20d095716f0da49e7edf` | GPL-3.0 | Python |
| 4 | `frappe/press` | Site infrastructure | `develop` | `f8fd8382f5e10ab9a50f1d3f56d161ff3375da46` | AGPL-3.0 | Python |
| 5 | `temporalio/temporal` | Process engine | `main` | `16fab0b0b03fe213cb1aa4a107643c52a52395e4` | MIT | Go |
| 6 | `docling-project/docling` | Document extraction | `main` | `b7d528cc60cfd43866ffe592d7de0eb7e258e50d` | MIT | Python |
| 7 | `badhope/moneyhelper` | Finance logic candidates | `main` | `528ede1772d627076ec5190f5812059e164fd844` | MIT | Python / TypeScript |
| 8 | `alihdrndm/ledgic` | AP logic candidates | `main` | `9b7e63791fcbd2c7e794b625b642e0850c7c4f37` | MIT | Python / TypeScript |
| 9 | `openbao/openbao` | Secrets | `main` | `c04f585653d7bf9769b7c7c39487239b86f107f8` | MPL-2.0 | Go |
| 10 | `seaweedfs/seaweedfs` | Optional object storage | `master` | `cce38ad8752f127a54bd5b98ec7c98b25ee87be1` | Apache-2.0 | Go |
| 11 | `langfuse/langfuse` | Optional LLM traces | `main` | `7960405b5ccea0da2dd41272f317ee71d3143502` | MIT + separate `ee/` terms | TypeScript |
| 12 | `youssefsamir9449/ai-finance-operations-company` | Previous implementation, reference only | `main` | `412d7e89e177bb4bb3d100a177e68a8e80dc6` | none declared | Python / TypeScript |
| 13 | `frappe/frappe` | The HTTP API and permission layer under ERPNext | `develop` | `fcf94125c523f1eecbd84f5fa4d59233a096b2b9` | MIT | Python |

## What was inspected, per repository

### 1. Fuorix (`ahmadshahzadl/agency-ops`) — GPL-3.0 — **evaluated, then retired**

Retired from the selected architecture by ADR-0015. This entry is kept as the record of what was
read when the dependency was considered, because it is the evidence behind the capability comparison
in ADR-0014 and the decision to replace it with Frappe CRM and the agency's own ERPNext. Nothing
here is an active dependency, and no Fuorix code was ever copied into this repository.

- `backend/app/main.py`: FastAPI app, 36 routers mounted under `app.api.v1`.
- `backend/app/api/v1/*.py`: `auth`, `clients`, `projects`, `tasks`, `quotes`, `agreements`,
  `finance`, `portal`, `webhooks`, `credentials`, `integrations`, `roles`, `teams`, `time_entries`.
- `backend/app/api/deps.py`: `get_current_user`, JWT decode, token-version revocation, connector
  enforcement.
- `backend/app/core/mcp_policy.py`: default-closed allowlist of routes a connector token may reach.
- `backend/app/models/finance.py`: `Invoice`, `InvoiceItem`, `Payment`, `Expense`, `Numeric(14,2)`.
- `mcp/server.py`: a thin MCP server that calls the REST API as the signed-in user.
- `backend/tests/`: extensive suite including `test_finance_integrity.py`, `test_permissions.py`,
  `test_money_visibility.py`, `test_deletion_safety.py`.
- Not inspected: the React frontend, the Electron desktop shell, the CMS.

### 2. Euron (`euron-sde-team/euron-open-agent-os`) — MIT

- `apps/api/src/agentos/*`: domain modules for projects, agents, teams, runs, budgets, approvals,
  tools, secrets, sandbox, schedules, memory, audit, observability, orgs, users, limits.
- `apps/api/src/agentos/runs/router.py`: `POST /agents/{id}/runs` with `Idempotency-Key`,
  `POST /teams/{id}/runs`, `GET /runs`, `GET /runs/{id}`.
- `apps/api/src/agentos/projects/models.py`: `Project`, `ApiKey` (hashed, `aos` prefix).
- `apps/api/src/agentos/core/security.py`: password hashing, sessions, API key hashing.
- `apps/api/src/agentos/runs/models.py`: run states including `budget_exceeded`, `timed_out`.
- `sdk/python/src/euron_agentos/client.py`: official SDK, Bearer + `x-project-id`.
- `apps/api/tests/{unit,integration}`: budgets, access, recovery, tools, control, OIDC.
- Not inspected in depth: the Next.js web app, Terraform, sandbox implementation, provider adapters.

### 3. ERPNext (`frappe/erpnext`) — GPL-3.0

- 6,126 files at the pinned commit.
- `erpnext/accounts/doctype/purchase_invoice/{purchase_invoice.py,purchase_invoice.json}`:
  controller with `validate`, `before_submit`, `on_submit`; document schema.
- `erpnext/accounts/doctype/journal_entry/journal_entry.py`: `validate`, `submit`, `on_submit`.
- `erpnext/controllers/accounts_controller.py`: shared GL entry and period logic.
- `erpnext/accounts/doctype/purchase_invoice/test_purchase_invoice.py`: upstream tests exist.
- `license.txt`: GPL-3.0.
- The HTTP surface is provided by the Frappe framework, a separate repository reviewed and pinned
  separately (see item 13 below). Nothing about it was executed against a running Site.

### 4. Frappe Press (`frappe/press`) — AGPL-3.0

- `press/api/site.py`: `new(site)`, `jobs`, `job`, `running_jobs`, `backup_history`, `_new`,
  `create_site_on_private_bench`, `validate_plan`, `_is_plan_allowed_on_server`.
- `press/api/bench.py`: `new(bench)`, `get`, `all`, `exists`.
- `press/press/doctype/site/{site.py,backups.py,pool.py,saas_site.py,erpnext_site.py,site.json}`.
- `license.txt`: AGPL-3.0.
- Not inspected: billing, marketplace, the dashboard UI, the agent (server) management code.

### 5. Temporal (`temporalio/temporal`) — MIT

- The Go server. Reviewed at the repository level (licence, project shape); the platform codes
  against the Python SDK, not against server internals.

### 6. Docling (`docling-project/docling`) — MIT

- `docling/document_converter.py`: `DocumentConverter`, `convert(source, headers, raises_on_error,
  max_num_pages, max_file_size, page_range, ...) -> ConversionResult`, plus `convert_all` and
  `convert_string`.

### 7. Moneyhelper (`badhope/moneyhelper`) — MIT

- `backend/app/calculations/gl.py`: `to_cents`, `line_totals`, `assert_balanced` (integer-cents
  arithmetic).
- `backend/app/calculations/`: `tax_vat.py`, `tax_cit.py`, `tax_reports.py`, `ecommerce.py`.
- `backend/app/automation_runner.py`, `tool_registry.py`, `tool_catalog.py`: an automation runner and
  tool registry.
- `backend/tests/`: 169 test files.
- Product shape: a personal-finance / money-management application with brokers, desktop shell
  (Tauri) and a large frontend. Its workflow and ledger model is not adopted.

### 8. Ledgic (`alihdrndm/ledgic`) — MIT

- `services/core/app/domain/match_engine.py`: `ContractPrice`, `active_contract`, `MatchLineInput`,
  `LineMatch`, `MatchResult`, `match_line`, `match_invoice`.
- `services/core/app/domain/duplicates.py`: `normalize_invoice_number`, `trigram_similarity`,
  `phash_similarity`, `score`, `best_match`.
- `services/core/app/domain/fraud.py`: `bank_fingerprint`, `amount_z`, `screen`, `FraudSignal`.
- `services/core/app/domain/gate.py`: required-field weights and canonical keys.
- `services/core/app/domain/{pairing,recommend,qty,templates}.py`.
- `supabase/migrations/`, `apps/web`, `contracts/`.
- `services/core` tests: 32 test files.

### 9. OpenBao (`openbao/openbao`) — MPL-2.0

- Go server, Vault-compatible HTTP API. Reviewed at repository level; the KV v2 read path used by
  the adapter is the Vault-compatible contract.

### 10. SeaweedFS (`seaweedfs/seaweedfs`) — Apache-2.0

- Go, S3-compatible object storage. Reviewed at repository level; not deployed.

### 11. Langfuse (`langfuse/langfuse`) — mixed

- `LICENSE`: content outside `ee/`, `web/src/ee/`, `worker/src/ee/`, `packages/shared/src/server/ee/`
  is MIT Expat; the `ee/` directories carry separate commercial terms. Any use must avoid the `ee/`
  directories or comply with their terms.

### 12. Previous implementation (`youssefsamir9449/ai-finance-operations-company`)

- 261 Python files; FastAPI backend, `workers/{agent_worker,workflow_worker,integration_worker,
  scheduled_worker}`, `shared-contracts/{api,enums,schemas,events}`, `infrastructure/{security,
  monitoring}`, Arabic RTL dashboard in `frontend/`.
- **No LICENSE file.** Default copyright applies: all rights reserved by the owner. Reuse is
  permitted only because the owner owns it, and a licence should be added before any of it is
  treated as reusable by anyone else.
- This repository is a historical implementation and a code-reuse reference. Nothing in it is
  copied into the new platform in this bootstrap.

### 13. Frappe framework (`frappe/frappe`) — MIT

Added because ERPNext's HTTP API is the framework's, not ERPNext's: the submit path, the two API
versions and the permission checks all live here.

- Pinned `fcf94125c523f1eecbd84f5fa4d59233a096b2b9`, the tip of `develop` on 2026-12-11;
  `frappe/__init__.py` reports `__version__ = "17.0.0-dev"`; `LICENSE` is MIT.
- Compatibility: the pinned ERPNext declares `[tool.bench.frappe-dependencies] frappe =
  ">=17.0.0-dev,<18.0.0"` in its `pyproject.toml`, which this commit satisfies.
- `frappe/client.py:392`: `submit(doc)` carries `deprecation_warning("2026-12-03", "v18",
  "frappe.client.submit is deprecated, use POST /api/v2/document/<doctype>/<name>/method/submit.")`.
- `frappe/api/v2.py:436`: `execute_doc_method(doctype, name, method)`, which loads the document,
  checks `doc.is_whitelisted(method)`, then `doc.check_permission(PERMISSION_MAP[request.method])`
  before running the method.
- `frappe/api/__init__.py`: `/api/method/*` and `/api/resource/*` (v1) and a submount at `/api/v2`.
- Not inspected: the ORM, the background job system, the UI, the site layer. Only the HTTP surface
  and the permission call site were read.

## Review limitations

- Clones were shallow; commit history and blame were not reviewed.
- No upstream test suite was executed. "Tests exist" is not "tests pass".
- No dependency-tree licence scan was run (no SBOM). Dependency licences of each project are
  inherited from their own lockfiles and were not enumerated here; that is a gap for the licence
  register.
