# Roadmap

Ordered by what unblocks the first end-to-end finance process, not by what is easiest. Each phase
ends with something verifiable.

## Order of work, by gate

Gates and their conditions live in `docs/architecture/release-gates.md`. The order below is by
dependency, not by preference:

1. **Privileged access and break-glass** (ADR-0012) — who may act, how it is attributed, how it is
   revoked. Before any write path exists, including the service account's.
2. **Deployment target abstraction** (ADR-0013) — one target per customer, references only.
3. **Region and residency assessment** — service-by-service availability, whole-data-plane residency.
4. **Site deployment and backup/restore verification** — Gate A's infrastructure half.
5. **Platform-controlled posting** — Phase 1. The platform's own service account submits a document
   the platform created and a human approved, then reads it back and records evidence.
6. **Reconciliation** (ADR-0011) — the precondition for **human Posting Authority**, not for the
   platform's own posting. Until it exists, no customer user and no staff member holds submit rights
   in a customer Site.
7. **Contributor access** — Gate B, only after the permission and audit design.
8. **Human Posting Authority** — Gate C, last, and only when reconciliation is implemented and
   verified.

### Platform-controlled posting is not direct posting

These are two different capabilities and the roadmap previously ran them together:

- **Platform-controlled posting.** The platform's service account holds the only submit credential
  in a customer Site. It submits only a document that this platform created, that carries an approval
  against its canonical payload snapshot, and whose stored draft still matches that snapshot. Every
  submit is followed by a read-back and an evidence record. The actor is the platform, the authority
  is a named human approval, and the audit trail is the platform's own.
- **Human Posting Authority.** A person with ERPNext submit rights acting in the ERPNext interface,
  outside the platform's approval chain. Nothing in the platform constrains what they post, so the
  ledger can diverge from platform approvals without anything noticing. Reconciliation is what closes
  that gap, and it is therefore a precondition for granting this authority — not for the platform's
  own posting, which reconciliation would be checking against itself.

The agency stack is native Frappe (ADR-0015): Frappe CRM for the agency's sales CRM and the agency's
own ERPNext for quotations, projects, tasks, timesheets, invoices and payments. No phase may make a
platform-owned CRM, ERP, project-management or accounting surface a prerequisite for the finance
process, and the capabilities Frappe CRM and ERPNext already cover stay native.

Provider selection is never a prerequisite for portability. Human Posting Authority never precedes
reconciliation. Platform-controlled posting is deliberately narrow so it does not need to wait for it.

## Phase 0 — Foundation (this pull request)

Delivered: repository, product README, architecture and ownership documents, pinned source and
licence inventory, integration contracts, application skeleton with config validation, structured
logging with correlation ids, health and readiness endpoints, adapter interfaces for Frappe CRM,
the agency ERPNext operations, Euron, customer ERPNext Sites and Frappe Press, one Temporal workflow and activity set, unit and contract tests, CI,
threat model and authorization model, this roadmap.

Not delivered, and stated as such everywhere it appears: any live integration.

## Phase 1 — One real Site, one real draft

Goal: prove the ERPNext path against a real Site before any agent is involved.

1. Provision one ERPNext Site through Press for a synthetic customer; record the Site mapping.
2. Put that Site's credentials in OpenBao; wire `OpenBaoClient` to real paths.
3. Create a Purchase Invoice draft through `ErpNextClient` from a fixed payload.
4. Submit it through the platform service account after a manually recorded approval against the
   canonical payload snapshot; read it back; verify `docstatus` and GL entries.
5. Write the first real evidence chain to object storage.

Exit criteria: a real submitted Purchase Invoice with balanced GL entries, submitted only after a
recorded approval, verified by read-back, with an evidence chain that a second person can follow end
to end. The service account holds the only submit credential in that Site; no human does.

Prerequisites for that exit, and the reason posting is disabled in this repository today: a durable
approval store (Gate A12) and an authenticated approver identity (Gate A13). The code enforces both by
refusing to post without them.

