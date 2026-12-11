# WF-02 Accounts payable

The first finance process, and the first vertical proof of the platform.

## Scope of this iteration

One customer, one ERPNext Site, one Client Finance Agent, one supplier invoice, one approval, one
Purchase Invoice draft, one submit after approval, one read-back verification, one evidence chain.

Out of scope for now: payment execution, multi-invoice batching, credit notes, partial receipts,
purchase-order-driven three-way matching against live receipts, and period close.

## Steps

| # | Step | Kind | Owner | Output |
| --- | --- | --- | --- | --- |
| 1 | Receive document | activity | platform | object key, SHA-256, MIME type, source channel |
| 2 | Extract | activity | Docling | `ExtractedDocument` (text, tables, page count, version) |
| 3 | Normalise to typed fields | activity | platform | `NormalizedInvoice`: typed header fields, typed lines, per-field evidence and origin, `complete` flag |
| 3b | Build the payload | activity | platform | `SupplierInvoicePayload` built from the `NormalizedInvoice` the workflow holds plus trusted Site configuration, never from the request and never from untyped agent output |
| 4 | Bounded agent analysis | activity | Euron | narrative findings, risk flags, questions. No amounts of record |
| 5 | Deterministic validation | activity | platform | `ValidationReport` with per-rule outcomes, computed from `validate_rules(request, normalized)` |
| 6 | Resolve supplier and Site | deterministic | platform | site binding, supplier reference in that Site |
| 7 | Request approval | signal wait | platform | approval request bound to the payload hash |
| 8 | Human decision | authenticated command | human approver | immutable approval record: principal, authorization context, decision, canonical snapshot hash, decision reference |
| 9 | Create draft | activity | ERPNext | Purchase Invoice in draft (`docstatus = 0`) |
| 10 | Re-check approval and draft | deterministic | platform | approval is live for this workflow, process, customer, Site and legal entity, and the draft reproduces the approved canonical snapshot |
| 11 | Authorize and submit | activity | platform + ERPNext | approval revalidated at the boundary, claimed for one posting operation, then submitted; outcome is `submitted`, `already_submitted`, `still_draft`, `ambiguous` or `cancelled` |
| 12 | Verify | activity | platform + ERPNext | document read-back, then the expected accounting effect compared against the GL entries ERPNext created |
| 13 | Record evidence | activity | platform | hash-linked evidence chain |

## Deterministic validation rules

Every rule is pure code in `domain/policies.py`. Each returns `pass`, `warn` or `fail`.

| Rule | Fails when |
| --- | --- |
| `line_arithmetic` | any line's `quantity × unit_price` differs from its net amount by more than 0.01 |
| `tax_recomputation` | recomputed tax differs from the stated tax by more than 0.01 |
| `grand_total` | net + tax differs from the stated grand total by more than 0.01 |
| `currency_consistency` | the invoice currency differs from the supplier's or the company's currency without an explicit FX rate |
| `required_fields` | supplier reference, invoice number, invoice date, currency or lines are missing |
| `duplicate_invoice` | the same supplier invoice number already exists in that Site (queried, not assumed) |
| `supplier_known` | the supplier reference does not resolve in that Site |
| `period_open` | the invoice date falls in a closed accounting period |
| `po_tolerance` | a purchase order is referenced and the total exceeds it by more than the configured tolerance |
| `approval_threshold` | informational: the amount crosses a threshold that mandates a named approver |

A `fail` stops the process before approval. A `warn` requires the approver to acknowledge it; the
acknowledgement is part of the approval record.

## What the agent may and may not do

May: read the extracted text, flag anomalies (unusual payment terms, a bank-account change, a
supplier name close to a known supplier), draft a short narrative, list open questions.

May not: produce an amount, a tax figure, a total, a posting decision, an approval, or a supplier
bank detail that is used for payment. Its output is validated against a schema; anything outside
that schema is dropped, and any numeric field it returns is recomputed.

## Decision semantics

