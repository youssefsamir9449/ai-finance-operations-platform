# C11 and C12: verifying the ledger on a real Site

C11 asks whether the GL ERPNext actually created matches the effect an approved posting implies. C12 asks
whether the Company's monetary precision is resolved from the Site rather than assumed, and whether the
GL set for that posting is complete for that Company.

**Status: both `BLOCKED`.** No staging Site exists in this environment, so no capture has been taken and
nothing has been verified. What exists is the verifier, the capture contract below, and the tests that
prove the verifier refuses everything it should.

## What the verifier does

`src/finance_platform/verification/site_evidence.py` takes one evidence bundle - the Site's own answers
plus the approved snapshot and the GL rows - and runs the same code the platform uses at runtime:

- `domain.precision.resolve_gl_entry_precision` re-derives the precision from the Site's answer for
  **both** GL Entry amount fields and requires them to agree. A capture with one field's answer is not
  enough, because the two can disagree on a Site and choosing one for both is what the runtime refuses.
- `domain.gl.expected_gl` computes the postings the approved snapshot implies, and
  `domain.gl.verify_gl` compares them with the rows the Site returned, attributing every row by voucher
  type, voucher number, Company, account and direction.

## The rule that keeps this honest

A bundle says where it came from: `origin: "live"` or `origin: "fixture"`.

- A **fixture** that verifies comes back `IMPLEMENTED_NOT_VERIFIED`, never `CLOSED`. Verifying a file
  proves the verifier and not the Site, and a test asserts exactly that.
- A **live** C11 capture that verifies can close C11. C12 is a gate-wide claim: it closes only when two live captures from the same Site cover distinct Companies, one at zero decimals and one at three decimals, and every capture passes the Company, requested-voucher, cancellation and completeness checks.
- A bundle missing its Site identity, its capture attribution, the precision answer, the GL rows or the
  counts is `BLOCKED`: there is nothing to verify, which is not the same as nothing being wrong.
- A bundle that verifies but whose checks disagree is `OPEN`, with the failing check named.

## The capture contract

```json
{
  "origin": "live",
  "site_url": "https://staging.erp.example.test",
  "frappe_version": "15.30.0",
  "captured_at": "2026-12-11T21:00:00+00:00",
  "capture_method": "how the capture was taken, so a reader can repeat it",
  "company": "Acme Trading LLC",
  "currency": "USD",
  "voucher_type": "Purchase Invoice",
  "voucher_no": "PI-0001",
  "financial": { "header": {}, "items": [], "taxes": [], "totals": {} },
  "precision": { "debit": {}, "credit": {} },
  "gl_entries": [],
  "count_before": 3,
  "count_after": 3,
  "probe_row_found": false
}
```

`precision.debit` and `precision.credit` are the Site-side method's own answers
(`finance_platform.api.get_company_gl_precision`), unedited. `count_before` and `count_after` are the
reported row counts around the read, and `probe_row_found` says whether a row existed past the reported
count - the same count-and-probe shape the GL reader uses at runtime.

## Taking the capture, when there is a Site

1. Post one approved Purchase Invoice through the platform against the staging Site, so the GL rows are
   the ones the platform caused.
2. Read the precision for both amount fields from the Site, as they were returned. Repeat for a second, distinct Company whose resolved precision is the other required case (zero or three decimals).
3. Read every GL Entry for that voucher, with the fields the contract asks for, and record the counts and
   the probe result.
4. Write the bundle with `origin: "live"` and the exact command used, then verify it. Keep the bundle,
   the command and the output together as the evidence.

## What would close them

| Evidence | Proves |
| --- | --- |
| a live bundle for one posting, `C11` `CLOSED` | the ledger matched the approved effect on the Site |
| a live bundle whose GL was edited by hand to differ, `C11` `OPEN` | the verifier catches a mismatch on real data |
| two live bundles from distinct Companies on the same Site, one zero-decimal and one three-decimal, both passing all row checks, `C12` `CLOSED` | both required precision configurations and their GL sets were evidenced |
| a live bundle where a GL row belongs to another Company, `C12` `OPEN` | the Company completeness check works on real rows |
| a live bundle where the count moved during the read, `C12` `OPEN` | an unstable set is refused, not averaged |

None of these exists here. The tests use fixture bundles, which is why they can prove the refusals and
not the gates.
