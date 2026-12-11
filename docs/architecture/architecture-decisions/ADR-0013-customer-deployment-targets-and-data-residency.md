# ADR-0013: Customer deployment targets, hosting regions and data residency

- Status: accepted
- Date: 2026-12-11
- Relates to: ADR-0003 (one Site per customer), ADR-0008 (Press internal), ADR-0010 (direct access)

## Context

Each customer gets an independently provisioned ERPNext Site (ADR-0003) that the customer logs into
directly (ADR-0010). Where that Site physically runs, and where every other piece of that customer's
data goes, is now a product and legal question rather than an infrastructure detail.

Egyptian customers are the first market, so Egypt-first hosting is the working strategy. That is a
hosting strategy, **not** a compliance claim, and it is not one permanent global region: a customer may
need another region for their own legal, contractual or latency reasons.

## Decision

### 1. A deployment target per customer

The platform supports one deployment target per customer. A deployment target is conceptual
configuration, not a schema to implement now:

| Field | Meaning |
| --- | --- |
| `customer_id` | Platform customer key |
| `hosting_mode` | `managed_cloud` now; `on_premises` future |
| `provider` | Cloud provider identifier |
| `region` | Region identifier |
| `deployment_id` | Reference to the deployment in that provider |
| `site_url` | The customer's ERPNext URL |
| `database_reference` | Reference to the Site database (never a credential) |
| `storage_reference` | Reference to the object-storage location |
| `secrets_reference` | OpenBao path for that Site's credentials |
| `backup_location` | Where that Site's backups live |
| `temporal_location` | Where that customer's workflow state lives |
| `agent_runtime_location` | Where the customer's Euron project runs |
| `document_processing_location` | Where Docling processes that customer's documents |
| `network_connectivity_reference` | How the target is reached |
| `data_residency_policy` | The policy this target must satisfy |

Rules that hold regardless of implementation:

1. Values that describe infrastructure are **references** to state owned elsewhere (the provider, Press,
   OpenBao). The platform never becomes the authority for a Site's existence.
2. **No secret values** in deployment metadata. Only paths and references.
3. Deployment metadata is **not an authorization mechanism**. The gateway and each target system still
   enforce authorization; a correct `site_url` never grants access.

### 2. Hosting model

- **Managed cloud is the initial model.** The agency runs the infrastructure.
- **On-premises stays architecturally possible but is not implemented.** It is not presented as
  available.
- **The platform must not become single-provider.** No provider-specific behaviour is hardcoded, and
  provider selection is not a prerequisite for portability.
- **Egypt-first** means the first managed deployment targets an Egyptian region. It does not mean every
  customer is hosted there forever.

### 3. Cloud candidates: verified facts only

Everything below was checked on **2026-12-11** against primary vendor sources. These are **candidates,
not selections**. Nothing here approves a provider, and nothing provider-specific may be hardcoded on
the strength of it.

| Provider | Egypt region? | What the primary source says | Source (checked 2026-12-11) |
| --- | --- | --- | --- |
| Huawei Cloud | **Yes, listed as `AF-Cairo`** | The "Regions and Locations of Data Centers" page lists `AF-Cairo` among cloud service regions and states that the region selected is where data is stored, and that data is not moved across regions without express authorization. Cairo region launch was announced on 2024-05-24 | https://www.huaweicloud.com/intl/en-us/securecenter/data_protection/region_query.html ; https://www.huawei.com/en/news/2024/5/huawei-cloud-goes-live-in-egypt |
| AWS | No | The global infrastructure page describes 40 regions / 127 availability zones; Africa is represented by Cape Town; no Egypt region is listed | https://aws.amazon.com/about-aws/global-infrastructure/regions_az/ |
| Microsoft Azure | No | The geographies page lists Africa as South Africa North and South Africa West; no Egypt region | https://azure.microsoft.com/en-us/explore/global-infrastructure/geographies/ |
| Google Cloud | No | The locations page lists no Egypt region; the nearest listed regions in the published set are in the Gulf | https://cloud.google.com/about/locations |
| Oracle Cloud | Not checked | — | — |

