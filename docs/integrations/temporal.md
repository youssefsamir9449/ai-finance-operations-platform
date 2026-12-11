# Temporal integration contract

Upstream: `temporalio/temporal` (the server), reviewed at commit
`16fab0b0b03fe213cb1aa4a107643c52a52395e4` (default branch `main`), licence MIT.
The platform uses the official Python SDK (`temporalio`, pinned in `pyproject.toml`).

## Role in the platform

Temporal is the single finance process engine: durable state, retries, timers, signals, human
approval pauses, resume after failure and workflow versioning. Every finance process family
(WF-00..WF-09) runs as a Temporal workflow.

## What was verified

- The server repository is the Go implementation of the Temporal server; it is MIT licensed.
- The Python SDK package `temporalio` installs and imports in this environment (verified: version
  1.35.0), which is what the workflow and activity code is written against.
- The workflow and activities in `src/finance_platform/temporal/` are registered with
  `@workflow.defn` / `@activity.defn` and are import-checked by the test suite.

Not verified: no Temporal cluster has been connected. The AP workflow has been exercised only
against a mocked activity layer (see `docs/vertical-slice-ap-invoice.md`).

## Configuration

| Setting | Meaning |
| --- | --- |
| `FINPLAT_TEMPORAL__HOST` | gRPC endpoint, e.g. `localhost:7233` |
| `FINPLAT_TEMPORAL__NAMESPACE` | namespace, default `finance` |
| `FINPLAT_TEMPORAL__TASK_QUEUE` | task queue, default `finance-processes` |

## Workflow identity

Workflow id encodes the business identity, not a random uuid:
`ap-invoice:{customer_id}:{site}:{supplier_ref}:{supplier_invoice_number}`.

That gives a second layer of duplicate protection: two starts for the same supplier invoice collide
on the workflow id, and the second start is rejected by `WorkflowIdReusePolicy` rather than
producing a second draft.

## Retry and timeout policy

| Activity class | Start-to-close | Retry |
| --- | --- | --- |
| Document fetch and extraction | 5 minutes | 3 attempts, exponential, retryable errors only |
| Agent analysis (Euron) | 10 minutes | 2 attempts; a budget-exceeded or refused run is non-retryable |
| Deterministic validation | 30 seconds | no retry (pure computation) |
| ERPNext draft creation | 2 minutes | 3 attempts, idempotency key reused across attempts |
| ERPNext submit | 2 minutes | **no automatic retry**: a timeout after submit is ambiguous, so the workflow verifies by read-back before deciding |
| Read-back verification | 2 minutes | 5 attempts (eventual consistency window) |
| Evidence append | 1 minute | 5 attempts |

The submit step is the one place where an automatic retry is refused. If the submit call times out,
the workflow reads the document back; if `docstatus` is 1, the submit succeeded; if it is still 0,
the workflow may retry with the same idempotency key.

## Human approval

The workflow waits on a signal (`approve` or `reject`) with a durable timer (default 72 hours).
The signal carries the approver identity and the payload hash the approver saw. The workflow
compares that hash with the current payload hash and refuses a mismatch. A timeout moves the
instance to `approval_expired`, which is a terminal state requiring a new run.

## Versioning

Workflow changes that affect replay use `workflow.patched(...)`. The bootstrap ships the initial
version only; the migration runbook for changing a running workflow is not written yet.

## Gaps

- No cluster, no namespace, no worker deployment. The worker entry point exists
  (`temporal/worker.py`) but has never been run against a server.
- The projection table for the control interface is designed, not implemented.
