# Release gates

Gates are ordered by dependency. A gate closes only when every condition is met **and evidenced**; a
gate never opens because a role, a permission or a provider exists. Labels used throughout:

`accepted decision` · `initial-launch requirement` · `future capability` · `pre-launch gate` ·
`implemented` · `unit-tested` · `integration-tested` · `live-verified`

Today every gate is open. Nothing in this repository is `integration-tested` or `live-verified`
against a real external system.

## Gate A — Initial customer launch (Viewer only)

| # | Condition | State |
| --- | --- | --- |
| A1 | An isolated ERPNext Site and database per customer, with its own URL | design-only |
| A2 | Individual customer accounts, no shared logins | design-only |
| A3 | Read-only roles: no `create`, `write`, `submit`, `cancel`, `delete`, `amend`, `import` | design-only |
| A4 | No public-file exposure of customer documents (private files only) | design-only |
| A5 | Service credentials separate from every human identity | design-only (adapter pattern exists, unit-tested) |
| A6 | Agency employee permissions individually assigned and auditable, per Site and Company | design-only |
| A7 | No cross-customer access, tested | design-only |
| A8 | Backup and restore tested for that Site | design-only |
| A9 | Data location documented for every in-scope system for that customer | design-only (inventory defined in ADR-0013) |

## Gate B — Contributor access

| # | Condition | State |
| --- | --- | --- |
| B1 | The exact permitted operations are defined in writing | design-only |
| B2 | Server-side permissions verified for each of them | design-only |
| B3 | Every change auditable to a person | design-only |
| B4 | Direct API access cannot bypass the restrictions | design-only |
| B5 | No ability to post, cancel or change the ledger | design-only |
| B6 | A test proves a Contributor cannot submit, through the UI and through the API | design-only |

## Gate C — Posting Authority

Cannot close until reconciliation (ADR-0011) is implemented and verified. **Posting authority never
opens before reconciliation works**, and never merely because an ERPNext role exists.

| # | Condition | State |
| --- | --- | --- |
| C1 | Reconciliation implemented and covers manual UI postings and direct API postings | design-only |
| C2 | Coverage includes cancellations, reversals, amendments and follow-on documents | design-only |
| C3 | Every required posting matches a valid approval with the exact payload hash | design-only |
| C4 | Unmatched and unexpected effects are detected, not silently ignored | design-only |
| C5 | Missed events are recovered by independent periodic reconciliation | design-only |
| C6 | Discrepancies are escalated and reviewed, with a resolution record | design-only |
| C7 | Read-back and expected-ledger-effect verification are tested end to end | design-only |
| C8 | Security tests prove posting permission cannot bypass the authorization policy | design-only |
| C9 | The grace-window behaviour is tested: delayed visibility is not reported as missing | design-only |

## Gate D — Break-glass readiness

| # | Condition | State |
| --- | --- | --- |
| D1 | JIT elevation path documented and exercised in a drill | design-only |
| D2 | Sealed credential path documented, with retrieval alerting | design-only |
| D3 | Activation alerts reach the owner | design-only |
| D4 | Audit evidence retained outside the administered system | design-only |
| D5 | Revocation verified: sessions killed **and** API keys deleted or rotated | design-only |
| D6 | A post-incident review template exists | design-only |
| D7 | A recovery path exists for identity-plane failure | design-only |

## Gate E — Multi-region or on-premises expansion

| # | Condition | State |
| --- | --- | --- |
| E1 | Deployment target abstraction implemented (ADR-0013) | design-only |
| E2 | Region and residency assessment complete for the target geography | design-only |
| E3 | Service availability verified in that region, service by service | design-only |
| E4 | Residency verified across the whole data plane, including backups, logs and processors | design-only |
| E5 | Portability plan and its provider-specific dependencies documented per target | design-only |
| E6 | On-premises management pattern chosen and its trust boundary documented | design-only |

## Rules

1. **No gate opens on a role, a permission, a provider or a document.** Each opens on evidence.
2. **Posting Authority is last.** Reconciliation (Gate C) precedes it and is never treated as a
   follow-up audit feature.
3. **Provider selection is never a prerequisite for portability.** The abstraction comes first.
4. **A gate that cannot be evidenced stays open** and is reported as open, not as "in progress".
