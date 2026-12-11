# ADR-0002: Temporal is the only finance process engine

- Status: accepted
- Date: 2026-12-11

> **Note (ADR-0015).** Fuorix is retired from the selected architecture. Where this record names
> it as part of the stack, read the native Frappe stack: Frappe CRM for the agency's sales CRM and
> the agency's own ERPNext for its operational and accounting records.

## Context

Finance processes are long-running, must survive restarts, must pause for human approval, and must
retry external calls safely. The previous implementation built a bespoke worker and job model for
this. Euron also executes work and has its own run state.

## Decision

Temporal owns durable finance process state. Euron owns agent execution. Fuorix owns operational
tasks. The platform owns process definitions, rules, authorization and approvals.

A multi-agent task is one activity inside a Temporal workflow, never a workflow of its own.

## Consequences

- No second state machine, no custom retry framework, no bespoke job table.
- The platform database holds a derived, rebuildable projection for the control interface; it is
  never the source of process truth.
- Workflow code must stay deterministic; all I/O lives in activities.
- Running the platform requires operating a Temporal cluster (or Temporal Cloud).
