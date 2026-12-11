# Object storage and observability contracts

## Object storage

S3-compatible API. SeaweedFS (`seaweedfs/seaweedfs`, reviewed at commit
`cce38ad8752f127a54bd5b98ec7c98b25ee87be1`, default branch `master`, licence Apache-2.0) is one
possible self-hosted implementation; it is not a dependency until operational requirements are
assessed. Any S3-compatible store satisfies the contract.

### What is stored

| Object | Key shape | Notes |
| --- | --- | --- |
| Original customer document | `customers/{customer_id}/documents/{sha256}/{filename}` | Content-addressed; immutable; retention class recorded |
| Extraction artifact | `customers/{customer_id}/extractions/{source_sha256}/{engine}-{version}.json` | Derived; never overwrites the original |
| Evidence bundle | `customers/{customer_id}/evidence/{process_instance_id}/{sequence}.json` | Hash-linked record export |
| Approval snapshot | `customers/{customer_id}/approvals/{approval_id}.json` | Immutable copy of the approved payload |

### Rules

- Content addressing by SHA-256: the same document uploaded twice is one object, and the hash is the
  integrity check used everywhere downstream.
- Server-side encryption at rest; per-customer keys are the target (not implemented).
- No object is ever overwritten. A correction creates a new object.
- Deleting a customer's data is a documented, audited operation with an evidence record.
- The platform never stores customer document bytes in its own database.

Not implemented in the bootstrap: the S3 client. The storage contract exists as a protocol
(`storage/__init__.py`) with an in-memory fake used by tests.

## Observability

- **OpenTelemetry** is the instrumentation standard: traces, metrics and logs share one
  `trace_id`. The correlation id used across the agency Frappe Site, Temporal, Euron and ERPNext is the platform's
  own `correlation_id`, propagated as an HTTP header and stored in evidence; it is deliberately
  separate from `trace_id` so that evidence remains joinable after trace retention expires.
- **Langfuse** may be added for LLM traces, evaluation, latency, token usage and agent cost. It is
  optional and must never become the financial or security audit trail. If Langfuse is removed, no
  audit requirement is lost.
- Logs are structured JSON. Every record carries `service`, `level`, `timestamp`, `logger`,
  `message` and `correlation_id` when one is bound. Secrets are redacted at the formatter.
- No customer document content, no extracted text and no financial amounts are logged at INFO. The
  document hash, counts and ids are logged instead.

Not implemented in the bootstrap: the OTel exporter. `observability/` holds the correlation
plumbing and the log configuration that the exporters will attach to.
