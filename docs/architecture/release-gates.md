# Release gates

Gates are ordered by dependency. A gate closes only when every condition is met **and evidenced**; a
gate never opens because a role, a permission or a provider exists. Labels used throughout:

`accepted decision` · `initial-launch requirement` · `future capability` · `pre-launch gate` ·
`implemented` · `unit-tested` · `integration-tested` · `live-verified`

Today every gate is open. Nothing in this repository is `live-verified` against a real external
system. Some conditions are `implemented` and `unit-tested`, and some are `mocked
integration-tested`; those labels say what was exercised, and none of them closes a gate that needs a
real Site, a real identity provider or a real Temporal cluster.

Four states are kept apart throughout, and a gate's evidence names which one it has:

| State | What it means |
| --- | --- |
| `implemented` | The code path exists and is the one production calls |
| `unit-tested` | Tests drive that code path with deterministic doubles |
| `mocked integration-tested` | Tests drive the real adapter, request builder and response validation against an `httpx` transport double that speaks the upstream shapes |
| `live-verified` | The behaviour was observed against a real external system, with evidence. **Nothing in this repository is here** |

A passing mock test never closes a live gate: a mocked 2xx is not a Site's permission check, and a
mocked Temporal connection is not a reachable cluster.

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
| A10 | **Service-by-service regional availability assessment for the actual first deployment target**, completed before a provider and region are committed to and before any infrastructure commitment to a customer | design-only |
| A11 | **Qualified legal review completed** before any customer-facing contractual commitment about residency, localisation, cross-border transfer, retention or deletion | design-only; not started |
| A12 | **Durable approval persistence**: approvals and posting claims survive restart and coordinate across workers, with compare-and-set transitions and an atomic create-or-get on a uniqueness constraint | `IMPLEMENTED_NOT_VERIFIED`. A durable store exists (`storage/sql_approvals.py`), tested against **SQLite only**; `migrations/0002_approvals.sql` is shipped for PostgreSQL but **has never been executed against a PostgreSQL server**, so that compatibility is unverified; Staging/Production refuse to compose without `FINPLAT_APPROVALS_DB_PATH`, and **no staging deployment or restart has been observed** |
| A13 | **Authenticated approver identity**: a configured identity provider resolves assertions into principal claims; the platform verifier refuses everything until then | `BLOCKED`. A configurable OIDC verifier exists (`security/oidc.py`) and refuses without an issuer, an audience and trusted keys; it is tested against **keys the tests generate**, including real JWS ES256 raw signatures, and **no identity provider exists here**, so no real assertion, key rotation or live JWKS has been verified |
| A14 | **Agency and customer authorization scopes enforced on the real execution paths**: CRM, agency ERPNext, customer ERPNext reads, drafts, GL readback, evidence reads and Euron runs all authorize before any outbound call; an adapter composed without an authorization dependency refuses everything; the agency transport reaches only its own DocTypes by any path, and its Company-scoped reads are filtered to the agency's Company and checked on the answer | implemented, unit-tested against mocked transports; **not live-verified**, and no Site's own permissions have been inspected (A18) |
| A15 | **Durable idempotency for external writes**: stable key, payload fingerprint, unique-key claim, stored remote reference, conflict on a reused key with a different payload, uncertain state for an ambiguous outcome, reconciliation instead of blind retry, and compare-and-set on every state transition so a stale attempt loses the race instead of overwriting a settled record | implemented, tested against the real store and the shipped migration; **remote reconciliation needs the `platform_operation_key` custom field on the Site, which no Site has been inspected for** |
| A16 | **Fail-closed readiness**: the default application probes the agency Site's DocTypes and Temporal connectivity, reports `not_probed` rather than a pass, and validates the Frappe envelope instead of trusting a 2xx | implemented, unit-tested with a deterministic probe; **no real Site or Temporal cluster has answered** |
| A17 | **Per-customer credential resolution**: each customer's Site and OpenBao secret path come from that customer's binding, with no global customer credential and no fallback to another customer's or the agency's credential | implemented, unit-tested; **no OpenBao deployment has been read** |
| A18 | **Agency Site permission and locking boundary**: inspect integration-user roles and User Permissions; prove the one bounded `frappe.get_list()` call applies real role/User/owner/share/hook and field-level permissions; prove conditional writes lock before loading and preserve concurrent unrelated changes | `BLOCKED`. No live Frappe 15 / MariaDB Site has been tested. Closure requires the configured agency Company, real permission tests and hook review, 500/501 result-boundary tests, Company isolation, independent transactions proving lock-first update preservation and rollback. The single query prevents page-to-page permission-condition reevaluation but does not snapshot Redis or arbitrary hook state; see `docs/security/a18-site-permissions.md` |
| A19 | **A durable customer registry**: the production worker must read customer bindings from durable, tenant-isolated storage that can be updated while the worker runs. Until it exists the worker refuses to start outside local and CI | `IMPLEMENTED_NOT_VERIFIED`. A durable registry exists (`storage/sql_registry.py`, `migrations/0003_customer_registry.sql`): bindings are keyed by customer, read per call, and a customer with no Site binding or no credential reference is refused rather than defaulted. Staging and Production refuse to compose without `FINPLAT_REGISTRY_DB_PATH`; **not verified in a staging environment**. The runtime registry is SQLite only: there is no PostgreSQL adapter and no row-level security policy, and both are follow-up work (issues #14 and #15) |

### Gate A10 — what the availability assessment must contain

It is not enough to know that a region exists. The assessment covers what **the proposed deployment
genuinely requires**, and it distinguishes required from optional:

| Category | Required for a first deployment? |
| --- | --- |
| Compute | Required |
| Block storage | Required |
| Object storage | Required |
| Virtual networking and VPC | Required |
| Network security controls (security groups, ACLs, firewall) | Required |
| Load balancing and ingress | Required |
| DNS and TLS certificate handling | Required |
| Key management and encryption | Required |
| Backup and restore | Required |
| Disaster recovery capability | Required |
| Monitoring and observability (metrics, logs, traces for OpenTelemetry export) | Required |
| Container or orchestration, if the deployment shape needs it | Decide per design, then treat as required |
| Connectivity between components | Required |
| Cloud Connect / cross-region or on-premises links | **Optional** — not required for a single-region first deployment |
| Managed database service, managed queue, CDN, WAF | **Optional** — only if the design adopts them |

For every **required** service the evidence records: provider, region identifier, exact service name,
availability in that region, limitations and quotas, the official source URL, the date checked, and any
workaround with its regional and security implications.

**If a required service is unavailable in the chosen region, Gate A stays open** until a reviewed
alternative is documented — a different region, a different provider, a different architecture, or an
explicit accepted limitation signed off by the owner. A workaround that moves data to another geography
is a residency decision (ADR-0013), not an infrastructure detail.

### Gate A11 — legal review

Required before any customer-facing contractual commitment about data residency, localisation,
cross-border transfer, retention or deletion. The review considers the actual data flows and the
ADR-0013 inventory: ERPNext Sites and databases, original and derived documents, object storage,
evidence and audit records, PostgreSQL, Temporal history and payloads, Euron runs and agent logs,
Docling processing and temporary files, OpenBao and its audit records, backups and DR copies, logs,
traces and monitoring exports, LLM inference providers, sub-processors, and support and debugging
access.

It must cover cross-border processing and transfer obligations; whether localisation requirements apply
to the customer's actual data categories; whether they reach backups, derived artifacts, logs and DR
copies; retention versus deletion requests; what customer contracts must disclose about processing
locations and sub-processors; and any approvals, licences or permits counsel identifies.

**This repository gives no legal advice and draws no conclusion about Egyptian law.** No claim is made
that hosting in Egypt makes anything compliant, that all accounting data is personal data, that the
rules are the same for every customer or jurisdiction, or that any review has taken place. The review is
an outstanding pre-contractual requirement, and its outcome is recorded against that customer's
deployment and data-residency policy.

## Gate B — Contributor access

| # | Condition | State |
| --- | --- | --- |
| B1 | The exact permitted operations are defined in writing | design-only |
| B2 | Server-side permissions verified for each of them | design-only |
| B3 | Every change auditable to a person | design-only |
| B4 | Direct API access cannot bypass the restrictions | design-only |
| B5 | No ability to post, cancel or change the ledger | design-only |
| B6 | A test proves a Contributor cannot submit, through the UI and through the API | design-only |

## Gate C — Human Posting Authority

This gate governs **a person with ERPNext submit rights acting in the ERPNext interface**, outside the
platform's approval chain. It does not govern the platform's own service account, which submits only
documents this platform created and a human approved, with a read-back and an evidence record (Phase 1
in `docs/roadmap.md`, and Gate A5/A6 for the credential boundary). The two are different capabilities:
the platform's posting is constrained by its own code and approval record, so reconciliation would be
checking it against itself. Human posting has no such constraint, which is exactly why it cannot open
until reconciliation exists.

Cannot close until reconciliation (ADR-0011) is implemented and verified. **Human posting authority
never opens before reconciliation works**, and never merely because an ERPNext role exists.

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
| C10 | Approvals are single-use authorizations, revalidated at the submission boundary, with replay and concurrency protection verified against a real Site | `BLOCKED`. The store's single-use and concurrency behaviour is tested locally on SQLite, and `python -m finance_platform.storage.approval_contention` proves one winner **and** the claim the store persisted, against whichever backend it is pointed at; **it has only ever run against SQLite here**, and no staging Site, durable backend, replay or second-operation refusal has been exercised, so the gate stays closed |
| C11 | The expected accounting effect is verified against the GL entries a real Site creates, including tax distribution, payable posting and dimensions | `BLOCKED`. A verifier for captured Site evidence exists (`verification/site_evidence.py`): it re-derives the precision from the Site's answer for both amount fields and compares the GL rows with the expected effect. A fixture bundle returns `IMPLEMENTED_NOT_VERIFIED` and never closes the gate; **no capture has been taken from a Site** |
| C12 | The Company's configured monetary precision, the GL completeness proof and the cancelled-entry refusal are confirmed against a real Site, including a zero-decimal and a three-decimal Company, and the required Site-side precision extension (`finance_platform.api.get_company_gl_precision`) is installed with its dedicated role and Company scoping | `BLOCKED`. The verifier checks every row's Company, requested voucher type and number, rejects cancelled rows, and requires stable complete reads. Closing additionally requires live captures from two distinct Companies on the same Site: one zero-decimal and one three-decimal. **No capture has been taken from a Site** |
| C13 | Each customer Site has the versioned complete Purchase Invoice matching method installed and verified with its dedicated integration principal/role and explicit Company allowlist; hidden invoices remain visible to that narrowly scoped method despite normal User Permission and custom permission-query filtering; bounded overflow and response attestation are verified on Frappe v15/v16 | implementation and Platform contract tests in place; no customer Site installed or capability response verified live |
| C14 | The Purchase Invoice identity reservation is proven on supported ERPNext v15/v16 with MariaDB: two independent transactions and the actual Platform request plus Desk/REST HTTP creation paths cannot commit duplicate Purchase Invoices for the same `(company, bill_no, supplier)`; exactly one reservation exists per identity; the loser returns the actual winning Draft; a rolled-back transaction leaves neither; the backfill refuses a Site that already holds duplicates; Capability verifies the runtime hook, version-specific isolation variable, and `innodb_snapshot_isolation=OFF` wherever that setting exists | current-read recovery and versioned readiness checks are implemented; supplier/company scope and five-scenario evidence tests are added. The live harness still calls the Site Python API and native `Document.insert()` directly, not real HTTP Platform/Desk/REST routes. No supported MariaDB Bench run, real HTTP/authentication proof, customer-Site installation or Backfill verified. MariaDB 11.8 default ON is refused until configured OFF; OPEN |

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

**Gate A verifies the first target. Gate E verifies each new one.** A region that passed Gate A is not
thereby approved for the next customer, and a second region needs its own availability assessment,
residency policy and legal position.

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
2. **Human Posting Authority is last.** Reconciliation (Gate C) precedes it and is never treated as a
   follow-up audit feature. Platform-controlled posting through the service account is a separate,
   narrower capability and does not wait for reconciliation, because every document it can submit is
   one the platform created and a named human approved against its exact payload.
3. **Provider selection is never a prerequisite for portability.** The abstraction comes first.
4. **A gate that cannot be evidenced stays open** and is reported as open, not as "in progress".
5. **Customer Posting Authority stays disabled** until reconciliation works and Gate C closes. The
   platform's own posting path is narrower: it can only submit a document the platform created and a
   human approved against its exact payload, and it is disabled in this repository because the durable
   approval store (A12) and the identity provider (A13) do not exist.