That phase also carries the Site checks this round could only read from source: confirm every GL Entry
field the adapter requests exists and comes back populated on the pinned version; confirm the API user
may read `GL Entry` and may call the v2 count route; install the Site-side precision extension
(`finance_platform.api.get_company_gl_precision`, role `Finance Precision Reader`) and confirm its
answer matches the platform's re-derivation for a two-, a zero- and a three-decimal Company; confirm
that a cancelled voucher really presents the row pattern the cancellation policy refuses (Gate C12).

The precision extension is an external prerequisite, not part of this repository and not part of
standard ERPNext: see `docs/integrations/erpnext-precision-extension.md`. Until it is installed,
posting verification fails closed at the precision step, which is the intended state.

## Phase 1b — Customer direct access (pre-launch requirements, not implementation)

ADR-0010 makes the customer's own ERPNext Site a product surface. None of this exists yet; every
item is a gate before a real customer is onboarded, and each is marked design-only in
`docs/security/customer-access-verification-matrix.md`.

1. A customer-specific URL per Site over HTTPS, with no shared hostname between customers.
2. User creation and invitation through ERPNext, one individual account per person, no shared logins.
3. An initial **read-only** role with no `create`, `write`, `submit`, `cancel`, `delete`, `amend`,
   `import` or settings rights, verified server-side rather than by hidden buttons.
4. Company visibility configured with `User Permission` on `Company` for every relevant doctype,
   including the strict-mode setting, and verified for records, reports, exports and search.
5. A customer login test on a real Site, with the session recorded as evidence.
6. UI **and** API authorization tests: the same user attempting a submit through the interface and
   through `/api/resource` and `/api/v2` must be refused on both.
7. Cross-customer isolation tests: customer A attempting to reach customer B's Site and data.
8. Attachment, report and export tests: private files only, no public URLs, no cross-Company leakage.
9. Proof that a customer user cannot submit or post, recorded as evidence.
10. Account revocation and offboarding: disabling a user, clearing sessions, rotating any API key that
    user held, and recording the whole sequence.

Detection of out-of-workflow postings (reconciling GL entries against platform approvals and
evidence) is the companion gap: it is what makes manual ERPNext activity visible, and it does not
exist yet.

## Phase 2 — Document path

Goal: a real supplier invoice becomes a validated payload.

1. Stand up the Docling conversion service (isolated container, CPU/memory/time limits).
2. Extract a real supplier invoice; map fields; record per-field confidence.
3. Run the deterministic rules against the extraction; record every rule outcome as evidence.
4. Duplicate detection against the Site's existing purchase invoices.

Exit criteria: three real supplier invoices extract and validate, with at least one deliberately
failing a rule and stopping before any ERPNext write. The field reader is a labelled parser today; a
validated parser on a real corpus is part of this phase, and until it exists the boundary fails closed
into human review rather than guessing.

## Phase 3 — Approval interface

Goal: a human approves the exact payload, and nothing else can submit.

1. Platform identity for the approver (SSO or the owner's identity provider), resolved by the verifier
   that `security/identity.py` already expects.
2. HTTP approval surface: payload view, validation report, agent flags, explicit decision, submitted
   through the authenticated command that records the decision.
3. Durable approval persistence with compare-and-set transitions (Gate A12), replacing the in-memory
   store; the single-use claim and lifecycle already exist in the domain.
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
| A second ERPNext UI | Decided: the customer uses ERPNext directly (ADR-0010) |
| Customer write access | Later, separately controlled feature; read-only is the initial policy |
| Reconciliation engine | Decided (ADR-0011) and specified; not implemented. A precondition for Posting Authority |
| Break-glass runtime | Decided (ADR-0012) and specified; not implemented |
| Deployment target implementation | Decided (ADR-0013); conceptual only, no schema and no code |
| Provider selection | Not decided. Candidates recorded with dated primary sources only |
| SSO for customer users | Not now; ERPNext identity mechanisms until separately approved |
| A control-interface UI | The platform has no UI; the API and evidence are the product for now |
| CRM webhooks | Frappe webhooks are per-Site configuration, not something the platform can assume. The CRM is polled for the records a workflow needs; a webhook subscription is a later, separately reviewed change |
