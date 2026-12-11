# ADR-0008: Frappe Press is internal infrastructure; customers never see it

- Status: accepted
- Date: 2026-12-11
- Related: ADR-0010 (customers reach their ERPNext Site directly; Press stays internal and is not reinterpreted)

## Context

Frappe Press (`frappe/press`) is AGPL-3.0 and is the candidate for ERPNext Site lifecycle: site
creation, bench management, deployment, backups, restore and monitoring. Two questions had to be
settled before it could be relied on: what role it plays in the product, and what the AGPL means for
that role.

## Decision

1. **Press is internal infrastructure for the platform's operations team only.** It provisions and
   operates Sites. It is not part of the customer experience.
2. **Customers see our portal, never Press's UI.** No customer account, no customer login, no
   customer-facing URL into Press.
3. **We consume Press through its API without modifying its code.** No patches, no forks, no local
   changes.
4. **Any change to those three points is a new decision**, recorded here, with a legal review before
   it is implemented.

## On AGPL section 13

AGPL section 13 concerns offering the Corresponding Source to users who interact with a **modified**
version of the program remotely over a network. Running unmodified Press as an internal service does
not by itself create an obligation to publish its source merely because it is reachable over a
network.

That is our reading of the licence for this specific deployment shape. It is not a general legal
conclusion, and it does not extend to:
- modifying Press (any modification triggers section 13 for the modified version);
- distributing Press or a derivative to anyone;
- exposing Press to customers or third parties;
- embedding Press code into this repository (which is forbidden anyway, see ADR-0006).

Any of those needs separate legal review before it happens.

## Consequences

- The platform's Site-provisioning flow is API-only and customer-invisible.
- Backup and restore evidence is collected from Press's API and recorded in our evidence chain; it
  is not exposed to customers as a Press feature.
- If a customer ever needs self-service Site visibility, we build it in our portal against our own
  API, not by handing them Press.
- The licence register records this decision instead of leaving Press as an open question.
