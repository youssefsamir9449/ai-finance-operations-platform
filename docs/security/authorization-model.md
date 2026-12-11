# Authorization model

Authorization is decided in the platform backend and re-checked at the integration gateway. Prompts,
agent instructions and Euron project boundaries are defence in depth, never the control.

## Actors

| Kind | Who | Bound to |
| --- | --- | --- |
| `human_approver` | Agency staff with approval authority | Platform identity; may span customers if granted |
| `client_finance_agent` | Agent working for one customer | Exactly one customer and an explicit legal-entity list |
| `risk_quality_agent` | Independent reviewer | Review scope across customers; no preparation, no posting |
| `company_agent` | Agency operations agent | Agency scope; no raw customer financial data by default |
| `service_account` | Platform-to-platform calls | One system, one customer where applicable |
| `customer_user` | A customer's own staff, working **directly in their ERPNext Site** (ADR-0010) | One Site, the Companies their User Permissions allow |

## Permissions

| Permission | human_approver | client_finance_agent | risk_quality_agent | company_agent | service_account |
| --- | --- | --- | --- | --- | --- |
| `read_customer_documents` | yes | yes (own customer) | yes (review scope) | **no** (explicit grant only) | per binding |
| `prepare_transaction` | **no** | yes (own customer) | **no** | no | no |
| `submit_to_erpnext` | **no** | **no** | **no** | no | yes (gateway only, only after a valid approval) |
| `approve_transaction` | yes | **no** | **no** | no | **no** |
| `review_evidence` | via grant | no | yes | no | no |
| `customer_administration` | via grant | no | no | no | no |
| `internal_operations` | no | no | no | via grant | no |

The baseline table is `ROLE_PERMISSIONS` in `src/finance_platform/security/context.py`, and it is
enforced, not illustrative. Three properties matter:

1. **Nobody both prepares and approves.** The approver has no prepare permission at all, and
   `domain/approvals.py` additionally refuses an approval whose approver equals its preparer.
2. **Nobody both approves and submits.** The service account submits and cannot approve; the approver
   approves and cannot submit. The submit path can only be reached through a recorded approval.
3. **A grant cannot invent authority.** `GRANTABLE` caps what an explicit grant may add per role kind,
   and `ActorContext` refuses any grant outside that cap at construction. A grant never widens customer
   scope, never widens legal-entity scope, and never adds `prepare`, `approve` or `submit` to a role
   kind that does not already hold it.

`customer_user` is deliberately **not** in the platform's permission table. A customer user never
calls the platform API: they authenticate against their own ERPNext Site and are authorized there.
Their permissions are ERPNext role permissions plus Company-scoped `User Permission` entries, and in
the initial policy they are read-only: no `create`, `write`, `submit`, `cancel`, `delete`, `amend`,
`import`, `export` or settings rights.

Two separations are structural, not policy:

1. A Client Finance Agent can prepare and never submit. Submission is a platform capability that
   requires an approval record.
2. A Risk & Quality Agent can review and never prepare or post.

Approval additionally requires `ActorKind.HUMAN` and requires the approver to differ from the
preparer, enforced in `domain/approvals.py` rather than only in this table.

**What is not built yet.** The approver is recorded as an actor identifier and a name. There is no
platform identity provider behind it, no signed approval, no second factor and no session binding, so
the approver field is *asserted* by whatever calls the approval API, not authenticated. Anyone who can
reach the approval endpoint could record an approval as any actor id. This is a real gap, not a
formality: it is Phase 3 item 1 in `docs/roadmap.md`, and until it closes the approval record proves
*that a decision was recorded against a payload*, not *who recorded it*.

## Enforcement points

| Point | What is checked |
| --- | --- |
| API entry | Actor identity, permission for the operation, customer binding |
| Workflow activity | The activity re-derives the `ActorContext` from the instance's stored scope; it does not trust a value passed in the payload |
| Integration gateway | Customer → Site binding, legal entity, credential selection, operation allowlist for the actor kind |
| ERPNext call | Only the per-customer credential for that Site; `company` always explicit |
| Evidence read | Customer and process-instance scope |
| Customer browser → ERPNext UI | **Not the platform.** ERPNext's own role permissions, `User Permission` scoping and document permission checks. This is the one path the gateway cannot see |

