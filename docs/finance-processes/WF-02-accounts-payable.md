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
| 3 | Normalise to typed fields | deterministic | platform | `NormalizedInvoice`: typed fields, per-field evidence, `complete` flag |
| 3b | Build the payload | deterministic | platform | `SupplierInvoicePayload` built from the normalised fields, never from untyped agent output |
| 4 | Bounded agent analysis | activity | Euron | narrative findings, risk flags, questions. No amounts of record |
| 5 | Deterministic validation | activity | platform | `ValidationReport` with per-rule outcomes |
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

## The accounting effect

Submission verification compares the GL entries ERPNext created against the postings the approved
snapshot implies, derived from the pinned controller
(`erpnext@58f9eef`, `purchase_invoice/services/gl_composer.py`): a creditor credit to the payable
account with party type Supplier, one debit per item expense account with its cost centre and project,
and one debit or credit per tax row by its add/deduct treatment. Rows are merged the way ERPNext
merges them, cancelled entries are excluded, and a one-minor-unit difference per key is the documented
FX rounding tolerance. Anything the platform cannot reconcile (returns, stock, withholding, discounts,
valuation taxes, missing payable or tax accounts) fails closed. This verifies one document the platform
submitted; it is not reconciliation, which stays a separate gate for human Posting Authority.

## The document is the input

`normalise_invoice` reads the supported fields from the document and builds the payload from them. A
claim in the request that the document contradicts is an `ExtractionConflict` and stops the flow for a
human; a field the document does not state is usable only if the claim is literally present. A human
correction is the only route for an unsupported value, and it records the person and the reason.

**What is mocked.** Every adapter is a fake: ERPNext, Euron, Fuorix, OpenBao and Docling. The mock
proves the control flow and the refusal paths, not that ERPNext, Euron or Docling behave as modelled.
The document path in particular stops at a typed boundary: extraction produces
`ExtractedDocument`, `normalise_invoice` produces `NormalizedInvoice` with per-field evidence, and a
required field that cannot be corroborated in the document text raises `ExtractionIncomplete`, which
the workflow turns into `NEEDS_REVIEW`. No real PDF has been through it.

## Acceptance criteria (live, not yet verifiable)

8. A real supplier invoice PDF produces an extraction whose totals match the validation rules.
9. A submitted Purchase Invoice in a real Site has balanced GL entries and appears in the trial
   balance.
10. Re-running the workflow against the same Site is idempotent end to end.

None of 8-10 has been executed. No Site, no Docling service and no Euron project exist.
