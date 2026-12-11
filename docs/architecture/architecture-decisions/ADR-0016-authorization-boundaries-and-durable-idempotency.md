# ADR-0016: Two authorization boundaries, and external writes that are durably idempotent

- **Status**: accepted
- **Date**: 2026-12-11
- **Relates to**: [ADR-0003](ADR-0003-one-erpnext-site-per-customer.md),
  [ADR-0011](ADR-0011-human-posting-and-gl-reconciliation.md),
  [ADR-0015](ADR-0015-retire-fuorix-adopt-native-frappe-stack.md)

## Context

The foundation introduced a security policy, an actor context and a customer-oriented gateway, and it
introduced the agency's own Frappe CRM and ERPNext. The review found that the policy was defined and
unit-tested but that significant real paths did not use it: CRM and agency ERPNext calls went straight
to the generic Frappe client, and in the AP invoice workflow only submission consulted the gateway,
while drafts, reads, GL readback and evidence access did not.

The review also found that "idempotent" described a pre-read. A pre-read loses to a crash between the
remote create and the local confirmation, to two processes reading at the same moment, and to a retry
that arrives before the first response was stored.

Three further consequences followed from the same gap: a caller-supplied string such as
`"client-finance-agent"` was treated as the preparer, a Deal was identified by organization plus
status, and the deployment could report itself ready without asking anything.

## Decision

**1. Two boundaries, as separate objects.** `AgencyContext` is bound to the agency's own Site and legal
Company and holds only internal operations; `CustomerContext` is bound to one customer, that
customer's Site, one legal entity and that customer's credential reference. Neither can be used for
the other's operations, and the refusal is a property of the boundary rather than a rule a caller is
trusted to follow.

**2. Every adapter authorizes before it builds a request.** Each Frappe client names the platform
operation its generic call performs, and authorizes it against the authorizer it was composed with.
The default is `DenyAll`, so an adapter constructed without an authorization dependency refuses
everything. A draft-only adapter's transport has `SUBMIT_OPERATION = None`: submission is absent from
it, not merely unauthorised.

**3. Identity comes from a verifier, never from the payload.** Activities resolve the principal behind
an authentication assertion through the platform's identity verifier, then mint that principal's scope
for the customer, Site and process. A label in the request is recorded as a label and grants nothing.
With no verifier configured, privileged operations are refused.

**4. External writes are durably idempotent.** A create claims a stable key with a payload fingerprint
in a store that enforces uniqueness, records the remote document name, treats a reused key with a
different payload as a conflict, and records an ambiguous outcome as `uncertain` rather than retrying
it. Reconciliation against the remote side is the only way out of `uncertain`.

**5. Readiness answers three questions and never conflates them.** Configured, probed, and reachable.
A probe that was not taken is `not_probed`; a probe that answered badly is unavailable; a DocType
probe proves read access to that DocType and nothing about write, submit or authorization, and the
response says so.

## Consequences

- The agency and a customer can no longer be reached through the same authority, which removes a whole
  class of misrouted writes at the cost of composing two contexts explicitly.
- Every privileged activity needs an authenticated principal, so a deployment without an identity
  provider cannot prepare or post anything. That is the intended fail-closed state until Gate A13
  closes.
- Duplicate creation under retry is bounded by the local record, not eliminated. Closing the remaining
  window needs the remote Site to carry the platform's key (`platform_operation_key`), which is a
  documented deployment prerequisite with an explicit capability check. Without it, an ambiguous create
  blocks rather than risking a duplicate invoice.
- A Deal now needs `platform_opportunity_id` on the Site, and the adapter refuses to create a Deal
  without it, because a Deal the platform could not find again is a duplicate waiting to happen.
- `IdempotentWriter` needs a durable store. A process-local dictionary is refused rather than offered
  as a convenient default.
- The readiness endpoint does real work: it opens a Temporal connection and probes the agency Site on
  each evaluation. Liveness (`/healthz`) stays cheap and independent.

## What this does not decide

It does not choose an identity provider, a durable approval store, or the approval surface that mints a
posting scope. Those remain Gates A12 and A13, and the affected operations stay refused until they
exist.
