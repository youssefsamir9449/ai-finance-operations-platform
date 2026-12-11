# ADR-0011: Human posting, GL reconciliation and approval integrity

- Status: accepted
- Date: 2026-12-11
- Extends: ADR-0005 (approvals), ADR-0010 (direct customer access), ADR-0003 (one Site per customer)

## Context

ADR-0010 lets customers work inside their own ERPNext Site. Frappe/ERPNext does not distinguish a
posting made by our Temporal workflow from one made manually through the UI or by another API client.
Every permission check passes for both. So the gateway protects our path and nothing else, and a
customer with the native Submit permission can put an entry in the ledger that no approval ever
covered.

That is acceptable only if two things are true: the initial policy keeps customers read-only, and an
independent mechanism detects and reconciles accounting effects against our approval records before
anyone is allowed to post directly. Reconciliation is therefore a precondition for direct posting,
not an audit nicety bolted on afterwards.

**"Direct posting" means a human acting outside the platform.** It does not mean the platform's own
service account submitting a document that this platform created, that carries an approval against
its exact payload snapshot, and that the platform reads back afterwards. That path is constrained by
the platform's own code and approval record on every call, so it is a different capability with a
different gate: it is Phase 1 in `docs/roadmap.md`, and it does not wait for reconciliation.
Reconciliation remains the precondition for a person holding submit rights in a Site, which is Gate C.

The platform's own path is single-use by construction: an approval names one customer, one Site, one
legal entity, one Company and one canonical payload, it is claimed by exactly one posting operation,
and the submit activity revalidates all of that before it calls ERPNext. That is what makes it
reasonable to gate it separately from human posting authority, which no platform control constrains.

## Decision

### 1. Access tiers

| Tier | Capability | When |
| --- | --- | --- |
| **Viewer** | View authorized documents, reports, statements and attachments; download or print permitted information. No creation, no submission | At launch, subject to verified permissions |
| **Contributor** | Possibly: upload source documents, comment, create specifically permitted drafts, update permitted unsubmitted drafts. Never authority to submit, cancel or alter a posted transaction | Only after a separate permission and audit design, and Gate B |
| **Posting Authority** | A human may submit in the Site | Future capability, disabled until the reconciliation and approval-integrity controls below exist **and are verified** (Gate C) |

Hiding buttons is not enforcement. Every tier is enforced by server-side permission types on the
ERPNext side, verified per Site, not assumed.

### 2. Approval authority does not move

- Our platform's approval record stays authoritative for any transaction that goes through one of our
  workflows: approver, time, payload hash.
- Euron tool approvals govern whether an agent may call a tool. They are not financial approvals.
- ERPNext's native Submit permission does not replace platform approval authority.
- The posting path re-verifies approval state and recomputes the payload hash of the document ERPNext
  holds before it submits.
- `docstatus == 1` is not proof of the expected accounting effect: read-back plus balanced GL entries
  stays mandatory.
- A successful ERPNext response is never proof of posting.

### 3. Reconciliation is an independent control

An independent reconciliation mechanism observes the accounting effects in each customer Site and
links every in-scope posting to the approval that authorised it. It does not post, correct or own
accounting state. It answers one question per posting: *was this ledger effect authorised by an
approval that covers exactly this payload?*

### 4. What reconciliation observes and matches

**Observation sources.** ERPNext's authoritative records, read through the API: submitted and
cancelled documents, and the `GL Entry` rows they produced. At the pinned ERPNext commit
`58f9eef4af9a05a9a37e20d095716f0da49e7edf`, `Purchase Invoice.on_submit` calls `make_gl_entries()`
and `on_cancel` calls `make_gl_entries_on_cancel()`; `GL Entry` carries `voucher_type`, `voucher_no`,
`voucher_detail_no`, `company`, `account`, `debit`, `credit`, `account_currency`, `party`,
`cost_center`, `project`, `against_voucher_type`, `against_voucher`, `is_cancelled`, `posting_date`
and `fiscal_year`. Frappe's document lifecycle (`frappe/model/document.py`) records `docstatus`,
`amended_from` and runs `on_submit` / `on_cancel` hooks. Those are the fields reconciliation has to
work with; nothing here assumes a richer event stream exists.

**Matching identity.** A posting is identified by, at minimum:

