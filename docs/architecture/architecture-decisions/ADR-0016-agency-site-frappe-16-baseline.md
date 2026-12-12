# ADR-0016: Pin the Agency Site to Frappe 16

- **Status**: accepted
- **Date**: 2026-12-12
- **Supersedes**: the version-compatibility baseline in [ADR-0015](ADR-0015-retire-fuorix-adopt-native-frappe-stack.md) only

## Context

ADR-0015 selected native Frappe CRM and ERPNext for the agency's own operations, running together
on one Agency Site and separately from every customer Site. Its first source pins were on the Frappe
17 development line. The Agency Site now needs a stable Frappe 16 baseline, with ERPNext 16 and
Frappe CRM 16.8.0.

This decision changes the Agency Site version baseline only. It does not change which system owns
CRM data, agency accounting, customer books, workflow state, approvals or evidence.

## Decision

The one Agency Bench and Agency Site use these exact source commits. The machine-readable lock is
[apps.lock.json](../../../deploy/agency-site/apps.lock.json).

| Component | Ref | Version | Exact commit | Declared Frappe dependency |
|---|---|---:|---|---|
| Frappe Framework | `version-16` | 16.65.0 | `314dec450f578db4f4cd1987b152563648b32010` | - |
| ERPNext | `version-16` | 16.63.0 | `316a03a7b660b672b40f23c75c920128a924669e` | `>=16.60.0,<17.0.0` |
| Frappe CRM | `v16.8.0` | 16.8.0 | `b625726a5a02a1610c8e4d79ddc907a5a7220638` | `>=16.0.0,<17.0.0` |

The pinned Frappe 16.65.0 satisfies both application dependency ranges. The Frappe Framework
requires Python `>=3.14,<3.15`, so the Agency Bench uses Python 3.14. ERPNext also requires Python
`>=3.14`.

CRM and ERPNext are installed on the same Agency Site. CRM 16.8.0 includes ERPNext integrations
and document hooks. Do not split CRM and ERPNext across separate Sites.

## Customer Site isolation and version policy

Customer ERPNext Sites remain independent from the Agency Site in database, credentials, Company
scope and lifecycle. This decision does not pin customer Sites to Frappe 16 or trigger a customer
upgrade.

The customer-side `site_extension/pyproject.toml` continues to declare Frappe and ERPNext
`>=15.0.0,<17.0.0`. Customer Sites may remain on another supported major within that declared
range, subject to the matching Site extension and adapter contract. The Agency Site lock must never
be applied to a customer Site.

## Adapter compatibility checks

The selected source pins were checked for:

- Frappe v1 resource API and v2 document-method and DocType-count routes used by the adapters.
- ERPNext 16 Purchase Invoice GL controller, cancellation implementation and every requested GL
  Entry field in its DocType schema.
- CRM 16.8.0's required DocTypes, ERPNext hooks and declared Frappe dependency range.
- The finance adapter's source provenance for GL construction, cancellation and currency precision.

The contract tests cover these interfaces and adapter route parsers. They establish source-level
compatibility and mock-transport behaviour only. No configured live Agency Site exists in this
repository, so there is no claim that the three apps have been installed together or exercised
against a real database. A disposable live Agency Bench/Site acceptance run remains necessary
before production use.

## Consequences

- The Agency Site can be built reproducibly from the exact SHAs in the lock.
- Future version updates must change the lock and source evidence together and pass adapter tests.
- Customer Sites keep independent supported versions, credentials and adapter configuration.
