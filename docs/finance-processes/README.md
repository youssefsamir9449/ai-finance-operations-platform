# Finance process families

Every family is a Temporal workflow built from deterministic activities, agent tasks, policy checks,
human approvals and verified ERPNext operations. The families share one contract, stated once here
and not repeated per document.

## The shared contract

Every finance process has:

1. **Typed input and output.** A pydantic model in, a pydantic model out. No untyped dicts.
2. **Evidence provenance.** Every input document, extraction, agent run, rule result, approval and
   external operation is recorded with a correlation id and a payload hash.
3. **Deterministic decimal validation.** All monetary arithmetic in `Decimal`; an agent's numbers
   are discarded and recomputed.
4. **An idempotency key per external write**, derived from the business payload.
5. **Retry safety.** Activities declare what is retryable; business failures are non-retryable and
   terminal.
6. **Authorization at each external operation**, re-checked in the gateway, not inherited from an
   earlier step.
7. **Approval against the exact payload**, invalidated when a material field changes.
8. **Read-back verification** of the ERPNext document and its accounting effect.
9. **A traceable audit history** joining platform evidence to ERPNext documents.

## Families

| ID | Family | Authoritative output | Status |
| --- | --- | --- | --- |
| WF-00 | Customer financial data intake | Stored document + extraction artifact | specified |
| WF-01 | Bookkeeping and transaction processing | ERPNext Journal Entry | specified |
| WF-02 | Accounts payable | ERPNext Purchase Invoice (+ Payment Entry) | specified; workflow and activities implemented for one supplier invoice, mocked tests |
| WF-03 | Accounts receivable | ERPNext Sales Invoice | specified |
| WF-04 | Bank reconciliation | ERPNext Bank Transaction / Payment Entry matching | specified |
| WF-05 | GL preparation and adjustments | ERPNext Journal Entry (adjustment) | specified |
| WF-06 | Month-end and year-end close | ERPNext period close + reporting pack | specified |
| WF-07 | Financial reporting | Report artifacts sourced from ERPNext | specified |
| WF-08 | FP&A | Analysis artifacts, never postings | specified |
| WF-09 | Treasury and cash management | Payment instructions + ERPNext Payment Entry | specified |

"Specified" means the process is described and its boundary is decided; it is not implemented.
Only WF-02 has code, and only for the single-invoice path.

## Common states

```
received → extracting → extracted → analysing → validated → awaiting_approval
        → approved → drafting → draft_created → submitting → submitted
        → verified → completed
                    ↘ rejected | validation_failed | approval_expired | failed_verification
```

`verified` is the only state in which a process may report that an accounting document exists.
`failed_verification` is terminal and requires a human.
