# AI Finance Operations Platform

An integration platform for an AI-operated finance operations agency. It connects systems that
already do their job well and adds only the coordination, finance-domain rules, authorization and
evidence that none of them provide: **Frappe CRM** for the agency's sales CRM, **ERPNext** for the
agency's own operations and accounting and, one Site per customer, as the accounting system of
record, **Euron Open AgentOS** for agent execution, **Frappe Press** for Site infrastructure,
**Temporal** as the single finance process engine, **Docling** for document extraction, **OpenBao**
for secrets, S3-compatible object storage, and OpenTelemetry for instrumentation.

The agency stack is native Frappe ([ADR-0015](docs/architecture/architecture-decisions/ADR-0015-retire-fuorix-adopt-native-frappe-stack.md), with the Agency Site version baseline in [ADR-0016](docs/architecture/architecture-decisions/ADR-0016-agency-site-frappe-16-baseline.md)):
CRM and the agency's ERPNext run on one agency Site, separate from every customer Site.

The platform does not rebuild any of them. It decides who may act, in which customer's environment,
on which payload, with which approval, and it records verifiable evidence that the resulting
accounting document exists in the customer's own ERPNext Site.

## What this platform is

| It is | It is not |
| --- | --- |
| A thin integration and finance-orchestration layer | A CRM, ERP, general ledger or accounting database |
| The owner of finance process definitions, approval policy and cross-system authorization context | An agent runtime (Euron owns that) |
| The owner of immutable approval snapshots and evidence metadata | A document parser (Docling owns that) |
| The client-to-Site and client-to-agent mapping authority | A hosting or Site-management platform (Press owns that) |
| The place where idempotency and posting verification are enforced | A second workflow engine (Temporal owns that) |

The platform never keeps a competing general ledger, an accounting balance database, a CRM, a
contract system, an agent runtime, a document parser, a secrets product or a second workflow
engine. Platform-side journal drafts, extraction records, review records and approvals are
**workflow artifacts**, not accounting records. A manually recorded external posting id is not
proof of posting: posting is verified by reading the ERPNext document back.

## System map

```
                    ┌──────────────────────────────────────────┐
   customers,       │   AI Finance Operations Platform         │
   staff, agents ──▶│   (this repository)                      │
                    │   policy · authorization · approvals ·   │
                    │   evidence · integration gateway         │
                    └───┬───────┬────────┬────────┬────────┬───┘
                        │       │        │        │        │
              ┌─────────▼──┐ ┌──▼─────┐ ┌▼───────┐ ┌▼─────┐ ┌▼────────┐
              │ Agency     │ │ Euron  │ │ERPNext │ │Press │ │ OpenBao │
              │ Frappe:    │ │ agents │ │ Sites  │ │infra │ │ secrets │
              │ CRM+ERPNext│ │        │ │(per    │ │      │ │         │
              │            │ │        │ │customer│ │      │ │         │
              └────────────┘ └────────┘ └────────┘ └──────┘ └─────────┘
                        │            │
                  ┌─────▼─────┐  ┌───▼──────┐
                  │ Temporal  │  │ Docling  │
                  │ finance   │  │ document │
                  │ processes │  │ extraction│
                  └───────────┘  └──────────┘
```

Ownership of every record is listed in [docs/architecture/data-ownership.md](docs/architecture/data-ownership.md).
The boundaries between systems are in [docs/architecture/system-boundaries.md](docs/architecture/system-boundaries.md).

## Repository layout

```
docs/architecture/     system context, boundaries, data ownership, isolation, process engine, ADRs
docs/integrations/     one contract document per integrated system, grounded in pinned source
docs/finance-processes/ process families WF-00..WF-09, with WF-02 (accounts payable) specified
docs/security/         threat model and authorization model
docs/reuse/            source inventory, reuse decisions, licence register
src/finance_platform/  the platform: config, logging, api, domain, integrations, temporal, security
tests/                 unit, contracts, security, integration
```

## What actually works today

This is a foundation bootstrap, not a working finance operation. The table below is the honest
state of every piece. Anything not listed as implemented has no runtime behaviour.

