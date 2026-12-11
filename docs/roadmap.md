# Roadmap

Ordered by what unblocks the first end-to-end finance process, not by what is easiest. Each phase
ends with something verifiable.

## Phase 0 — Foundation (this pull request)

Delivered: repository, product README, architecture and ownership documents, pinned source and
licence inventory, integration contracts, application skeleton with config validation, structured
logging with correlation ids, health and readiness endpoints, adapter interfaces for Fuorix, Euron,
ERPNext and Frappe Press, one Temporal workflow and activity set, unit and contract tests, CI,
threat model and authorization model, this roadmap.

Not delivered, and stated as such everywhere it appears: any live integration.

## Phase 1 — One real Site, one real draft

Goal: prove the ERPNext path against a real Site before any agent is involved.

1. Provision one ERPNext Site through Press for a synthetic customer; record the Site mapping.
2. Put that Site's credentials in OpenBao; wire `OpenBaoClient` to real paths.
3. Create a Purchase Invoice draft through `ErpNextClient` from a fixed payload.
4. Submit it after a manually recorded approval; read it back; verify `docstatus` and GL entries.
5. Write the first real evidence chain to object storage.

Exit criteria: a real submitted Purchase Invoice with balanced GL entries, verified by read-back,
with an evidence chain that a second person can follow end to end.

## Phase 2 — Document path

Goal: a real supplier invoice becomes a validated payload.

1. Stand up the Docling conversion service (isolated container, CPU/memory/time limits).
2. Extract a real supplier invoice; map fields; record per-field confidence.
3. Run the deterministic rules against the extraction; record every rule outcome as evidence.
4. Duplicate detection against the Site's existing purchase invoices.

Exit criteria: three real supplier invoices extract and validate, with at least one deliberately
failing a rule and stopping before any ERPNext write.

## Phase 3 — Approval interface

Goal: a human approves the exact payload, and nothing else can submit.

1. Platform identity for the approver (SSO or the owner's identity provider).
2. HTTP approval surface: payload view, validation report, agent flags, explicit decision.
3. Approval record persisted with payload hash; separation of duties enforced server-side.
4. Invalidation on material change, with a test that changes one field after approval.

Exit criteria: an approval recorded against a hash, and a submit refused when the hash changes.

## Phase 4 — Agent in the loop

Goal: a bounded Client Finance Agent adds analysis without adding authority.

1. Euron project per customer; Client Finance Agent with a minted tool scope.
2. One activity that starts a run with an idempotency key and a budget ceiling.
3. Schema-validated output; numeric fields discarded and recomputed.
4. A prompt-injection fixture: a supplier invoice that asks the agent to change bank details, and a
   test that the change cannot reach the ERPNext payload.

Exit criteria: an agent run whose output changes the narrative on the approval screen and changes
nothing about the amounts.

## Phase 5 — The full vertical slice

One customer, one Site, one Client Finance Agent, one supplier invoice, end to end:
receive → Docling → Temporal AP process → bounded agent analysis → deterministic validation →
human approval against the exact payload → draft in the correct Site → submit only after approval →
read-back verification → correlated evidence.

Exit criteria: the seven mock-level acceptance criteria in
`docs/finance-processes/WF-02-accounts-payable.md` all hold against live systems, plus the three
live criteria.

## Phase 6 — Control and scale

1. Risk & Quality agent with review-only permissions, reviewing evidence independently.
2. Second customer: prove isolation by attempting every cross-customer action in
   `docs/architecture/customer-isolation.md`. **Before that launch**, the three residual risks in
   that document must be closed: a per-customer Temporal namespace, a per-customer object-storage
   bucket (or per-customer keys) rather than key prefixes, and an enforced, audited per-customer
   OpenBao policy.
3. Postgres schema with row-level security; the projection for the control interface.
4. OpenTelemetry export; Langfuse for LLM traces (optional).
5. Secret rotation and offboarding runbooks, executed once each.
6. A second process family (WF-04 bank reconciliation or WF-01 bookkeeping), reusing the same
   workflow contract.

## Deliberately deferred

| Item | Why |
| --- | --- |
| OpenFGA | The role table plus RLS covers the current model (ADR-0007) |
| SeaweedFS | Any S3-compatible store satisfies the contract; no operational requirement yet |
| Langfuse | Useful for LLM cost and quality, not required for the audit trail |
| Multi-entity Sites | One company per Site until a customer needs several |
| Customer-facing Press | Decided: internal only (ADR-0008) |
| A control-interface UI | The platform has no UI; the API and evidence are the product for now |
| Fuorix webhooks | Fuorix has no general outbound event stream; polling until it does |