## Agency identities, privilege and break-glass

Agency staff are individually authenticated (ADR-0012). Their platform permissions and their ERPNext
permissions on a customer Site are separate grants, assigned per Site and per authorised Company;
working at the agency grants nothing by default.

| Role class | Platform | ERPNext on a customer Site |
| --- | --- | --- |
| Delivery staff | Read the customers they serve | An individual account where assigned, read or prepare as the engagement requires |
| Finance approver | Approve a payload | Read; no need to post |
| Operations | Infrastructure and Press | None |
| Security administrator | OpenBao policy, identity administration | None |
| Break-glass | Time-limited, reason-bound elevation | Time-limited, Site-scoped, alerted |

**Employee-to-Site check.** Every agency action on a customer Site resolves the employee's own ERPNext
account on that Site. There is no shared agency account that can act on any Site, and no
"administrator" identity used for routine work.

**Human accounts versus service accounts.** A human is authenticated as themselves; a service account
authenticates the platform. A platform service credential is never used by a person, and a person's
credentials are never configured into an adapter.

**API keys do not bypass roles.** `frappe/auth.py::validate_auth_via_api_keys` resolves an API key to a
`User` record, so that user's roles and `User Permission` entries apply to the API call. A service
account with a narrow role cannot exceed it through the API, and a customer's API key would carry the
customer's own permissions.

## The boundary the platform does not own

Everything above governs requests that reach the platform. A customer working inside their own
ERPNext Site is authorized by ERPNext, not by us. Two consequences follow, and both are accepted in
ADR-0010:

1. A customer with the native Submit permission could post without a platform approval. The initial
   read-only policy exists to prevent exactly that, and it must be verified server-side, not assumed.
2. Manual postings made directly in a Site are outside the platform's approval record. Detecting them
   (reconciling GL entries against platform evidence) is a known gap, listed in the roadmap.

Reconciliation (ADR-0011) is the detection control for anything that happens outside our workflows. It
does not change authorization: it observes accounting effects and compares them to approvals, and it
never grants or removes access.

Euron tool approvals remain unrelated to both: they govern whether an agent may call a tool, never
whether a financial transaction may be posted.

## Data model for row-level security (designed, not built)

```sql
create table customer_scope (
  customer_id      text primary key,
  display_name     text not null,
  fuorix_client_id text not null,
  euron_project_id text not null,
  erpnext_site     text not null,
  created_at       timestamptz not null default now()
);

create table legal_entity (
  customer_id  text not null references customer_scope(customer_id),
  entity_code  text not null,
  country      char(2) not null,
  currency     char(3) not null,
  primary key (customer_id, entity_code)
);

create table approval (
  approval_id       uuid primary key,
  customer_id       text not null references customer_scope(customer_id),
  process_id        text not null,
  payload_hash      char(64) not null,
  payload           jsonb not null,
  decision          text not null check (decision in ('approved','rejected')),
  decided_by        text not null,
  decided_by_kind   text not null check (decided_by_kind = 'human_approver'),
  superseded_by     uuid references approval(approval_id),
  created_at        timestamptz not null default now()
);

alter table approval enable row level security;
create policy approval_tenant on approval
  using (customer_id = current_setting('app.current_customer', true));
```

The application sets `app.current_customer` per transaction from the verified `ActorContext`, and
every customer-scoped table carries `customer_id`. A query without a tenant set returns nothing,
which is the safe failure.

## Approval interface

The human approval path is a domain service in this bootstrap (`domain/approvals.py`). The HTTP
surface is not built yet. When it is, it must:

- authenticate the approver through the platform's identity provider (not a shared secret);
- show the exact payload, the validation report and the agent's flags;
- require an explicit decision, recording the payload hash the approver saw;
- refuse an approver who prepared the payload;
- write the approval record before returning, so an approval cannot be "in flight".

## Rotation and offboarding

| Event | Action |
| --- | --- |
| Scheduled rotation | New secret version in OpenBao, adapter reload, read-only verification against the target, revoke the old credential at the target |
| Suspected compromise | Revoke at the target first, then rotate, then replay-safe retry of in-flight processes |
| Customer offboarding | Revoke ERPNext API user and Euron project key, remove platform mappings, retain evidence per the contract, delete documents on the agreed schedule |

None of this is automated yet.