| Capability | State |
| --- | --- |
| Configuration loading and environment safety checks | implemented, unit tested |
| Structured JSON logging with correlation ids and secret redaction | implemented, unit tested |
| `/healthz`, `/readyz`, `/version` endpoints | implemented, tested |
| Decimal money type, deterministic AP validation rules | implemented, unit tested |
| Approval lifecycle: single-use authorization, compare-and-set transitions, canonical tenant-bound snapshot, explicit approve/reject | implemented, tested against mocks |
| Authenticated approver identity | verifier protocol implemented; **no identity provider, so no approval can be recorded in a deployment** |
| Durable approval storage | **not implemented**: in-memory store only, marked non-durable, and a deployed worker refuses to post on it |
| Actor authorization: least-privilege role baselines, grant ceiling, customer and legal-entity scope | implemented, unit tested |
| Integration gateway: actor/customer/Site/entity/operation/credential validation before any adapter call | implemented, unit tested |
| Adapter contracts for Frappe CRM, the agency ERPNext operations, Euron, the customer ERPNext Sites, Frappe Press, Docling and OpenBao | implemented as typed HTTP clients, tested against mocked transports only |
| Temporal workflow and activities for the AP invoice process | implemented, exercised against a mocked activity layer; not run against a live Temporal cluster in CI |
| Submit boundary: gateway scope check, boundary revalidation, atomic single-use claim, then read-back after every outcome | implemented, tested against mocks |
| Expected accounting effect verified against the GL entries ERPNext created (accounts, side, amounts, party, dimensions) | implemented, tested against ERPNext-shaped records through the real adapter; **not run against a real Site** |
| GL Entry contract: complete field list, mandatory identity fields, three exact query filters, a v2 count with an extra-row probe and a re-read, fail-closed on an incomplete set, and one verification path with no balance-only success | implemented, unit and contract tested; the field list is read from the pinned doctype, not from a live Site |
| Per-Company monetary precision re-derived with the pinned framework precedence and required to match the Site's own answer, applied to expected and actual amounts, with a one-minor-unit FX tolerance | implemented, unit and contract tested; **the Site-side method it reads from is a required extension that is not installed anywhere** |
| Cancelled GL entries refused on a submitted voucher instead of filtered out | implemented, unit and contract tested |
| Normalized invoice travels between activities as a value; no instance memory, no request fallback, every payload field carries a recorded origin | implemented, contract tested over the real data converter |
| Approval request idempotency: exact retry returns the same approval, a changed authorization context is an explicit conflict, creation is atomic | implemented, unit tested in-process; **a durable store is Gate A12** |
| Document normalisation: the document is the authority for the supported fields and one labelled line-table layout, conflicts and gaps stop the flow, human corrections are bound to a verifier-authenticated principal | implemented, unit tested; **a labelled-field reader, not validated on a real corpus, and the correction surface is deliberately unavailable without an identity provider** |
| Live connections to the agency Frappe Site, Euron, customer ERPNext Sites, Press, Docling and OpenBao | **not configured, never executed** |
| Postgres schema, row-level security, evidence persistence | designed in docs, **not implemented** |
| HTTP approval interface for humans | domain service only; HTTP surface lands with the vertical slice |
| Authenticated approver identity (SSO, signed approval) | **not implemented**; the approver is an asserted actor id |
| Reconciliation of the ledger against platform approvals | **not implemented** (ADR-0011); required before any human holds Posting Authority |
| Customer-facing ERPNext Site, roles, User Permissions | **not implemented** (ADR-0010); pre-launch gates only |

No document in this repository claims a live integration works. Where a contract is a mock or an
interface only, it says so in the same paragraph.

## Quick start

Requires **Python 3.14.x** (`>=3.14,<3.15`), the same line the Agency Bench runs, because the pinned
Frappe source requires it. `.python-version` pins 3.14 for development and Pyright checks against 3.14.
`deploy/agency-site/environment.lock.json` records the interpreter for the Bench and the platform
together.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # fill in nothing; the bootstrap runs with integrations unconfigured
pytest -q
uvicorn finance_platform.api.app:app --reload
curl -s localhost:8000/healthz
curl -s localhost:8000/readyz | jq
```

`/healthz` reports liveness only. `/readyz` reports, per dependency, whether it is configured and
returns 503 when a dependency the deployment requires is missing. With `FINPLAT_ENVIRONMENT=local`
it answers `ready` and lists every integration as `unconfigured`; with `staging` or `production` it
answers 503 and names exactly what is missing, rather than pretending to be ready.

## Security posture

Customer isolation, legal-entity authorization, per-customer credentials, approval/execution
separation and evidence correlation are design requirements, not later hardening. Enforcement lives
in this backend and in the integration gateway, never in prompts or agent instructions. See
[docs/security/threat-model.md](docs/security/threat-model.md) and
[docs/security/authorization-model.md](docs/security/authorization-model.md).

Secrets never live in this repository, in configuration files, in logs or in agent prompts. They
are read from OpenBao at runtime and held as `SecretStr` for the lifetime of a call.

## Status and provenance

- Source systems reviewed and pinned at exact commits: [docs/reuse/source-inventory.md](docs/reuse/source-inventory.md).
- Agency Site exact app SHAs and reproducible Bench bootstrap: [deploy/agency-site/README.md](deploy/agency-site/README.md) and [apps.lock.json](deploy/agency-site/apps.lock.json). Customer Sites retain independent version pins.
- Licence analysis, including why GPL/AGPL systems are consumed over their APIs rather than copied:
  [docs/reuse/license-register.md](docs/reuse/license-register.md).
- No third-party source code is included in this repository. See [LICENSE](LICENSE).
- Roadmap for the first end-to-end finance process: [docs/roadmap.md](docs/roadmap.md).

## Licence

Proprietary, all rights reserved. See [LICENSE](LICENSE).