**Service-level availability is not verified for any candidate**, and the assessment of it is a
**Gate A** condition (A10 in `docs/architecture/release-gates.md`) for the first customer's target, not a
Gate E expansion question. Whether the specific services a
managed ERPNext deployment needs exist in `AF-Cairo` — compute, block storage, object storage, VPC and
load balancing, KMS, backup/vault, and the monitoring needed for OpenTelemetry — must be checked
service by service against vendor documentation before a provider is selected. A missing service in the
candidate region is an architectural consequence to document, not a reason to silently move a
customer's data to another geography. The assessment itself is a Gate A condition, not an expansion
question (see below).

### Cloud Connect in Cairo: what the two tables actually say

Huawei's Cloud Connect "Supported Regions" page
(https://support.huaweicloud.com/intl/en-us/productdesc-cc/cc_01_0004.html, page updated **2026-12-03**,
checked **2026-12-11**) carries **two separate tables** covering different things:

| Table | What it covers | Does `AF-Cairo` appear? |
| --- | --- | --- |
| Table 1 — *Cloud Connection Region Availability* | Regions where **cloud connections** are available (the Cloud Connect connection itself) | **No** |
| Table 2 — *Central Network Region Availability* | Regions where **central networks** are available | **Yes** |

What that means, and what it does not:

- It does **not** mean Cloud Connect is unavailable in Cairo. It means the *cloud connection* construct
  is not listed for Cairo, while the *central network* construct is.
- It is a statement about **Cloud Connect**, not about Huawei Cloud in Cairo and not about any other
  Huawei product. Nothing here generalises beyond that service.
- **For the first deployment, Cloud Connect is not a mandatory dependency.** A single-region Cairo
  deployment connects its own components with virtual networking inside that region. Cloud Connect
  matters only for topologies that need a cloud connection — cross-region links, or a link into
  customer or agency premises.
- **Architectural consequence:** any future topology that needs a Cloud Connect *connection* in Cairo
  cannot assume it exists there, and must either be redesigned for a supported region or be the subject
  of a documented alternative. That is a constraint to evaluate if such a topology is proposed, not a
  blocker for the first single-region deployment.
- Huawei Cloud Cairo remains a **candidate only**.

### 4. Data residency covers the whole data plane

The ERPNext database is not the whole of a customer's data. Every location below is in scope.

| Data | Owner | Classification | Primary location | Backup location | Encryption boundary | Who can access | Leaves the customer's geography? | Retention / deletion |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ERPNext Site database | Customer (records), agency (infrastructure) | Financial, commercially sensitive | Customer's deployment target | Per-Site backup policy (ADR-0003) | Provider volume encryption + database | Customer users, agency staff with Site access, platform service account | Only if the target region differs or backups are stored elsewhere | Per contract and accounting retention law |
| Original documents | Customer | Financial, may contain personal data | Object storage in the target | Same as storage backup | Bucket encryption + per-customer keys (target) | Platform, agents via gateway, Docling | Only if storage or processing is outside the region | Per contract |
| Extracted and derived files | Customer | Derived from financial documents | Object storage in the target | Storage backup | Same | Platform, agents via gateway | Same as processing location | Rebuildable; delete with source |
| Evidence records and files | Platform (records), customer (subject) | Audit | Platform Postgres + object storage | Database backups | Database + bucket encryption | Platform, Risk & Quality, auditors | If platform infrastructure sits in another region | Long, per audit requirement |
| PostgreSQL customer-scoped data | Platform | Mappings, approvals, evidence metadata | Platform database region | Database backups | Database encryption + RLS | Platform, R&Q | Possibly, if the platform runs outside the customer region | Per audit requirement |
| Temporal workflow history and payloads | Platform | Process state, may embed document references | Temporal cluster location | Temporal persistence backups | Cluster storage | Platform operators | Possibly | Per Temporal retention configuration |
| Euron project data, runs and agent logs | Platform (project), customer (subject) | Execution traces, may include document text | Euron deployment location | Euron backups | Deployment storage | Platform, R&Q | Possibly | Per run retention policy |
| Docling processing and temporary files | Platform | Document content in transit | Document processing location | Usually none (transient) | Process isolation | Platform operators | **Yes if the processing service runs elsewhere** | Delete on completion |
| OpenBao secrets and audit records | Platform | Credentials, audit | Secrets infrastructure location | Seal/backup policy | OpenBao storage | Security admin | Possibly | Per rotation and audit policy |
| Backups and DR copies | Customer | Full copy of the above | Backup location per target | Secondary copy | Backup encryption | Operations | **Possibly, and often the leak in a residency claim** | Per retention policy |
| Logs, traces, monitoring exports | Platform | Operational, must not contain document content | Observability backend | Provider retention | Transport + storage | Operations | Possibly | Short, with redaction |
| LLM inference providers | Third party | **Whatever is sent to them** | Provider's infrastructure | Provider-dependent | TLS in transit | Provider | **Yes, unless a regional endpoint is used and contracted** | Provider terms |
| Support and debugging access | Agency | Access path, not data | Wherever the engineer sits | n/a | Session controls | Named staff | **Yes, by definition** | Per access log |