A decision is recorded by an authenticated command, not by a signal. The signal carries a pointer to
the record; the workflow loads it and verifies it. A decision is explicit and recorded as evidence. The rules, all implemented in
`domain/approvals.py` and `temporal/workflows/ap_invoice.py`:

- **A rejection is terminal.** A rejected request never reaches a draft or a submit, and the workflow
  returns `REJECTED`. Nothing in the flow infers approval from a signal's arrival, and a signal whose
  decision disagrees with its name is refused.
- **The first decision wins.** A second, conflicting decision on the same request is recorded as a
  conflict, invalidates the approval and stops the flow at `APPROVAL_INVALIDATED`. It is never resolved
  by taking the later one.
- **An approval is bound, not global.** It names the customer, process, Site, legal entity and Company,
  and its subject is a canonical snapshot of every accounting-relevant field. It cannot be reused for a
  different document, a different Site or a different legal entity, and submission verifies that
  binding rather than assuming it.
- **An approval expires and can be superseded.** A superseded or expired approval cannot be used to
  submit.
- **An approval is consumed once.** It authorizes exactly one posting operation, claimed atomically
  before ERPNext is called. A replay of the same operation is idempotent; a different operation or a
  different document is refused.
- **Identity is authenticated, not asserted.** The approver comes from a trusted verifier, and the
  service checks permission, customer and entity scope, amount ceiling, required role, separation of
  duties, session freshness and the payload the approver actually reviewed. No identity provider is
  configured in this repository, so no approval can be recorded in a deployment yet.

## Submit recovery

A submit that fails or times out is never retried blindly. The activity reads the document back and
reports what the Site actually holds:

| Read-back | Meaning | What the workflow does |
| --- | --- | --- |
| submitted | the document is submitted | proceeds to verification |
| already submitted (response lost) | the submit landed, the response did not | records `already_submitted`; does **not** resubmit |
| still draft, matching the approval | the submit did not land | exactly one controlled retry under the same business identity, then re-read |
| unreadable | the Site cannot be reached | `SUBMISSION_AMBIGUOUS`; a human decides, and the evidence says the state is unknown |
| cancelled | someone cancelled the document | `DISCREPANCY`; never resubmitted |

## Approval

- The approval payload is the exact JSON that will be sent to ERPNext (supplier, dates, currency,
  lines, taxes, totals, company, accounts).
- The approver sees the payload, the validation report and the agent's flags.
- The approval records: approver identity, decision, timestamp, payload hash, acknowledged warnings.
- The preparer cannot be the approver (separation of duties), enforced in `domain/approvals.py`.
- The approval subject is a canonical snapshot (customer, process, Site, legal entity, Company,
  document identity, supplier, dates, currency, totals, every accounting-relevant line field including
  cost centre and expense account, tax rows and account heads, purchase-order reference). Before
  submit, the platform recomputes that snapshot from the payload ERPNext returned for the draft and
  compares it to the approved one. Any difference stops the submit at `DISCREPANCY`.

### Approval request idempotency and conflict semantics

An approval is one attributable authorization of one exact transaction. Two things are kept apart,
because conflating them is how a retry inherits a decision it was never granted:

| Logical transaction identity | Authorization request context |
| --- | --- |
| customer, Site, legal entity, Company, process, workflow, doctype, subject reference, document reference, payload hash, canonical version | preparer (`requested_by`), requested amount, required approver role, policy, other immutable authorization metadata |

The approval id is derived from the logical identity and the payload hash only, so the same
transaction always maps to the same approval. On creation the authorization context is fingerprinted
and stored with it.

