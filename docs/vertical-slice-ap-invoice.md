# Vertical slice: one supplier invoice (mock-level)

This document describes the first proof of the platform's core promise, and states exactly how much
of it exists today.

## The claim being proven

> Given one customer with one ERPNext Site, one Client Finance Agent and one supplier invoice, the
> platform can take the document from receipt to a verified, posted Purchase Invoice, with a human
> approving the exact payload and every step correlated in evidence.

## What is actually implemented

| Stage | Implementation | Exercised against |
| --- | --- | --- |
| Document receipt | `APInvoiceActivities.receive_document` (storage contract) | in-memory fake |
| Docling extraction | `DoclingAdapter` protocol + service/library adapters | fake extractor |
| Normalisation | `domain/finance_processes/extraction.py`: the document is the authority for the supported fields and for the lines, with per-field evidence and origin; a contradiction raises `ExtractionConflict`, a missing field `ExtractionIncomplete`, and a human correction is the only route for an unsupported value | unit + contract tests |
| Data transfer across activities | `NormalizedInvoice` is an activity result the workflow holds and passes to `validate_rules` and `build_payload`; no activity instance memory, no request fallback | contract tests over the real data converter (`tests/contracts/test_temporal_transfer.py`) |
| Field mapping and validation | `domain/policies.py` (pure, deterministic) | unit tests, real `Decimal` arithmetic |
| Bounded agent analysis | `EuronClient.start_agent_run` + schema validation of the result | mocked HTTP transport |
| Approval | `domain/approvals.py`: single-use authorization with a compare-and-set lifecycle, bound to customer, process, workflow instance, Site, legal entity, Company and a canonical snapshot | unit + contract + security tests |
| Approver identity | `security/identity.py`: verifier protocol, refusing production verifier, explicit test verifier | unit + security tests; **no provider exists** |
| Draft creation | `create_draft`: the authenticated preparer's scope is minted for this customer and process, bound to the client, and the draft goes through the durable idempotency record | mocked HTTP transport |
| Submit after approval | `submit_document`: the service account's pre-minted scope, boundary revalidation, atomic claim, `ErpNextClient.submit`, read-back after every outcome | mocked HTTP transport |
| Read-back verification | `verify_posting`: docstatus plus the expected accounting effect (`domain/gl.py`) compared against every GL entry for the voucher, read through the real adapter with the complete field list and a proven-complete paged read | unit + contract tests, ERPNext-shaped records (`tests/contracts/test_gl_adapter.py`) |
| Evidence | `domain/evidence.py` hash-linked chain; reading the customer's document or evidence object requires `evidence.read_document` for the authenticated principal | unit + contract tests |
| Orchestration | `temporal/workflows/ap_invoice.py` | not executed against a Temporal server |

**This is a mock.** No Docling service, no Euron project, no ERPNext Site and no Temporal cluster
exists. Every external call in the tests is served by `httpx.MockTransport` or an in-memory fake.
The workflow file encodes the orchestration; the contract test drives the same activities directly.

## The flow as implemented

```
receive_document ──▶ extract_document ──▶ normalise_invoice ──▶ analyse_with_agent ──▶ validate_rules
                                              │  (uncorroborated                 │
                                              │   field)                         │
                                              ▼                                  │
                                         NEEDS_REVIEW            fail ◀──────────┤
                                                                  │               │ pass
                                                                  ▼               ▼
                                                            terminal       request_approval
                                                                                  │ signal
                                          reject / conflict ◀─────────────────────┤
                                              │                                   │ approve
                                              ▼                                   ▼ (snapshot bound)
                                     REJECTED / APPROVAL_INVALIDATED          create_draft
                                                                                  │
                                                              verify_draft_matches_approval
                                                                                  │
                                                                                  ▼
                                                                              submit
                                                                                  │
                                                                        read back the document
                                                                                  │
        ┌──────────────────────┬───────────────────────┬──────────────────────────┤
        ▼                      ▼                       ▼                          ▼
   submitted          already_submitted           still_draft            ambiguous / cancelled
        │                      │             one controlled retry                 │
        │                      │                       │                          ▼
        │                      │                       │            SUBMISSION_AMBIGUOUS / DISCREPANCY
        └──────────────────────┴───────────────────────┘
                               │
                               ▼
                        verify_posting (GL entries)
                               │
                               ▼
                        record_evidence
```