**Rule:** a customer is not promised residency if any connected service — including an LLM provider,
a document-processing service, a backup location or a support path — processes their data elsewhere
without an explicit, approved basis recorded against that customer's `data_residency_policy`.

### 5. Legal review, not legal conclusions

Personal data and commercial/accounting data are different problems: one is governed by data-protection
law, the other by accounting, tax and record-keeping rules. Both need qualified Egyptian legal review
before a customer contract promises anything. Questions to put to counsel, recorded here rather than
answered:

1. Which cross-border transfer mechanisms apply to customer accounting data and to personal data
   within it?
2. Is there a localisation requirement for accounting records of Egyptian entities, and does it extend
   to backups and derived artifacts?
3. What retention periods apply, and do they conflict with a deletion request?
4. What must a customer contract state about processing locations and sub-processors?

This document makes no compliance claim and names no certification.

### 6. Portability

| Asset | Portable? | Constraint |
| --- | --- | --- |
| ERPNext Site and database | Yes in principle | Standard Frappe backup/restore; the provider's volume and network primitives are not portable |
| Documents and evidence in object storage | Yes | S3-compatible API keeps the client portable; egress cost and per-customer keys are the friction |
| Secrets | Yes | OpenBao export/import; seal configuration is deployment-specific |
| Temporal workflow state | Partially | Only where the Temporal deployment supports migration; history export is not a general migration path |
| Agent definitions and runs | Partially | Definitions are portable; run history export depends on Euron |
| Monitoring data | No | Vendor-specific retention and query languages |
| Provider-specific dependencies | **Named explicitly**: managed database offerings, provider KMS, provider load balancers, provider backup vaults, provider DNS | Each is a portability tax and must be justified before use |

No claim of full portability is made. The deployment target abstraction exists so that a customer's
target can change without changing the platform's domain model, not because migration is free.

### 7. Press and on-premises

Press stays internal for managed Sites (ADR-0008). For future on-premises deployments, a central Press
must not be assumed to manage customer-owned infrastructure. The possible patterns — a Press instance
operated inside the customer's environment, a restricted management channel, or manual provisioning
with platform-side verification — differ in connectivity, trust, upgrade and backup requirements, and
each needs its own decision. None is implemented.

## Consequences

- The first managed deployment needs a region decision backed by a service-by-service availability
  check, not a vendor summary.
- Every new connected service (an LLM provider, a document-processing host, an observability backend)
  must be added to the data-location inventory before it is used for customer data.
- A customer contract can only promise residency for what the inventory proves, which makes the
  inventory a sales dependency as well as an engineering one.
- Nothing here is implemented: no deployment target exists in code, no provider is selected, and no
  residency policy is enforced.