- **An exact retry** returns the same approval, the same id, the same creation time and the same
expiry. A retry can never extend an approval's life or change its requirements; the TTL applies once,
at creation.
- **A retry that changes the authorization context** raises `ApprovalContextConflict`. The differing
fields are named in the error. The earlier approval is left exactly as it was, and no second active
approval is created.
- **A deliberate new generation** (`generation=N`) is the only way to authorize the same transaction
under a different context. It creates a new approval id, supersedes any earlier pending or approved
generation, and is refused outright if an earlier generation is already claimed or posted.
- **Creation is atomic.** The store offers `create_or_get`, so two concurrent identical requests
produce one approval and two concurrent conflicting requests produce one approval and one explicit
conflict. The in-memory store is not durable and is not described as such; a durable store must
implement the same create-or-get on a uniqueness constraint, and Gate A12 stays open until it exists.
- Timestamps generated once at creation (`created_at`, `expires_at`) are business facts of the
approval, not retry inputs, and are never compared as identity.

Rejection, expiry, supersession, posting-claim and single-use semantics are unchanged: a rejection is
terminal, an expired approval is not revived by a retry, and one approval authorizes exactly one
posting operation.

## Acceptance criteria (mock level, verifiable today)

1. A failed validation rule prevents any ERPNext write.
2. No draft is submitted without an approval whose payload hash matches.
3. Changing a material field after approval blocks the submit and requires a new approval.
4. The submit step is never retried blindly; a timeout triggers a read-back.
5. A document with `docstatus = 1` but no GL entries, or with entries that do not match the expected
   accounting effect, is reported as `failed_verification`, not as posted. A balanced journal with the
   wrong expense, payable or tax account, the wrong direction, party, cost centre or project fails.
6. The evidence chain verifies (hash links intact) and contains one record per step with the same
   correlation id.
7. A second run for the same supplier invoice number does not create a second draft.

Criteria 1, 2, 3, 5, 6 and 7 are covered by `tests/contracts/test_ap_vertical_slice.py` against
mocked adapters, together with the decision and recovery cases: a rejection never drafts, a conflicting
decision invalidates, a lost submit response is not resubmitted, an unreadable read-back is ambiguous,
and a cancelled document is a discrepancy. Criterion 4 is covered by
`tests/contracts/test_erpnext_adapter.py` and by the recovery cases above. The security matrix in
`tests/security/test_posting_authorization.py` covers ownership, identity, payload integrity, the
posting boundary and verification, and asserts zero ERPNext submit calls on every denied path.

The four gaps closed in this round have their own suites:

| Area | Suite |
| --- | --- |
| Real GL adapter field list, completeness, precision, cancelled entries | `tests/contracts/test_gl_adapter.py`, `tests/unit/test_gl.py`, `tests/unit/test_gl_precision.py` |
| Normalized record travelling across the activity boundary, no request fallback, corrections | `tests/contracts/test_temporal_transfer.py`, `tests/unit/test_extraction.py` |
| Approval request idempotency and conflict semantics | `tests/unit/test_approval_idempotency.py` |

## The accounting effect

Submission verification compares the GL entries ERPNext created against the postings the approved
snapshot implies, derived from the pinned controller
(`erpnext@58f9eef`, `purchase_invoice/services/gl_composer.py`): a creditor credit to the payable
account with party type Supplier, one debit per item expense account with its cost centre and project,
and one debit or credit per tax row by its add/deduct treatment. Rows are merged the way ERPNext
merges them, the comparison is per accounting key, and a one-minor-unit difference per key is the
documented FX rounding tolerance.

The minor unit is resolved, not assumed: it is re-derived from the Company's own configuration
reported by a restricted Site-side method, reproducing the framework's precedence (explicit DocField
precision, then the global `currency_precision` override, then the Currency or global number format),
so a zero-decimal or three-decimal Company is verified at its own precision and an unresolvable
precision fails closed. See `docs/integrations/erpnext.md` and
`docs/integrations/erpnext-precision-extension.md`.

There is exactly one verification path. The activity resolves the precision and delegates to
`ErpNextClient.verify_posted`, which compares the document against the approved content and every GL
row against the expected effect. No caller can obtain a success from a balanced journal alone, and a
caller that cannot supply the approved content gets a refusal instead of a weaker check.

