# ADR-0012: Agency identity, privileged access and break-glass

- Status: accepted
- Date: 2026-12-11
- Relates to: ADR-0010 (four identity classes), ADR-0011 (posting authority)

> **Note (ADR-0015).** Fuorix is retired from the selected architecture. Where this record names
> it as part of the stack, read the native Frappe stack: Frappe CRM for the agency's sales CRM and
> the agency's own ERPNext for its operational and accounting records.

## Context

The agency operates several identity stores that it does not share: its own platform identity, Fuorix,
each customer's ERPNext Site, Press, OpenBao and the cloud infrastructure itself. There is no SSO, and
assuming one login gives secure access everywhere would be wrong. At the same time, one person running
an agency still needs a way in when normal access fails.

Two facts from the pinned Frappe source shape the decision:

- `frappe/core/doctype/user/user.json` stores `api_key` and `api_secret` on the **User** record, and
  `frappe/auth.py::validate_auth_via_api_keys` resolves them to that user.
- Disabling a user clears their sessions (`frappe/core/doctype/user/user.py`: `enabled` change →
  `clear_sessions(user, force=True)`), but it does **not** delete `api_key` / `api_secret`.

So "disable the user" is not "revoke all credentials". Any offboarding or incident procedure that
stops at disabling leaves a working API key behind.

## Decision

### 1. Identity principles

1. **Individual, attributable identity** for every agency employee. No shared accounts, no shared
   passwords, no "admin" account used by several people.
2. **No universal ERPNext administrator** for routine work. Administrator rights are for
   infrastructure tasks, not for daily accounting operations.
3. **API credentials are never used as human logins.** A service account authenticates a system, not a
   person.
4. **No untraceable emergency identity.** Break-glass exists, and it is named, time-boxed and audited.
5. **Least privilege by role**, assigned per customer Site and per authorised Company. Working at the
   agency does not grant access to every customer Site.

### 2. The identity boundary

| Surface | Identity | Notes |
| --- | --- | --- |
| Platform | Agency employee's platform identity | Owns approvals, mappings, evidence reads |
| Fuorix | Individual Fuorix user (staff) plus one platform service account | Commercial and operational records |
| Customer ERPNext Sites | Individual ERPNext account per agency employee, per Site, where authorized | Distinct from the customer's own accounts and from the platform's service account |
| Press | Individual operations account | Internal infrastructure only (ADR-0008) |
| OpenBao | Individual operator identity plus scoped machine tokens | Secret access is audited per identity |
| Cloud infrastructure | Individual console/API identity with MFA, no shared root | Provider-specific; see ADR-0013 |

SSO across these is a separate future capability. Until then, each surface has its own credentials and
its own lifecycle, and the docs must not imply otherwise.

### 3. Access classes

| Class | What it grants | Who | Separation rule |
| --- | --- | --- | --- |
| Normal operational | Platform, Fuorix, assigned customer Sites (read) | Delivery staff | Not automatically accounting access |
| Customer-specific accounting | ERPNext permissions on one Site, scoped to assigned Companies | Named staff, per customer | Granted per Site, never globally |
| Infrastructure administration | Press, cloud console, OS access | Operations | No accounting permissions |
| Security administration | OpenBao policy, identity administration | Owner or a named deputy | No posting authority |
| Financial approval authority | Approve a payload in the platform | Named approvers | Cannot approve their own preparation |
| Emergency privileged access | Break-glass | Named individuals only | Time-limited, alerted, reviewed |

Customer ERPNext identities, agency human identities and platform service accounts stay separate. A
customer never receives an agency account; an agency employee never uses a customer's account; the
service account is never used interactively.

### 4. Break-glass

Allowed, but controlled. Every break-glass path has:

1. Emergency-only use, with a stated trigger (identity provider down, access control plane unavailable,
   or a documented incident).
2. Strong authentication, MFA preferred.
3. A required reason and incident reference recorded before or at activation.
4. Named accountability: the credential or elevation belongs to a person where technically possible.
5. Time-limited validity, least privilege, and scope limited to the Site or system in question.
6. Secure storage and controlled retrieval, never in a shared document or a chat.
7. Immediate alerting to the owner on activation.
8. Audit evidence that survives the system being administered — retained independently, so a
   compromised administrator cannot erase it.
9. Session termination and privilege revocation when the window ends.
10. Rotation or revocation if exposure is possible.
11. Independent post-incident review, with the outcome recorded.
12. A documented recovery path for when the normal identity provider or access control plane is the
    thing that failed.

**Options evaluated.**

| Option | Strength | Weakness | Verdict |
| --- | --- | --- | --- |
| Just-in-time elevation of an existing named user | Individual attribution, no permanent privileged identity, auditable in the system | Depends on the identity plane working, which is the common failure | **Preferred** for cases where the identity plane is healthy |
| Sealed emergency credential with controlled retrieval | Works when the identity plane is down | Attribution is weaker; the seal can be copied | **Fallback only**, for identity-plane failure, with retrieval alerting and rotation after use |
| Combination | Covers both failure modes | More to operate | **Adopted**: JIT elevation normally, sealed credential as the documented fallback |

No permanent privileged identity is created. Where ERPNext or Press cannot express time-boxed
elevation natively, the time limit is enforced by a documented procedure (grant, use, revoke, verify)
and by the audit record, not by inventing a guarantee the system does not provide.

### 5. Offboarding and revocation

| Event | Required actions |
| --- | --- |
| Employee leaves | Disable the platform identity; disable each ERPNext account; **delete or rotate every API key on those users**; revoke Fuorix access; revoke Press and cloud access; rotate any shared secret they could read; record the sequence as evidence |
| Employee changes role | Reduce permissions to the new role; remove Site access no longer needed; re-verify Company scope |
| Suspected employee compromise | Revoke sessions, delete API keys, rotate credentials at the target systems first, then investigate; assume break-glass exposure if the credential was reachable |
| Customer user leaves | The customer's administrator disables the account; the agency verifies and records it if the agency administers the Site |
| Customer terminates | Revoke the customer's Site access, the platform's service account for that Site, the Euron project key and the OpenBao path; retain evidence per contract; delete data on the agreed schedule |
| Break-glass used | Review within the incident process; rotate the credential if it was the sealed path; confirm the window closed and privileges were revoked |

The Frappe fact above is the reason API keys get their own line in every row: disabling a user clears
sessions but leaves `api_key`/`api_secret` valid until they are cleared or rotated. The same applies to
the platform's per-customer service accounts, which are `User` records too.

### 6. What privileged activity must record

Identity, customer and Site, the privilege or role used, activation and deactivation times, the reason
and incident reference, the operation attempted and its result, any rotation or revocation, and the
reviewer with the outcome. No credentials, no secret values and no customer document content in any of
it.

Evidence that must live outside the system being administered: break-glass activation records, secret
access logs from OpenBao, and the reconciliation discrepancy records from ADR-0011. If the only copy
sits in the system an administrator can edit, it is not evidence.

### 7. What this ADR does not claim

No break-glass mechanism, JIT elevation or identity provider exists in this repository. No SSO exists.
The controls above are decided and specified; none is implemented or tested. Gate D in
`docs/architecture/release-gates.md` lists what must be true before break-glass is used in production.

## Consequences

- Every agency action on a customer Site is attributable to a person, which makes the audit trail
  meaningful and the offboarding checklist longer.
- Offboarding becomes a multi-system procedure with an explicit API-key step, not a single disable.
- The owner is a single point of failure for security administration; the deputy arrangement and the
  sealed credential exist to cover that, at the cost of one more thing to review.
