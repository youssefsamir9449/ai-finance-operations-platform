# A18: Site-side permissions for the agency integration user

Gate A18 asks whether the agency's Site itself stops a credential from doing what the platform's code
says it must not. The platform can refuse a request; only the Site can refuse a request the platform
never saw, and only the Site decides what its own credential may read, write and submit.

**Status: `BLOCKED`.** No staging Site exists in this environment, so nothing on this page has been
applied, inspected or verified. It is the configuration to deploy and the evidence to collect, not
evidence that it works. The code that depends on it refuses rather than assumes: a Company-scoped
update needs the Site-side conditional update to exist (see below), and a Site without it cannot write
those documents at all.

## What the credential is, and what it is not

| Property | Value |
| --- | --- |
| Identity | one dedicated integration user for the agency, e.g. `finplat-agency@<agency domain>` |
| Authentication | a Frappe API key/secret pair for that user |
| Roles | least privilege, listed below - never `System Manager`, never `Administrator` |
| Company | restricted to the agency's own Company through a User Permission, not by convention |
| Storage | the secret lives in a secret manager and reaches the process as a reference (`env:`, `openbao:`); never in the repository, a fixture, a log or a chat message |

`System Manager` and `Administrator` are excluded by the platform as well as by this document: the
staging configuration refuses a user whose roles include either, and the Site extension refuses to
assign either (`ASSIGNABLE_ROLES` in `deploy/site-extension/finance_platform_staging/api.py`).

## Roles and DocType permissions

| DocType | Read | Write | Submit | Cancel | Why |
| --- | --- | --- | --- | --- | --- |
| Customer | yes | yes | n/a | n/a | the agency's own customers are created as drafts |
| Project | yes | yes | n/a | n/a | pre-reads and draft creation |
| Task | yes | yes | n/a | n/a | pre-reads and draft creation |
| Quotation | yes | yes | **no** | no | the platform creates drafts; a human submits |
| Timesheet | yes | yes | **no** | no | as above |
| Sales Invoice | yes | yes | **no** | no | as above |
| Payment Entry | yes | yes | **no** | no | as above |
| Everything else | **no** | **no** | no | no | not used by the platform |

Submit is deliberately absent. The transport this credential drives has no submit operation at all
(`AgencySiteTransport.SUBMIT_OPERATION = None`), and the Site must not grant one: a permission the
platform does not use is a permission an attacker who obtains the credential does.

The roles that carry those permissions are the stock ERPNext ones - `Accounts User`, `Sales User`,
`Purchase User`, `Stock User` where a DocType needs them - with DocType-level overrides that remove
submit and cancel. Do not use a role that carries `System Manager`, `Accounts Manager` with submit
rights, or any role with "All DocTypes" access.

## Company restriction

A User Permission on the integration user for `Company` = the agency's own Company, with
`apply_to_all_doctypes` set. This is the control that makes a foreign document invisible rather than
merely refused: with it, a read that names another Company returns nothing, and a write into another
Company is refused by the Site.

Two things must be verified on a real Site rather than assumed from the setting:

- that a list read scoped to the agency's Company returns no row of another Company;
- that a write naming another Company is refused by the Site even when the platform does not refuse it
  first.

The second is the one that matters: the platform's own refusal is already tested, and a control that
only works when the platform is correct is not a control.

## The conditional update, and why the Site owns it

`finance_platform_staging.company_update.conditional_update` is the only way a Company-scoped document
is updated. It takes a row lock, reads the Company the lock protects, refuses a foreign or
unattributed document, refuses a Company reassignment, checks the calling user's own write permission,
applies an allowlisted field set and answers with the Company it validated - all inside one
transaction.

It refuses to run on storage whose row locks it cannot establish: it asks the database for the
DocType's table engine and refuses anything that is not transactional, and it refuses when that
question cannot be answered. A lock on a MyISAM table is not a lock, and the method says so instead of
proceeding.

The method has never run on a Site. Until it has, the platform treats it as absent and refuses
Company-scoped updates.

## Network policy

The Site's API is reachable only from the platform's egress addresses, over HTTPS, with a TLS
certificate the platform validates. Anything else - a public API, an IP allowlist that includes the
world, plain HTTP - is not a staging Site for this purpose.

`deploy/staging/staging.example.json` refuses a plain-HTTP Site URL unless it is loopback, which is a
check on the platform's side. The policy itself is a Site and network concern, and verifying that it is
active is one of the evidence items below.

## Rotation

- The API secret is rotated on a documented schedule and immediately on any suspicion of exposure.
- Rotation is two-step: create the new key, deploy it to the secret manager, restart the process,
  confirm a read succeeds, then revoke the old key. A rotation that revokes first is an outage.
- Nothing about rotation may require a code change: the credential is a reference, resolved at run
  time.

## Evidence that would close A18

None of this exists yet. Each item names what it proves, because a checklist that can be satisfied by
a screenshot of a settings page is not evidence.

| Evidence | Proves |
| --- | --- |
| The Site's identity and Frappe version | which Site was tested, and against which version the extension was written |
| The integration user's roles, and the effective DocType permissions for the seven agency DocTypes | the credential cannot submit, cancel, or touch another DocType |
| The User Permission on `Company`, and a read showing another Company's document is invisible | the Company restriction is real, not documented |
| A foreign-Company update attempt refused by the Site, with the Site's own error | the Site enforces it, not only the platform |
| A Company-reassignment attempt refused by the Site | a document cannot be moved between Companies |
| A submit attempt refused by the Site | the credential has no submit path anywhere |
| An update through the conditional update on two Companies, both refused and allowed cases | the Site-side boundary works for both |
| A `SELECT ... FOR UPDATE` on a non-transactional table refused by the method | the lock is real, not assumed |
| The network policy, shown from outside the allowlist | the API is not public |
| A rotation performed end to end | the credential can be replaced without an outage or a code change |

The staging kit (`python -m finance_platform.staging verify --gate A18`) checks what can be checked
from the platform's side: the user's roles, the Company isolation the extension reports, and the
extension's version. It reports `BLOCKED` when there is no Site, and it cannot produce any of the
evidence above on its own.
