# Reuse decisions

Two questions per candidate: **how** is it reused (API, deployment, code, pattern) and **why** that
way. The rule from ADR-0006 applies: no GPL-3.0, AGPL-3.0 or MPL-2.0 code enters this repository.

## Adopted as complete systems, consumed over APIs

| System | Reuse method | What we take | What we deliberately do not take |
| --- | --- | --- | --- |
| ~~Fuorix~~ (**retired**, ADR-0015) | Was: deploy unmodified and call `/api/v1` | Nothing now. Its roles are covered natively: Frappe CRM for leads, contacts, organizations and deals, agency ERPNext for quotations, projects, tasks, timesheets, invoices and payments | Its invoice/payment model as accounting; its RBAC as our authorization; its frontend. Not deployed, not called, not required |
| Euron | Deploy unmodified; call `/api/v1` | Agent definitions, runs, budgets, tool approvals, run history | Its project boundary as proof of isolation; its run state as finance process state |
| ERPNext | Deploy unmodified, one Site per customer; call REST | The whole accounting domain | Any schema, controller or report code; any balance copy |
| Frappe Press | Deploy unmodified; call `/api/method/press.api.*` | Site lifecycle, backups, monitoring | Bench/server/database management logic; Press state as our state |
| Temporal | Run a cluster; use the Python SDK | Durable execution | Any custom workflow engine, retry framework or job table |
| Docling | Call as a library in an isolated service | Parsing and layout extraction | Any parser code; any business validation |
| OpenBao | Deploy unmodified; call KV v2 | Secret storage and access audit | Any secret in configuration or code |
| SeaweedFS | Optional deployment behind the S3 contract | S3-compatible storage | A hard dependency before requirements are assessed |

## Code reuse candidates, assessed and deferred

### Ledgic (MIT) — AP domain logic

| Candidate | Path at pinned commit | Why it is attractive | Decision |
| --- | --- | --- | --- |
| Invoice line matching against contract prices | `services/core/app/domain/match_engine.py` (`match_line`, `match_invoice`) | A real two/three-way matching engine with `Decimal` money | **Deferred.** Semantics are tied to Ledgic's `QtyResult`/contract model, which assumes its own schema. Re-implementing the rule set in `domain/policies.py` against the ERPNext document model is smaller than adapting it, and avoids carrying a schema we do not own. |
| Duplicate detection | `domain/duplicates.py` (`trigram_similarity`, `phash_similarity`, `score`, `best_match`) | Useful similarity scoring for near-duplicate invoices | **Deferred.** Duplicate detection in WF-02 is an exact supplier-invoice-number query against the Site, which is authoritative. Fuzzy matching is a later enhancement; if adopted, the MIT-licensed functions can be copied with attribution. |
| Fraud signals | `domain/fraud.py` (`bank_fingerprint`, `amount_z`, `screen`) | Bank-account fingerprinting and amount anomaly scoring | **Deferred.** Attractive and small. Needs a history store the platform does not have yet. Recorded as the first code-reuse candidate when the evidence store exists. |
| Extraction gate | `domain/gate.py` (required-field weights) | Field completeness scoring | **Deferred.** Simple enough to re-implement as validation rules. |

### Moneyhelper (MIT) — finance calculations

| Candidate | Path at pinned commit | Why it is attractive | Decision |
| --- | --- | --- | --- |
| Integer-cent arithmetic and balance assertion | `backend/app/calculations/gl.py` (`to_cents`, `line_totals`, `assert_balanced`) | Correct approach to money | **Not copied.** The platform uses `Decimal` with an explicit currency exponent, and asserts double-entry balance from ERPNext GL entries. Same idea, independent implementation. |
| Tax computation helpers | `backend/app/calculations/tax_vat.py`, `tax_cit.py` | VAT/CIT logic | **Rejected.** Tax is computed by ERPNext from the Site's tax templates; duplicating it would create a second tax authority. |
| Automation runner | `backend/app/automation_runner.py` | Workflow execution with history | **Rejected.** Temporal owns this. Adopting a second runner is exactly the duplication this repository forbids. |

### Previous implementation (`ai-finance-operations-company`, owner-owned, no licence file)

| Candidate | Why | Decision |
| --- | --- | --- |
| Approval and tenant-boundary tests (`backend/tests/test_approvals.py`, `test_tenant_boundaries.py`, `test_permissions.py`) | They encode hard-won invariants | **Read as a specification, not copied.** The invariants are re-expressed in `tests/security/` and `domain/approvals.py`. |
| Shared contract shapes (`shared-contracts/schemas`) | Typed API shapes | **Not copied.** The new platform's contracts follow the upstream systems' shapes, which the old repository did not have access to. |
| Worker architecture (`workers/*`) | It is the thing being replaced | **Rejected.** Temporal replaces it. |

## Code actually copied in this bootstrap

**None.** Every file in `src/` is written for this repository. Patterns that resemble upstream code
(money in `Decimal`, idempotency keys, structured logging) are standard practice and are not copied
text. If that changes, the entry goes in this file with repository, commit, path and attribution
before the copy lands.
