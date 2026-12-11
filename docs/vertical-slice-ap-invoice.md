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
| Normalisation | `domain/finance_processes/extraction.py`: the document is the authority for the supported fields, with per-field evidence; a contradiction raises `ExtractionConflict`, a missing field `ExtractionIncomplete`, and a human correction is the only route for an unsupported value | unit + contract tests |
| Field mapping and validation | `domain/policies.py` (pure, deterministic) | unit tests, real `Decimal` arithmetic |
| Bounded agent analysis | `EuronClient.start_agent_run` + schema validation of the result | mocked HTTP transport |
| Approval | `domain/approvals.py`: single-use authorization with a compare-and-set lifecycle, bound to customer, process, workflow instance, Site, legal entity, Company and a canonical snapshot | unit + contract + security tests |
| Approver identity | `security/identity.py`: verifier protocol, refusing production verifier, explicit test verifier | unit + security tests; **no provider exists** |
| Draft creation | `ErpNextClient.create_draft` | mocked HTTP transport |
| Submit after approval | `submit_document`: gateway scope check, boundary revalidation, atomic claim, `ErpNextClient.submit`, read-back after every outcome | mocked HTTP transport |
| Read-back verification | `verify_posting`: docstatus plus the expected accounting effect (`domain/gl.py`) compared against the GL entries ERPNext created | unit + contract tests, ERPNext-shaped records |
| Evidence | `domain/evidence.py` hash-linked chain | unit + contract tests |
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

## What a reviewer should not conclude

- That the platform can talk to ERPNext. It cannot, until a Site exists.
- That extraction works on real invoices. It has not seen one. The reader is a labelled-field parser
  over Docling text: it handles the layouts the tests describe and refuses everything else. A validated
  parser on a real corpus is still a requirement, not a claim.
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
