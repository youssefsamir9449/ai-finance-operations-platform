# Finance process engine

Temporal is the single owner of durable finance process state. There is no second workflow engine
in this platform, and no hand-rolled state machine for a finance process.

## What Temporal owns

- The instance history of a finance process: every step, retry, timer and signal, replayable.
- Retries, timeouts, backoff and non-retryable failure classification for activities.
- Human-approval pauses: a workflow waits on a signal, with a durable timer for expiry.
- Compensation paths and versioning of running workflows.

## What the platform owns

- The process **definitions** (workflows and activities in `src/finance_platform/temporal/`).
- The **rules and policies** the activities apply (`domain/policies.py`).
- The **authorization context** each activity must carry (`security/context.py`).
- The **approval record**, including the immutable payload snapshot (`domain/approvals.py`).
- The **evidence** chain for every external operation (`domain/evidence.py`).
- The **idempotency** keys for external writes.

## What Temporal does not own

- Finance business rules. They live in code and configuration, not in workflow history.
- Approval authority. A workflow cannot approve its own payload.
- Accounting state. That is ERPNext's.
- Agent execution. A multi-agent task is one **activity**; Euron owns its run.

## Boundary with Euron

```
Temporal workflow (finance process state)
  └── activity: analyse_invoice
        └── EuronClient.start_agent_run(agent_id, task, idempotency_key)
              └── Euron run: LLM calls, tool calls, budget, its own run history
        ◀── typed AgentRunResult (structured analysis, no financial authority)
```

The agent's output is an **input to** deterministic validation, never a calculation of record. The
activity validates the agent's structured output against a schema and rejects anything that is not
a bounded analysis (for example, an amount the agent computed is discarded and recomputed
deterministically).

## Boundary with the task system

An operational task ("request a corrected invoice from the supplier") is created as a native ERPNext
`Task` by an activity and referenced by its document name. Its status is ERPNext's. The workflow does
not poll the task system as its source of truth; if it needs to wait for a human, it waits on a
signal, and the signal may be sent when the task is completed.

## Process families

| ID | Family | State |
| --- | --- | --- |
| WF-00 | Customer financial data intake | specified |
| WF-01 | Bookkeeping and transaction processing | specified |
| WF-02 | Accounts payable | specified and partly implemented (see `docs/finance-processes/WF-02-accounts-payable.md`) |
| WF-03 | Accounts receivable | specified |
| WF-04 | Bank reconciliation | specified |
| WF-05 | GL preparation and adjustments | specified |
| WF-06 | Month-end and year-end close | specified |
| WF-07 | Financial reporting | specified |
| WF-08 | FP&A | specified |
| WF-09 | Treasury and cash management | specified |

## Non-negotiable properties of every finance workflow

1. Typed input and output (pydantic models; no untyped dicts across the boundary).
2. An idempotency key derived from the business payload for every external write.
3. Deterministic decimal validation of every monetary value before it can be approved.
4. Approval bound to a canonical snapshot of the exact payload and to the tenant and workflow
   instance, invalidated by a material change, consumed by exactly one posting operation and
   revalidated inside the submit activity.
5. Read-back verification of every ERPNext write; a stored external id is not proof.
6. A correlation id propagated to the agency Frappe Site, Euron, ERPNext and the evidence chain.
7. Non-retryable exception states for business failures (duplicate invoice, unknown supplier,
   closed period), distinct from retryable infrastructure failures.
8. Versioned workflow code, so an in-flight instance is never replayed against changed semantics.

## Known limitations of the current implementation

- The workflow is executed in tests only against a mocked activity layer (and optionally Temporal's
  test server). No Temporal cluster has been connected.
- Compensation is designed but only the "cancel draft" path is specified; a submitted document is
  corrected by a reversal document in ERPNext, never by mutating the submitted document.
- Workflow versioning uses `workflow.patched` in the AP workflow; there is no migration runbook yet.