A cancelled entry on a submitted voucher is refused rather than excluded, because in the pinned source
cancelling a voucher cancels the document; a cancelled row on a submitted document does not describe
one posting. Anything the platform cannot reconcile (returns, stock, withholding, discounts, valuation
taxes, missing payable or tax accounts) fails closed. This verifies one document the platform
submitted; it is not reconciliation, which stays a separate gate for human Posting Authority.

## The document is the input, and it travels by value

`normalise_invoice` reads the supported fields from the document and returns a `NormalizedInvoice`.
The workflow holds that value and passes it to `validate_rules(request, normalized)` and
`build_payload(request, normalized)` as an argument. Nothing about it is stored on an activity
instance: Temporal does not promise that every activity of a run executes on the same object, in the
same process or on the same worker, so the record is an activity result and survives serialization
with the configured data converter. There is no `_normalised` dictionary, no cache and no module
global, and a fresh activity instance over the same dependencies builds the identical payload.

What the request may and may not do:

- The request is a **claim**, compared against the document. When the document states a different
  value, that is an `ExtractionConflict` and the process stops for a human.
- When the document states nothing for a field the request claims, the claim is **not** promoted: the
  process stops for review. A value that merely appears somewhere in unlabelled text is not an
  accounting fact, so the reader has no substring fallback.
- `build_payload` reads only the normalized record and trusted Site configuration. There is no
  fallback to the request, so a value the document did not establish cannot reach a payload, and a
  missing normalized record is a refused activity (`NormalizedDocumentMissing`), not a request-shaped
  payload.

Every field in the final payload therefore has a recorded origin: `document` (read from a labelled
field or line cell, with the source excerpt kept), `config:<entity>.<field>` (Company, Site, payable
control account, tax account mapping, default expense account, cost centre, project) or
`human:<principal>` (an attributable correction). The origins are written into the evidence chain
when the payload is built.

### Lines

The reader supports one bounded layout: a header row naming `description`, `qty`, `unit price`,
`net amount`, `tax rate` and `tax amount` in any order, and one row per line carrying all six. Each
cell is evidence for that field on that line. The line's own arithmetic is checked
(`quantity × unit_price = net_amount`, `net_amount × tax_rate = tax_amount`), and the stated totals
must be the sums of the stated lines. A document without that layout, or with lines that do not add
up, is refused and needs review. Expense-account allocation is never inferred from a matching total
and never produced by an agent: it comes from the legal entity's configured default expense account,
and an entity without one is refused.

### Human corrections

A correction binds a principal that a trusted verifier authenticated to the exact customer, Site,
process, source-document SHA-256, field, previous value, new value, timestamp, reason and
authorization context, and it is carried into the normalized record, the evidence and the payload.
A caller-supplied name is not a principal: the correction requires the correction permission, an
authentication method and an authentication time.

There is no identity provider in this deployment, so **the correction operation is unavailable in
production**. `UnavailableIdentityVerifier` refuses every assertion, and no activity exposes an
unauthenticated correction endpoint. Gate A13 covers the identity provider.

**What is mocked.** Every adapter is a fake: ERPNext, Euron, Fuorix, OpenBao and Docling. The mock
proves the control flow and the refusal paths, not that ERPNext, Euron or Docling behave as modelled.
The document path stops at a typed boundary: extraction produces `ExtractedDocument`,
`normalise_invoice` produces `NormalizedInvoice` with per-field evidence, and a required field that
cannot be established raises `ExtractionIncomplete`, which the workflow turns into `NEEDS_REVIEW`.
No real PDF has been through it, and the reader is a labelled-field reader with one line layout, not
an invoice-understanding model.

## Acceptance criteria (live, not yet verifiable)

8. A real supplier invoice PDF produces an extraction whose totals match the validation rules.
9. A submitted Purchase Invoice in a real Site has balanced GL entries and appears in the trial
   balance.
10. Re-running the workflow against the same Site is idempotent end to end.

None of 8-10 has been executed. No Site, no Docling service and no Euron project exist.
