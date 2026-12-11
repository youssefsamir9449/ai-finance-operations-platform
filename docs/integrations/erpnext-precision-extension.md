# Precision extension: the Site-side method the platform requires

The platform has to know the monetary precision the Company's ledger stores amounts at, and it has to
know it the way the framework decides it. Standard Frappe REST cannot supply that, so this is a
**required Site-side extension**, not part of standard ERPNext. Nothing in this repository installs
it, no customer Site runs it, and precision verification stays unavailable until one does.

## Why standard REST is not enough

Confirmed at `frappe/frappe@fcf94125c523f1eecbd84f5fa4d59233a096b2b9`:

| Fact | Source |
| --- | --- |
| `DefaultValue` is a child table with two fields and no permissions of its own | `frappe/core/doctype/defaultvalue/defaultvalue.json` (`istable: 1`, empty `permissions`) |
| The global defaults the precision resolution reads live in that table | `frappe/defaults.py::get_defaults` -> `get_defaults_for("__default")`, `frappe/database/database.py::get_default` |
| `System Settings` grants its read permission to System Manager | `frappe/core/doctype/system_settings/system_settings.json` |
| The precision inputs are a global `currency_precision` default, a global `number_format` default, and a per-currency `number_format` | `frappe/model/meta.py::get_field_precision`, `get_precision_from_currency_format` |

So the integration API user would need either a child table with no standalone read permission or
System Manager. Neither is acceptable: System Manager on a customer Site is a privilege escalation
far beyond reading three settings, and granting it to make verification work would be exactly the
kind of convenience that turns a control into a formality. The integration account stays on the
narrow role it needs for the documents it writes.

## The contract

### Method

```
GET /api/method/finance_platform.api.get_company_gl_precision?company=<Company>&currency=<code>&field=debit|credit
```

- `field` names the GL Entry amount field the answer is about, `debit` or `credit`. The platform
  asks once per field and requires `field` to match the metadata it returns; any other value is
  rejected by both sides.

- Authenticated API user only. **Guest is never allowed.**
- Requires a dedicated role, `Finance Precision Reader`. Never System Manager, never Administrator.
- Returns configuration for the requested Company and its default currency only, and rejects a
  `currency` that is not that Company's default currency. It never returns
  arbitrary global defaults or `DefaultValue` records, and it rejects a request for a Company or
  currency the caller is not scoped to.
- Reads the values internally with the framework's own helpers, and prefers calling
  `get_field_precision()` itself for the requested GL Entry `debit` or `credit` DocField with the
  Company's default currency, so the Site reports what the framework actually resolved rather than
  a re-implementation of it. The two fields are asked for separately, because each carries its own
  metadata and a Site may have customized one of them.
- Fails closed when any required value is unavailable.

### Response

Frappe wraps a whitelisted method's return value in `message`:

```json
{
  "message": {
    "company": "Acme Trading LLC",
    "currency": "USD",
    "field": {
      "doctype": "GL Entry",
      "fieldname": "debit",
      "fieldtype": "Currency",
      "options": "Company:company:default_currency",
      "precision": null
    },
    "global_currency_precision": {"configured": false, "value": null},
    "global_number_format": "#,###.##",
    "use_number_format_from_currency": true,
    "currency_number_format": "#,###.##",
    "effective_precision": 2,
    "effective_number_format": "#,###.##",
    "smallest_currency_fraction_value": "0.01",
    "source": "frappe.model.meta.get_field_precision"
  }
}
```

| Key | Meaning |
| --- | --- |
| `company`, `currency` | What the answer is about. Must be the Company and currency that were asked for |
| `field` | The GL Entry field whose precision was resolved, with its DocType metadata, including any explicit `precision`. `fieldname` must be the field that was asked for |
| `global_currency_precision.configured` | Whether a global `currency_precision` default exists at all. A configured `0` is a real precision |
| `global_currency_precision.value` | That value, or null when it is not configured |
| `global_number_format` | The global `number_format` default the resolution would use |
| `use_number_format_from_currency` | `System Settings.use_number_format_from_currency`, as a real boolean |
| `currency_number_format` | `Currency.<code>.number_format`, or `""` |
| `effective_precision` | What the Site's own `get_field_precision()` returned |
| `effective_number_format` | The format that produced it, or `""` when a precision override decided it |
| `smallest_currency_fraction_value` | Supplementary rounding metadata. Never the precision authority |
| `source` | Where the Site resolved it from, for provenance |

### What the platform does with it

`domain/precision.py` parses the response strictly and then **re-derives** the precision from those
inputs using the pinned precedence (explicit DocField precision, then the global override, then the
Currency format or the global format, then `NUMBER_FORMAT_MAP`). It then requires the Site's
`effective_precision` to equal its own answer. The debit and credit answers are resolved
independently from their own metadata and are then required to agree, so a Site that resolves the
two amount fields differently is refused rather than silently read at one of the two precisions.

Any of the following fails closed, and the posting is not reported as verified:

- a Company or currency other than the one requested;
- a `field` that is not `GL Entry.debit` or `GL Entry.credit`;
- a `field` block that is missing, whose `doctype` is not `GL Entry`, whose `fieldname` is not the
  field that was asked for, whose `fieldtype` is not exactly `Currency`, or whose `options` is not
  exactly `Company:company:default_currency`. A field whose precision describes something other
  than a Company-currency amount cannot decide how a GL amount is read;
- a `debit` and a `credit` answer that resolve to different precisions, different Companies or
  different currencies. One field's answer is never applied to the other;
- `configured` not a real boolean, or a configured override with no value, or a value with no
  override;
- `use_number_format_from_currency` not a real boolean;
- `effective_precision` not a real integer (a string or a boolean is refused);
- a missing global format when there is no override to stand in for it;
- an unknown or malformed number format;
- a disagreement between the Site's effective precision or format and the configuration it reported;
- a non-object `message`, a missing envelope, an unauthorised or failing response.

The resolved precision, its resolution path, the format, the currency and the source are recorded in
the posting evidence, so a verification can be reproduced from the record.

## What remains open

- **The extension does not exist yet.** It is an external prerequisite: a small Frappe app installed
  on each customer Site, with the role, the method and the Company scoping above. It is not part of
  this repository and not part of standard ERPNext, and this document does not claim it is
  installed anywhere.
- Until it is installed, `ErpNextClient.currency_precision` raises `PrecisionUnavailable`, the
  verification records `posting_unverified` with the reason, and no posting reaches `VERIFIED`.
- Confirming the extension on a real Site, including the role's exact permissions and the Company
  scoping, is Gate C12. It is open.
- The adapter never falls back to reading `System Settings`, `DefaultValue` or `Currency` directly,
  and a Site where those reads happen to be possible is not treated as a substitute.

## Test coverage of this contract

`tests/unit/test_gl_precision.py` covers the precedence, the eleven-format table, the strict parsing
and the re-derivation, including every malformed-response case above.
`tests/contracts/test_gl_adapter.py` covers the adapter path: the request carries the Company and the
currency, the response is parsed, a disagreement or an unusable answer makes the verification fail,
and the adapter never touches `System Settings`, `Currency` or `DefaultValue`. The fake Site serves
this endpoint so the path can be exercised; that fake is not evidence that the method exists on a
real Site.
