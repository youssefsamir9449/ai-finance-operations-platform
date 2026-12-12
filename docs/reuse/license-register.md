# Licence register

## This repository

Proprietary, all rights reserved (see `LICENSE`). Private repository. It contains no third-party
source code.

## Upstream systems

| System | Licence | Distribution model | Obligation for us | Action |
| --- | --- | --- | --- | --- |
| Fuorix (`ahmadshahzadl/agency-ops`) — **retired**, ADR-0015 | GPL-3.0 | No longer deployed or called. Kept in this register as the licence record of a system that was evaluated and retired. | None while it is not deployed: no distribution, no modification, no network use. | No action. Never copy Fuorix code into this repository; if it were ever reinstated, the GPL-3.0 obligations in this row would apply again. |
| ERPNext (`frappe/erpnext`) | GPL-3.0 | Independent service per customer; consumed over its HTTP API. | Same as above. Distributing a modified ERPNext triggers source obligations; hosting it for customers does not, under GPL-3.0. | Keep unmodified. Customisations are made through configuration, custom apps and hooks that live in the Site, with their own licence decision. |
| Frappe framework (`frappe/frappe`) | MIT | Runs underneath every ERPNext Site; consumed only through its HTTP API. | MIT notice if we distribute it or copies of its code. | No code copied, no modification. A custom Frappe app would be a separate decision. |
| Frappe CRM (`frappe/crm`) | AGPL-3.0 | Independent upstream application installed on the Agency Frappe Site, deployed unmodified and consumed only over the Frappe HTTP API (ADR-0016). No Frappe CRM source is copied, vendored, linked or embedded in this repository. | AGPL section 13 concerns offering source to users who interact with a *modified* version remotely over a network. Consuming the unmodified upstream application through its API does not by itself create a source-offer obligation; distributing it, modifying it, or exposing a modified version to users would each need separate review. Pinned at tag `v16.8.0`, commit `b625726a5a02a1610c8e4d79ddc907a5a7220638`. | Keep unmodified at the pinned commit. Any modification, fork or vendoring is a new decision with its own licence review, not an extension of this one. |
| Frappe Press (`frappe/press`) | AGPL-3.0 | Internal infrastructure only; deployed unmodified and consumed over its API. Customers never see its UI (ADR-0008). | AGPL section 13 concerns offering source to users who interact with a *modified* version remotely over a network. Unmodified Press as an internal service does not by itself create a publication obligation merely because it is reachable over a network. Modification, distribution or customer-facing exposure would each need separate review. | Keep unmodified; keep it internal. Any change to that shape is a new decision, not an extension of this one. |
| Euron (`euron-sde-team/euron-open-agent-os`) | MIT | Independent service. | Attribution and licence text if we distribute it or copies of its code. | No code copied. If we ever fork it, keep the MIT notice. |
| Temporal (`temporalio/temporal`) | MIT | Server + Python SDK dependency. | MIT notice for the SDK in any distribution. | Dependency notice carried in `pyproject.toml`/NOTICE when we distribute a binary. |
| Docling (`docling-project/docling`) | MIT | Python dependency in a separate service. | MIT notice. | Dependency notice. |
| Moneyhelper (`badhope/moneyhelper`) | MIT | Not deployed; candidate source. | Attribution if any code is copied. | Nothing copied. |
| Ledgic (`alihdrndm/ledgic`) | MIT | Not deployed; candidate source. | Attribution if any code is copied. | Nothing copied. |
| OpenBao (`openbao/openbao`) | MPL-2.0 | Independent service. | File-level copyleft: modifications to MPL files must be published under MPL. We do not modify it. | Keep unmodified. |
| SeaweedFS (`seaweedfs/seaweedfs`) | Apache-2.0 | Optional independent service. | NOTICE preservation on distribution. | Keep unmodified. |
| Langfuse (`langfuse/langfuse`) | MIT outside `ee/`; separate terms inside `ee/` | Optional independent service. | MIT obligations outside `ee/`; the `ee/` terms apply to any `ee/` code we would use. | If adopted, use the non-`ee` distribution and avoid `ee/` features that require the commercial terms. |
| Previous implementation (`youssefsamir9449/ai-finance-operations-company`) | None declared (default copyright, owner) | Not deployed, not imported, not copied. Stays private and unchanged (ADR-0009). | The owner may reuse their own code; nobody else is granted anything. Its tests were read as specifications and re-expressed, not copied. | No licence added now. If it is ever published or offered for reuse, the licence is decided then, after reviewing contributions and components. |

## Frappe CRM: what the entry covers

| Field | Value |
| --- | --- |
| Upstream | `frappe/crm` (https://github.com/frappe/crm) |
| Version | Frappe CRM 16.8.0, tag `v16.8.0` |
| Exact source commit | `b625726a5a02a1610c8e4d79ddc907a5a7220638` |
| Licence | AGPL-3.0 (`LICENSE` at that commit) |
| Deployment model | An independent upstream application installed on the Agency Frappe Site, next to Frappe 16.65.0 and ERPNext 16.63.0. Not installed on any customer Site. |
| Integration model | Consumed through the Frappe HTTP API by `integrations/frappe_crm/client.py`. The platform stores cross-system references to CRM records, not copies of them. |
| Source distribution | None from us. No Frappe CRM source code is copied, vendored, linked or embedded in this proprietary repository. |
| Modification policy | Deploy upstream unmodified at the pinned commit. Configuration and the Agency Site's own customisation live in the Site, not in a patched copy of the app. |
| Where it is recorded | `docs/reuse/source-inventory.md` entry 14, ADR-0016, and `deploy/agency-site/apps.lock.json` |

Consuming the application through its API is not the same as copying or modifying its source. What we
rely on is that the app is installed and served by the Site; the code stays upstream's, at a known
commit, and we neither distribute it nor modify it.

This register does not decide AGPL questions for us. Whether a future modification, a public fork, or
customer-facing exposure of the CRM would trigger source-offer obligations is a legal question that
needs its own review before any of those happen; the entry records the shape we are keeping, not a
legal conclusion about a shape we are not in.

## Principles

1. Prefer consuming a system through its API over combining its code. This keeps licence obligations
   at the boundary and keeps upgrade paths open.
2. A language port does not remove the obligation. Translating GPL code to Python produces a
   derivative work.
3. Copyleft systems stay unmodified. If a change is unavoidable, fork it publicly, keep the licence,
   and do not merge that fork's code into this repository.
4. Every new dependency needs its licence recorded here before it is added.
5. No SBOM or automated licence scan exists yet. That is a gap: dependency licences of transitive
   packages are inherited and not enumerated.

## Open items

| Item | Why it matters | Owner decision needed |
| --- | --- | --- |
| No SBOM / dependency licence scan | Transitive licences unverified | Add a CI check |
| Custom Frappe app on a customer Site | Would be our code running inside a GPL-3.0 system | Decide if and when it is ever needed |
| A future Press modification or customer-facing Press | Reopens AGPL section 13 (ADR-0008) | A new decision plus legal review |
| A Frappe CRM modification, fork or customer-facing exposure | Would move the CRM out of the unmodified-upstream, internal-use shape this register records (AGPL-3.0) | A new decision plus legal review before the change, not after |
