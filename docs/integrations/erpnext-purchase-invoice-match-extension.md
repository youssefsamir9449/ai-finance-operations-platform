# Complete Purchase Invoice matching: required Site-side capability

## Status

This is a required, versioned Site-side capability contract. **The Frappe app and method described
here are not implemented or installed by this repository, and no customer Site has been verified.**
A standard Frappe v15 or v16 Site does not provide this method automatically.

Until the exact contract is deployed and verified for a customer's immutable Site/Company binding,
`ErpNextClient.ensure_draft()` refuses to create a Purchase Invoice. There is no fallback to a
normal List result, a count, a configuration flag, or an unrestricted administrative credential.

## Why a normal List response is not a completeness proof

A Company filter constrains the rows selected by a query; it does not establish that the authenticated
user can see every matching row in that Company. Frappe's `frappe.get_list` checks the current
user's permissions. Its database query also applies `permission_query_conditions` hooks (including
wildcard hooks) and permission-query Server Scripts. A matching invoice hidden by User Permissions or
one of those conditions can therefore be absent from a valid, empty REST List response.

The v15 and v16 REST v1 `document_list` handlers pass the requested query to
`frappe.client.get_list`. Explicitly requesting `name`, `docstatus` and `company`, applying an
immutable Company filter, paging, or adding a count request does not repair a row that was filtered
out before pagination/counting.

Frappe documents `frappe.get_all` as not checking permissions. That is not a safe drop-in replacement:
using it casually would bypass the Site's permission boundary without introducing a narrower
authorization boundary. The only acceptable bypass is inside this one-purpose Site method, after its
own explicit authorization and mandatory Company check.

