# Euron Open AgentOS integration contract

Upstream: `euron-sde-team/euron-open-agent-os`, reviewed at commit
`5b5545edb03871171eaaa1dc78fed252e7c5cf87` (default branch `main`), licence MIT.
Consumed over its HTTP API. No source code copied, and Euron is not ported to Python.

## Role in the platform

Euron executes agents: definitions, teams, runs, tool calls, budgets, checkpoints, run history and
run-level tool approvals. The platform decides which agents exist for a customer, what they may
reach, and which business scope they run in. Euron does not own customer contracts, accounting
records, finance process state or official financial approvals.

## What was verified in the source

| Fact | Where |
| --- | --- |
| FastAPI application, modular routers per domain | `apps/api/src/agentos/{projects,agents,teams,runs,budgets,approvals,tools,secrets,sandbox,schedules,memory,audit,observability,orgs,users,limits}/` |
| Project-scoped API keys with an `aos` prefix, stored hashed | `apps/api/src/agentos/projects/models.py` (`class ApiKey`, "only a peppered hash is stored"), `core/security.py` (`API_KEY_PREFIX = "aos"`) |
| Start a run for an agent, with an `Idempotency-Key` header and optional bounded wait | `apps/api/src/agentos/runs/router.py` (`POST /agents/{agent_id}/runs`, `idempotency_key: str | None = Header(None)`, `wait: int = Query(0, ...)`) |
| Start a team run | `runs/router.py` (`POST /teams/{team_id}/runs`) |
| List and read runs | `runs/router.py` (`GET /runs`, `GET /runs/{run_id}`) |
| Run-level approvals exist as a separate concept from business approvals | `apps/api/src/agentos/approvals/router.py` (`/api/v1/approvals`) |
| Budget enforcement and terminal run states | `apps/api/src/agentos/runs/models.py` (`budget_exceeded`, `timed_out`, `TERMINAL` set) |
| A first-party Python SDK with the same auth shape | `sdk/python/src/euron_agentos/client.py` (`Authorization: Bearer <project api key>`, `x-project-id`) |
| Real integration and unit tests, including budgets, access and recovery | `apps/api/tests/integration/{test_budgets,test_access,test_recovery,test_tools,test_control}.py`, `apps/api/tests/unit/{test_budgets_math,test_policy,test_guards}.py` |

## Contract implemented by this platform

Base URL `FINPLAT_EURON__BASE_URL`; headers `Authorization: Bearer <project api key>` and
`x-project-id: <project id>`.

| Operation | Method and path | Used for |
| --- | --- | --- |
| Start an agent run | `POST /api/v1/agents/{agent_id}/runs` with `Idempotency-Key` | One bounded analysis step inside a Temporal activity |
| Read a run | `GET /api/v1/runs/{run_id}` | Poll or verify the run result after a non-blocking start |
| Cancel a run | `POST /api/v1/runs/{run_id}/cancel` | Timeout or workflow cancellation |

The run payload carries the task text, the agent id, and a structured output expectation. The
platform sends **references**, not documents: the agent receives a short task description plus a
document handle it can resolve through a scoped platform tool, so a prompt never carries customer
financial content that the agent's scope does not allow.

## Rules the platform enforces around Euron

1. One Euron project per customer. A Client Finance Agent runs only inside its customer's project.
2. The platform mints the tool scope for a run: one customer, one ERPNext Site, an allowlist of
   operations. An agent never receives ERPNext credentials; it receives a platform tool that
   performs one authorised operation.
3. Agent output is bounded analysis. Amounts, tax, totals and posting decisions are recomputed
   deterministically in `domain/policies.py` and the agent's numbers are discarded.
4. A Euron approval (may the agent call this tool) never satisfies a platform financial approval
   (may this transaction be posted). Both may be required; neither substitutes.
5. Budget and run state are Euron's. The platform records `euron_run_id` and reads status; it does
   not maintain a second run table.

## Gaps and unverified areas

- The reviewed source is a full platform (web app, API, terraform, sandbox). Only the API surface
  above was inspected in depth. Tool/MCP internals, sandbox isolation and provider adapters were
  read at the router and model level, not executed.
- No deployment has been performed. Whether Euron's project boundary is enforced on every tool call
  was **not** verified by execution; the platform therefore re-checks customer scope itself.
- The exact shape of `RunCreate` and `RunOut` was read from the router and models but not exercised
  against a running instance; the adapter's typed models are marked provisional.

## Adapter

`src/finance_platform/integrations/euron/client.py`. Contract tests in
`tests/contracts/test_euron_adapter.py` cover idempotent replay, 409 conflict, budget-exceeded
result mapping, timeout and 5xx retry.