## Invariants the tests enforce

1. A failed rule prevents every ERPNext write (the transport records zero requests).
2. Submit without an approval raises `ApprovalRequired`.
3. An approval for a different payload hash raises `PayloadChanged` and nothing is submitted.
4. A submit timeout triggers a read-back instead of a retry; if the document is submitted, the
   process continues.
5. A document with `docstatus = 1` and no GL entries raises `VerificationError` and the process ends
   in `failed_verification`.
6. The evidence chain verifies and every record shares one correlation id.
7. A second process for the same supplier invoice number reuses the existing draft instead of
   creating another.
8. A rejection is terminal: the workflow returns `REJECTED` and no draft or submit activity runs.
9. A second, conflicting decision on the same request invalidates the approval and stops the flow.
10. A submit whose response is lost is not resubmitted; the read-back reports `already_submitted`.
11. A submit that leaves the document in draft gets exactly one controlled retry, then re-reads.
12. An unreadable read-back reports `SUBMISSION_AMBIGUOUS`, not success and not failure.
13. A cancelled document reports `DISCREPANCY` and is never resubmitted.
14. An approval cannot be used for a different Site, legal entity, customer or process.
15. The GL read requests every field verification uses, and a row that omits a required identity
    field cannot pass.
16. A GL set the Site will not return in full is refused rather than verified in part; an extra row
    beyond the Site's page cap is found, not hidden.
17. The Company's monetary precision is re-derived with the pinned framework precedence, required to
    match the Site's own answer, and applied to expected and actual amounts; an unresolvable or
    contradictory precision fails closed.
22. Every GL read is scoped by voucher number, voucher type and Company, and a count that is too low,
    too high, changes mid-read, or hides a row past a page is refused rather than verified.
23. There is one verification path: no public route can report a successful posting from a balanced
    journal alone.
18. A cancelled entry on a submitted voucher fails verification instead of being filtered out.
19. The normalized record survives the activity serialization boundary, so a fresh activity instance
    or a worker change builds the identical payload.
20. A missing normalized record, or a request that contradicts the document, stops before an approval
    exists.
21. An identical approval retry returns the same approval; a retry that changes the preparer, amount,
    role or policy is an explicit conflict, and concurrent creation cannot produce two active
    authorizations.

## What a reviewer should not conclude

- That the platform can talk to ERPNext. It cannot, until a Site exists.
- That extraction works on real invoices. It has not seen one. The reader is a labelled-field reader
  over Docling text with one supported line-table layout: it handles the layout the tests describe and
  refuses everything else. It is not an invoice-understanding model. A validated parser on a real
  corpus is still a requirement, not a claim.
- That GL verification has been run against a customer Site. It has only run against a fake Site that
  speaks the same HTTP shapes; the field list, the count-based completeness proof and the precision
  resolution are read from the pinned source, not confirmed live.
- That a human correction can be made in production. There is no trusted correction surface: the
  operation requires a verifier-authenticated principal, and no such verifier exists in this
  deployment, so corrections stay unavailable rather than exposed unauthenticated.
- That the evidence chain is durable across workers. The chain is accumulated per activity instance,
  so a worker restart produces a shorter chain over the same steps; durable evidence storage is part
  of Gate A12 and is not implemented.
- That the workflow runs. It has never been scheduled.
- That the approver is authenticated in production. The mechanism exists and is enforced, but there is
  no identity provider: the production verifier refuses every assertion, so no approval can be recorded
  in a deployment (see `docs/security/authorization-model.md`).
- That approvals are durable. The only store is in-memory, marked non-durable, and a deployed worker
  refuses to post on it.
- That a real ERPNext Site enforces anything the way the fake does. The matrix proves platform
  controls; it says nothing about a real deployment.
- That reconciliation exists. It does not, and nothing here would notice a posting made outside the
  platform.

## Path to live

See phases 1 to 5 in `docs/roadmap.md`. Each phase names the exit criteria that convert one mocked
row above into a verified one.
