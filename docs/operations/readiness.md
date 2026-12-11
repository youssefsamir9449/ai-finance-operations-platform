# Readiness

`/healthz` answers one question: is this process running and able to answer. It is cheap, it touches
nothing external, and it is not coupled to readiness.

`/readyz` answers three questions, and keeps them apart.

| Question | Field | What it means |
| --- | --- | --- |
| Is this deployment configured? | `integrations`, `required_missing` | The settings a deployed process needs are present and complete. Nothing has been asked of any external system |
| Does the Site have what the platform uses? | `capabilities`, `capability_missing`, `capabilities_probed` | The agency Site was asked whether each DocType the adapters use is readable by the configured credential |
| Are the dependencies that have no DocTypes reachable? | `dependencies`, `dependency_missing` | Temporal answered a connection attempt |

`scope` says which of these were actually answered: `configuration_only` when no probe was taken, and
`configuration_and_capabilities` when one was.

## What each check proves, and what it does not

| Check | Proves | Does not prove |
| --- | --- | --- |
| Configuration | The process has a Site URL, a credential reference and a Company for the agency, and a host for Temporal | That any of them is reachable, valid, or authorised |
| `doctype_available` | The endpoint answered, the credential authenticated, and the DocType is readable. The response is validated as a Frappe resource-list envelope, so a 2xx with `data: null`, a non-list, a non-object row or an HTML page is a malformed answer and is refused rather than counted as a pass | That the DocType exists with the fields the adapter writes, that the user may create, update, submit or cancel, or that a document operation will be authorised |
| Temporal connectivity | A gRPC connection to the configured host and namespace was established and closed. A configured hostname, including a default, is not evidence of this | That the task queue has workers, that the namespace holds the workflows, or that an activity will complete |

The distinctions the endpoint does **not** collapse:

- **endpoint connectivity** — something answered on the host and port;
- **authentication** — the credential was accepted;
- **DocType existence** — the app that ships it is installed;
- **read permissions** — this credential can read it;
- **write permissions** — nothing here checks this;
- **operation authorization** — nothing here checks this, and nothing should: probing it by creating
  a real financial document would be a real posting.

## Why a capability is not available

"Not available" was one answer for several different situations, which left an operator unable to tell
a missing app from a refused credential. Each probe now records a reason, the report carries it in
`capability_reasons` (and the text in `capability_details`), and each reason has its own state:

| Reason | State | What it means | What to do |
| --- | --- | --- | --- |
| `available` | `healthy` | the endpoint answered, the credential authenticated, the DocType is readable | nothing |
| `not_installed` | `capability_unavailable` | the DocType, or the app that ships it, is not on this Site | install the app |
| `permission_denied` | `permission_denied` | the Site has it and refused this credential | fix the roles; see A18 |
| `authorization_unavailable` | `authorization_unavailable` | the probe could not be authorized at all | a platform-side problem, not the Site's |
| `malformed_response` | `malformed_response` | a 2xx whose body is not the resource-list envelope | something between the platform and the Site is rewriting answers |
| `timeout`, `service_unavailable` | `service_unavailable` | the Site or Temporal did not answer | check the dependency |
| `not_established` | `not_established` | the probe ran and established nothing either way | read the detail line |
| `not_probed` | `not_probed` | nobody asked | configure the probe |

Two answers are deliberately not reasons: a rejected credential (401) still raises, because it is the
deployment's credential being wrong rather than a fact about one DocType, and a refusal from the
platform's own authorization boundary still raises, because that is a bug in the caller. Reporting
either as a capability reason would hide it.

No reason maps to a ready state except `available`, so a probe that was refused can never read as a
pass. The detail line is the probe's own message and carries no credential, header or key.

The response's `unverified` list names what readiness deliberately does not prove, so a reader does not
have to infer it:

- per-customer ERPNext Site capability, which is resolved per customer at execution time;
- write, submit and cancel permission of the integration users;
- operation authorization on the Sites;
- live end-to-end behaviour against a real Frappe, ERPNext or Temporal deployment.

## Fail-closed rules

1. Outside local development, a deployment with required integrations configured but **no probe taken**
   is not ready (`probe: not_probed`).
2. A probe that could not be taken is reported as unavailable with the reason, never as a pass. The
   reason is truncated and never contains a credential.
3. A required dependency with no probe is `temporal:not_probed` in `dependency_missing`, which is not
   ready.
4. Only integrations this deployment has configured are probed. Readiness for an integration that is
   not configured is not a claim about it; it is `unconfigured` in `integrations` and, outside local
   development, in `required_missing`.
5. Development may be convenient: a local process with nothing configured reports ready, with
   `scope: configuration_only` and an empty capability set. It never reports capabilities it did not
   check.

## How it is composed

`finance_platform.api.app:app` is the default application, and it uses the real provider:
`integrations/readiness.py:deployment_capabilities` probes the agency Site (CRM and agency ERPNext
DocTypes) and Temporal from this deployment's own settings, at the moment readiness is evaluated.
Nothing is probed at import, so importing the module cannot become a network call.

`create_app(..., capabilities=..., temporal_probe=...)` exists so a test can supply a deterministic
provider. Supplying neither is not a way to skip the checks: the default provider is what a deployed
process uses.

## The customer registry

Readiness covers the global integrations. It does not cover the customer registry, and that is a
separate, fail-closed rule at composition time: a deployed worker refuses to start without a durable
customer registry, instead of running on an implicit empty in-memory one whose service account could
authorize nothing while the process looked healthy. Local and CI compositions may use the in-memory
registry, and it is named as a development convenience.

No durable registry exists in this repository yet (Gate A19). The `ClientRegistry` protocol is the
extension point, and the service account's bindings are re-read from it on every privileged call, so a
newly provisioned customer becomes available without a restart once a durable implementation exists.

## What a deployment still has to verify by hand

The checks above are automated. These are not, and each is a release gate rather than a readiness
field:

- the roles of the agency and customer integration users, and specifically that the agency user holds
  no Submit permission on financial documents;
- the presence of the `platform_operation_key` and `platform_opportunity_id` custom fields;
- a real Temporal namespace with workers on the task queue;
- an identity provider, so that any privileged operation can be authorized at all.
