# OpenBao integration contract

Upstream: `openbao/openbao`, reviewed at commit `c04f585653d7bf9769b7c7c39487239b86f107f8`
(default branch `main`), licence MPL-2.0. Consumed over its HTTP API, deployed unmodified.

## Role in the platform

OpenBao holds every secret the platform uses: per-customer ERPNext API credentials, the agency
Frappe Site's integration credential, Euron project API keys, banking connector secrets, storage
credentials and the platform's own service credentials. Secrets never appear in application configuration files,
repository content, logs or agent prompts.

## What was verified

- The repository is the OpenBao server (Go), MPL-2.0 (`LICENSE`).
- OpenBao exposes the Vault-compatible HTTP API; the adapter uses the KV v2 read path
  `GET /v1/{mount}/data/{path}` with `X-Vault-Token`. This is the documented Vault-compatible
  contract; it was **not** exercised against a running OpenBao instance in this bootstrap.

## Path layout

```
secret/data/customers/{customer_id}/erpnext        {api_key, api_secret, site_url}
secret/data/customers/{customer_id}/euron          {api_key, project_id}
secret/data/customers/{customer_id}/banking/{ref}  {connector credentials}
secret/data/platform/agency-frappe                 {api_key, api_secret}
secret/data/platform/storage                       {access_key, secret_key, bucket}
```

One path per customer per system. A leaked credential is rotated for one customer only.

The agency Frappe Site's own credential lives at the path named by
`FINPLAT_AGENCY_FRAPPE__SECRET_PATH` (conventionally `platform/agency-frappe`) and is resolved
through the platform's own OpenBao connection at connection-construction time - the worker's
customer/agency separation check, the readiness probe and `agency_connection_check.py` all read
it through the same `resolve_agency_credentials()` path. The Site's `base_url`, Company and
designated `integration_user` are platform configuration, not secret material, so they are not
part of the record.

Staging and Production require an explicit Agency credential source whenever the Agency integration
is required. OpenBao is the default and requires both a configured OpenBao connection and a
successful read of a complete, non-empty `api_key`/`api_secret` pair. Direct credentials are
disabled by default in deployed environments and are permitted only when the operator explicitly
sets `FINPLAT_AGENCY_FRAPPE__ALLOW_DIRECT_CREDENTIALS=true`; local and CI can use direct pairs.
Empty values, partial pairs, two simultaneous sources, absent OpenBao configuration, failed reads
and missing designated integration identity all fail closed. The worker does not start with a
missing Agency pair because that would disable the customer-versus-Agency key separation guard.

These are deliberately separate facts:

1. **Generated on the Site**: the integration User has an API Key. Frappe does not return the
   original API Secret from an ordinary User read.
2. **Delivered to the operator**: the provisioner wrote a bounded pair to the protected handoff
   file, or validated an existing file against the currently persisted API Key. This is not
   evidence that the pair was stored in OpenBao.
3. **Stored in OpenBao**: the operator transferred the pair into the configured KV path. A
   configured path alone does not prove the record exists or is readable.
4. **Resolved by the platform**: the existing resolver successfully read both non-empty fields
   through the platform's own OpenBao connection.
5. **Authenticated**: `agency_connection_check.py` completed its read-only verification,
   authenticated as the configured `integration_user`, checked the Agency Site configuration,
   and returned `CONNECTED`. No earlier state implies this one.

The handoff reader validates a single opened descriptor (no-follow/nonblocking open where
supported, `fstat`, regular-file type, expected owner, exact `0600` mode, 16 KiB maximum and
strict JSON pair validation). It never follows a symlink or re-opens the path after validation.

## Contract implemented

| Operation | Path | Used for |
| --- | --- | --- |
| Read a secret version | `GET /v1/{mount}/data/{path}` | Load credentials for one customer and one system |
| Read metadata (versions) | `GET /v1/{mount}/metadata/{path}` | Rotation bookkeeping |

Values are returned as `SecretStr` and are never logged, never serialized into evidence, and never
placed in an agent prompt. The adapter records the secret **path** and version in evidence, not the
value.

## Rotation and revocation

- Each customer credential has an owner and a rotation interval recorded in the platform's
  configuration, not in the secret.
- Rotation is: write a new version to OpenBao, reload the adapter, verify with a read-only call to
  the target system, then revoke the old credential at the target system.
- Revocation on offboarding: revoke the ERPNext API user for that Site, revoke the Euron project key,
  remove the platform mapping, and keep the evidence chain.

None of the rotation workflow is implemented yet; it is specified in
`docs/security/authorization-model.md` and scheduled in `docs/roadmap.md`.

## Gaps

- No OpenBao instance exists in this bootstrap.
- Seal/unseal, HA and audit-device configuration are operational concerns not covered here.
- The platform currently reads secrets per call. A short-lived cache with explicit invalidation is
  planned; a cache must never persist a secret to disk.