Upstream references:
- [Frappe v15 `frappe.get_list` and `frappe.get_all`](https://github.com/frappe/frappe/blob/version-15/frappe/__init__.py)
- [Frappe v16 `frappe.get_list` and `frappe.get_all`](https://github.com/frappe/frappe/blob/version-16/frappe/__init__.py)
- [Frappe v15 permission query conditions](https://github.com/frappe/frappe/blob/version-15/frappe/model/db_query.py)
- [Frappe v16 permission query conditions](https://github.com/frappe/frappe/blob/version-16/frappe/model/db_query.py)
- [Frappe v15 REST v1 list handler](https://github.com/frappe/frappe/blob/version-15/frappe/api/v1.py)
- [Frappe v16 REST v1 list handler](https://github.com/frappe/frappe/blob/version-16/frappe/api/v1.py)

## Endpoint

```
GET /api/method/finance_platform.api.find_purchase_invoice_matches
    ?company=<Company>
    &bill_no=<supplier invoice number>
    &supplier=<ERPNext Supplier name>
```

The platform sends exactly these three parameters. The Company value comes from the immutable
registry-derived `ErpNextCompanyBinding`; neither the caller nor invoice payload may select it.

The method is deliberately not a general query facility. It accepts no DocType, arbitrary filter,
field projection, order, limit, offset, SQL, or operation parameter. It operates only on
`Purchase Invoice` and the exact business identity tuple:

- `company`: the configured Company authorised for the integration principal;
- `bill_no`: the supplier's invoice number;
- `supplier`: the ERPNext Supplier document name.

It returns only the document identity, Company and lifecycle state needed for safe adoption. It must
not return invoice amounts, child rows, attachments, supplier details or other accounting data.

## Mandatory Site-side authorization

Each customer Site must install a small Frappe app exposing only this whitelisted method. The method
must enforce its own authorization before using a permission-bypassing query:

1. Reject Guest and every unauthenticated request.
2. Require the exact dedicated customer integration user configured for this capability on that Site.
   Do not accept Administrator, System Manager, a shared agency principal, or an arbitrary user
   merely because the user can call whitelisted methods.
3. Require a dedicated role such as `Finance Purchase Invoice Matcher` on that exact principal.
   The role is an explicit grant to this narrow method, not general-purpose invoice administration.
4. Read the Company allowlist from trusted Site-side configuration, not from request data. Require
   the requested Company to be an exact member of that allowlist, and reject missing, unknown or
   mismatched Company configuration.
5. Bind the lookup to the current Site and the exact Company. Never derive the Company from the
   request alone or use a cross-Company query.
6. Query only `Purchase Invoice` using equality conditions for `company`, `bill_no` and
   `supplier`. Select only `name`, `company` and `docstatus`. Do not accept a generic DocType,
   filters object, projection, sort, page size or arbitrary query argument.
7. If the implementation uses `frappe.get_all`, `ignore_permissions=True`, Query Builder or a
   lower-level database read to see records hidden by normal List permissions, that bypass must stay
   inside this method and after the authorization/Company checks above. It must never be exposed as a
   reusable generic permission-bypass method.
8. The complete result must be read within a defined bound. Return `complete: false` and do not
   truncate-and-attest when the result exceeds the maximum contract size (1,000 rows), when the
   Site cannot establish that all matches were included, or when any query/read fails.
9. Do not use or depend on general `get_list` visibility to determine the match set. The dedicated
   method must explicitly include matching documents hidden by user permission filters and custom
   `permission_query_conditions` / permission-query Server Scripts, while remaining confined to the
   authorised Company.
10. Keep the API user without Submit permission unless a separately approved deployment design
    specifically requires it; complete matching is not submission authority.

The Site app must have automated tests for both normal User Permission filtering and custom
`permission_query_conditions` / Server Script filtering. Those tests must prove the dedicated method
still finds the hidden matching invoice within the authorised Company, refuses another Company, and
does not expose any other DocType or arbitrary query operation.

## Versioned response contract

Frappe wraps a whitelisted method response in the `message` envelope. The supported response is
exactly:

```json
{
  "message": {
    "contract": "finance-platform.purchase-invoice-match.v1",
    "authorized": true,
    "company": "Acme Trading LLC",
    "identity": {
      "bill_no": "INV-2026-001",
      "supplier": "SUP-0001"
    },
    "complete": true,
    "match_count": 1,
    "matches": [
      {
        "doctype": "Purchase Invoice",
        "name": "PINV-00042",
        "company": "Acme Trading LLC",
        "docstatus": 0
      }
    ]
  }
}
```

The platform validates all of the following before it interprets the answer:

- exact contract identifier `finance-platform.purchase-invoice-match.v1`;
- `authorized` and `complete` are actual booleans equal to `true`;
- exact bound Company and exact requested identity tuple are echoed;
- `match_count` is an exact Python integer, not a boolean, is non-negative, and equals the number
  of returned rows;
- the number of rows does not exceed 1,000;
- every row has exactly `doctype`, `name`, `company` and `docstatus`;
- each row is a `Purchase Invoice`, has a non-empty unique name, is attributed to the bound Company,
  and has an exact integer lifecycle status in `0`, `1` or `2`.

A malformed, incomplete, unauthorized, mismatched, ambiguous, unavailable or unversioned response
is a refusal, not an empty result.

## Platform behaviour

`ensure_draft()` calls this endpoint before the create path. It does not call the ordinary filtered
List API to decide whether a new invoice can be created.

- Zero matches plus a validated `complete: true` response is the only result that may proceed to the
  existing durable idempotent create path.
- Exactly one match is eligible for adoption only if its row is Draft; the platform then re-reads the
  exact document through the same authorized customer client and validates exact DocType, name,
  immutable Company, `bill_no`, `supplier` and integer Draft status again. The endpoint's echoed
  identity is not used as a substitute for checking those two fields on the actual fresh document.
- A previously completed idempotency key also triggers a fresh read and the same exact
  DocType/name/Company/`bill_no`/`supplier`/Draft checks against the current logical operation.
- The create response is checked for DocType, valid document name, immutable Company, the exact
  `bill_no` and `supplier`, and integer Draft status before a successful result is returned. The
  request boundary also validates the response envelope, Company and Draft status after a successful
  HTTP POST. If that validation fails (including malformed/non-JSON data, missing or foreign Company,
  missing/malformed `docstatus`, or non-Draft status), it raises a retryable ambiguous-write error and
  the idempotency outcome becomes `uncertain`, not `failed`. Pre-send policy, authorization and Company
  binding refusals keep their permanent classification. The same key cannot issue another POST; it
  may leave `uncertain` only after the complete-match contract and fresh document read reconcile the
  persisted invoice.
- Multiple matches, Submitted or Cancelled matches, malformed lifecycle states, or a candidate that
  changes before read-back are refused. No second invoice is created.
- Missing method (404), denied method (403), server failure, malformed response, missing capability,
  or incomplete result all refuse before POST.
- A newly claimed idempotency key is marked failed when the pre-read is refused. Previously uncertain
  keys are never reset to create permission; reconciliation can only adopt a validated complete match,
  and a no-match result does not prove an earlier interrupted create never happened.
- Previously completed keys still require a fresh document read and the usual identity, Company and
  Draft checks.

The custom lookup addresses the duplicate-visibility problem. It does **not** make the pre-read and
subsequent create atomic. Another writer can create the same business identity after a complete
no-match response and before this platform sends its POST. That remaining TOCTOU race requires Site-side
uniqueness/locking or another atomic reservation mechanism and real-Site verification; the platform
does not claim it is solved by this lookup contract.

## Verification status

- The adapter and fake-Site contract are platform-side tests only.
- The fake models normal List permission filtering and custom permission-query filtering, separately
  from the dedicated complete-match response. It is not a Frappe runtime and does not prove that a
  deployed Site implements this contract.
- No Frappe Site has been contacted or verified for this capability.
- The Site app, dedicated integration principal/role, explicit Company allowlist, v15/v16 behavior,
  complete result semantics, and Site-side permission-filter tests remain deployment work.
- Readiness reports the capability unavailable when it is absent, unknown, unprobed or malformed.
  Configuration flags alone are not evidence of verification.