| Field | Why |
| --- | --- |
| `customer_id`, `site`, `company` | Cross-customer and cross-Company matching errors are the worst failure mode |
| `voucher_type`, `voucher_no` | The document that produced the effect |
| Document lifecycle state (`docstatus`, amendment/reversal links) | A cancelled or amended document is not the same posting |
| `approval_id`, `approval_payload_hash` | The authorising record and the exact payload it covered |
| Expected effect: account, debit/credit, currency, party, cost center, project | What the approval said would happen |
| Actual GL references and values | What happened |
| `observed_at`, observation source | When and how we learned it |

Document number alone is not sufficient, and neither is a manually recorded external reference: both
can be reused, edited or absent.

**Expected ledger effect.** The platform derives an expected-effect representation from the approved
payload at approval time and stores it with the approval snapshot. The platform owns that
representation as an *expectation*; ERPNext remains the sole authority for what actually posted. The
representation is never a balance, never a running total, and never a competing ledger — it is a
per-posting assertion with a hash, comparable against GL rows.

**Detection classes.** Each posting ends in exactly one state per reconciliation run:

1. `matched` — one approval, one effect, values equal.
2. `approval_without_effect` — approved, nothing posted (after the grace window).
3. `effect_without_approval` — GL rows with no approval covering them.
4. `value_mismatch` — account, amount, currency, party or dimension differs.
5. `partial_effect` — some expected GL rows missing or unbalanced.
6. `duplicate_effect` — the same approval produced more than one posting.
7. `unexpected_cancellation_or_reversal` — the document was cancelled or reversed outside an
   authorised correction.
8. `altered_after_posting` — an amendment or follow-on changed the effect without a new approval.
9. `pending` — inside the grace window; not yet a discrepancy.

**Timing.** A posting that has not appeared yet is `pending`, not missing. Each document type gets a
grace window; only after it expires does an absence become a discrepancy. Delayed visibility and
partial failure must never be reported as a permanent gap, and a later run must be able to move a
posting from `pending` to `matched` without manual repair.

**Coverage.** Reconciliation covers platform service-account submissions, customer human submissions
once permitted, agency employee submissions, direct API operations, journal entries and every other
GL-producing document, cancellations, reversals, amendments and follow-on documents, opening entries,
and anything else that can change the ledger. If it can move the ledger, it is in scope.

**Observation strategy.** Event-driven observation (hooks, webhooks, document events) gives low
latency and can be lost. Periodic reconciliation gives completeness and cannot be lost, but is slow.
The platform uses both: events for prompt matching, and a periodic sweep against ERPNext's own records
for anything the events missed. **No webhook, document event or `modified` timestamp is treated as
proof of complete coverage**; the periodic sweep is the completeness control.

### 5. What happens to a discrepancy

- Record it as its own immutable record: the posting, the approval state, the comparison, the
  observation source and the correlation id.
- Preserve the original documents and evidence. Never auto-delete, auto-reverse or auto-modify a
  customer's entry because reconciliation disagreed.
- Identify the actor and source where the records allow it, and say plainly when they do not.
- Notify the right reviewer — Risk & Quality first, the agency's finance owner second — by severity.
- Refuse to describe the transaction as authorised. The absence of a matching approval is a fact, not
  a gap to be papered over.
- Require an auditable resolution: a review decision, a corrective accounting operation that follows
  an explicitly authorised process, or a documented acceptance with a reason.

### 6. What this ADR does not claim

The current bootstrap has **no reconciliation engine**. It does not detect manual postings, does not
compare GL entries to approvals, and does not produce discrepancy records. Everything in this ADR is a
decision plus a contract for what must be built before Posting Authority opens. Gate C in
`docs/architecture/release-gates.md` lists the conditions.

## Consequences

- Direct posting by a human cannot be enabled by granting an ERPNext role. It opens only when
  reconciliation is implemented, verified against real Sites, and covered by tests including
  cancellations and reversals. The platform's own service-account posting is not covered by this
  constraint and is gated separately (Phase 1, Gate A5/A6).
- The platform gains one more owned responsibility: expectations and reconciliation evidence. It still
  owns no ledger.
- Every future write capability (Contributor drafts, customer-created documents) must enter the same
  model, either by acquiring an approval or by being explicitly classified as unauthorised until one
  exists.
