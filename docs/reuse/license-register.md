# Licence register

## This repository

Proprietary, all rights reserved (see `LICENSE`). Private repository. It contains no third-party
source code.

## Upstream systems

| System | Licence | Distribution model | Obligation for us | Action |
| --- | --- | --- | --- | --- |
| Fuorix (`ahmadshahzadl/agency-ops`) | GPL-3.0 | We run it as an independent service and call its API. We do not distribute it and do not modify it. | GPL-3.0 has no network-use copyleft. If we distribute a modified Fuorix, we must offer the modified source under GPL-3.0. Our platform is a separate program communicating over an API, not a derivative work. | Keep Fuorix unmodified. If a modification is ever needed, publish that fork's source. Never copy Fuorix code into this repository. |
| ERPNext (`frappe/erpnext`) | GPL-3.0 | Independent service per customer; consumed over its HTTP API. | Same as above. Distributing a modified ERPNext triggers source obligations; hosting it for customers does not, under GPL-3.0. | Keep unmodified. Customisations are made through configuration, custom apps and hooks that live in the Site, with their own licence decision. |
| Frappe framework (`frappe/frappe`) | MIT | Runs underneath every ERPNext Site; consumed only through its HTTP API. | MIT notice if we distribute it or copies of its code. | No code copied, no modification. A custom Frappe app would be a separate decision. |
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
