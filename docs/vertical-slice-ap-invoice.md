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
| Field mapping and validation | `domain/policies.py` (pure, deterministic) | unit tests, real `Decimal` arithmetic |
| Bounded agent analysis | `EuronClient.start_agent_run` + schema validation of the result | mocked HTTP transport |
| Approval | `domain/approvals.py` gate, payload-hash bound | unit + contract tests |
| Draft creation | `ErpNextClient.create_draft` | mocked HTTP transport |
| Submit after approval | `ErpNextClient.submit` with a pre-submit hash recheck | mocked HTTP transport |
| Read-back verification | `ErpNextClient.verify_posted` (docstatus + GL entries) | mocked HTTP transport |
| Evidence | `domain/evidence.py` hash-linked chain | unit + contract tests |
| Orchestration | `temporal/workflows/ap_invoice.py` | not executed against a Temporal server |

**This is a mock.** No Docling service, no Euron project, no ERPNext Site and no Temporal cluster
exists. Every external call in the tests is served by `httpx.MockTransport` or an in-memory fake.
The workflow file encodes the orchestration; the contract test drives the same activities directly.

## The flow as implemented

```
receive_document ──▶ extract_document ──▶ analyse_with_agent ──▶ validate_rules
                                                                      │
                                              fail ◀──────────────────┤
                                              │                       │ pass
                                              ▼                       ▼
                                        terminal state        request_approval
                                                                      │
                                            reject ◀──────────────────┤ signal
                                              │                       │ approve (hash bound)
                                              ▼                       ▼
                                        terminal state        create_draft
                                                                      │
                                                              recheck payload hash
                                                                      │
                                                                      ▼
                                                                  submit
                                                                      │
                                                                      ▼
                                                          verify_posting (read-back + GL)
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

## What a reviewer should not conclude

- That the platform can talk to ERPNext. It cannot, until a Site exists.
- That extraction works on real invoices. It has not seen one.
- That the workflow runs. It has never been scheduled.

## Path to live

See phases 1 to 5 in `docs/roadmap.md`. Each phase names the exit criteria that convert one mocked
row above into a verified one.
