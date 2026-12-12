"""Site-dependent release gates with strict response and provenance semantics."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, cast

from finance_platform.domain.gl import GL_ENTRY_FIELDS, REQUIRED_ENTRY_FIELDS
from finance_platform.domain.precision import (
    PRECISION_METHOD,
    CurrencyPrecision,
    PrecisionConfiguration,
    PrecisionUnavailable,
    resolve_gl_entry_precision,
)
from finance_platform.staging.config import (
    NON_SITE_GATES,
    PostingUnderTest,
    StagingConfig,
    extension_api_method,
)
from finance_platform.staging.site import (
    HttpSiteOperator,
    SiteOperator,
    SiteUnavailable,
    is_authenticated_live_site,
)

GL_ENTRY = "GL Entry"
GL_FIELDS = list(GL_ENTRY_FIELDS)
GL_PAGE_SIZE = 100
GL_MAX_ROWS = 500

CLOSED = "CLOSED"
OPEN = "OPEN"
BLOCKED = "BLOCKED"
IMPLEMENTED_NOT_VERIFIED = "IMPLEMENTED_NOT_VERIFIED"

_PERMISSION_FIELDS = (
    "name",
    "user",
    "allow",
    "for_value",
    "apply_to_all_doctypes",
    "applicable_for",
    "is_default",
    "hide_descendants",
)


@dataclass(frozen=True)
class GateCheck:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class GateResult:
    gate: str
    status: str
    checks: tuple[GateCheck, ...]
    reason: str = ""
    origin: str = "no-site"

    @property
    def closed(self) -> bool:
        return self.status == CLOSED


def _users_argument(config: StagingConfig) -> str:
    from finance_platform.staging.deploy import users_argument

    return json.dumps(users_argument(config), sort_keys=True)


def _roles_answer(answer: object, *, user: str) -> list[str]:
    rows = cast("list[object]", answer) if isinstance(answer, list) else None
    if rows is None or not all(isinstance(role, str) and role for role in rows):
        raise SiteUnavailable(f"user_roles for {user} did not return a list of role names")
    if len(rows) != len(set(rows)):
        raise SiteUnavailable(f"user_roles for {user} returned duplicate role names")
    return cast("list[str]", rows)


def _flag_is(value: object, expected: int) -> bool:
    return isinstance(value, (int, bool)) and value in (0, 1) and value == expected


#: Public aliases for the two validators the preflight kit shares with this module.
flag_is = _flag_is


def _permission_contract(user: str, expected_companies: set[str], answer: object) -> tuple[bool, str]:
    if not isinstance(answer, list):
        raise SiteUnavailable(f"company_permissions for {user} did not return a list")
    actual_companies: list[str] = []
    permission_names: list[str] = []
    invalid: list[str] = []
    for index, row in enumerate(cast("list[object]", answer)):
        if not isinstance(row, Mapping) or set(cast("Mapping[str, Any]", row)) != set(
            _PERMISSION_FIELDS
        ):
            raise SiteUnavailable(
                f"company_permissions for {user} returned an incomplete permission row at index {index}"
            )
        row = cast("Mapping[str, Any]", row)
        value = str(row.get("for_value") or "")
        actual_companies.append(value)
        if row.get("user") != user or row.get("allow") != "Company":
            invalid.append(f"{value or index}: wrong permission identity")
        if not _flag_is(row.get("apply_to_all_doctypes"), 1):
            invalid.append(f"{value}: not global across DocTypes")
        if row.get("applicable_for") not in (None, ""):
            invalid.append(f"{value}: scoped to {row.get('applicable_for')}")
        if not _flag_is(row.get("is_default"), 0):
            invalid.append(f"{value}: marked default")
        if not _flag_is(row.get("hide_descendants"), 1):
            invalid.append(f"{value}: descendants are visible")
        if not isinstance(row.get("name"), str) or not row.get("name"):
            invalid.append(f"{value}: missing permission identity")
        else:
            permission_names.append(row["name"])
    missing = sorted(expected_companies - set(actual_companies))
    unexpected = sorted(set(actual_companies) - expected_companies)
    duplicates = sorted(value for value in set(actual_companies) if actual_companies.count(value) > 1)
    if len(permission_names) != len(set(permission_names)):
        invalid.append("duplicate User Permission row identity")
    ok = not (missing or unexpected or duplicates or invalid) and len(actual_companies) == len(expected_companies)
    detail = (
        "exact global Company permissions verified"
        if ok
        else f"missing {missing}, unexpected {unexpected}, duplicates {duplicates}, invalid {sorted(invalid)}"
    )
    return ok, detail


def a18(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """A18: exact integration roles, exact global Company permissions and safe read-back."""
    checks: list[GateCheck] = []
    users_json = _users_argument(config)
    expected_users = {user.name for user in config.users}
    expected_companies = {company.name for company in config.companies}

    for user in config.users:
        answer = operator.call(
            extension_api_method(config.extension.name, "user_roles"),
            params={"user": user.name},
        )
        roles = _roles_answer(answer, user=user.name)
        held = set(roles)
        missing = sorted(set(user.roles) - held)
        extra = sorted(held - set(user.roles))
        privileged = sorted(held & {"System Manager", "Administrator"})
        checks.append(
            GateCheck(
                f"roles:{user.name}",
                not missing and not extra and not privileged,
                "roles exactly match the configured set"
                if not missing and not extra and not privileged
                else f"missing {missing}, unexpected {extra}, privileged {privileged}",
            )
        )

    permissions = operator.call(
        extension_api_method(config.extension.name, "company_permissions"),
        params={"users": users_json},
    )
    if not isinstance(permissions, Mapping) or set(cast("Mapping[str, Any]", permissions)) != expected_users:
        raise SiteUnavailable("company_permissions returned missing or unexpected integration users")
    permissions = cast("Mapping[str, Any]", permissions)
    for user in config.users:
        ok, detail = _permission_contract(
            user.name, expected_companies, permissions[user.name]
        )
        checks.append(GateCheck(f"company_permissions:{user.name}", ok, detail))

    isolation = operator.call(
        extension_api_method(config.extension.name, "isolation"),
        params={"users": users_json},
    )
    if not isinstance(isolation, Mapping):
        raise SiteUnavailable("isolation did not return an object")
    isolation = cast("Mapping[str, Any]", isolation)
    if not isinstance(isolation.get("isolated"), bool):
        raise SiteUnavailable("isolation did not return a boolean isolated value")
    per_user = isolation.get("per_user")
    if not isinstance(per_user, Mapping) or set(cast("Mapping[str, Any]", per_user)) != expected_users:
        raise SiteUnavailable("isolation returned missing or unexpected per-user results")
    per_user = cast("Mapping[str, Any]", per_user)
    for user in config.users:
        item = per_user[user.name]
        if not isinstance(item, Mapping):
            raise SiteUnavailable(f"isolation for {user.name} is not an object")
        item = cast("Mapping[str, Any]", item)
        required = {"ok", "expected", "actual", "missing", "unexpected", "duplicates", "invalid"}
        if set(item) != required or not isinstance(item.get("ok"), bool):
            raise SiteUnavailable(f"isolation for {user.name} has an invalid response schema")
        for field in ("expected", "actual", "missing", "unexpected", "duplicates", "invalid"):
            if not isinstance(item.get(field), list):
                raise SiteUnavailable(f"isolation for {user.name} returned malformed {field}")
        expected_fields = {
            "user", "allow", "for_value", "apply_to_all_doctypes",
            "applicable_for", "is_default", "hide_descendants",
        }
        if not all(
            isinstance(row, Mapping) and set(cast("Mapping[str, Any]", row)) == expected_fields
            for row in cast("list[object]", item["expected"])
        ):
            raise SiteUnavailable(f"isolation for {user.name} returned malformed expected permission objects")
        if not all(
            isinstance(row, Mapping)
            and set(cast("Mapping[str, Any]", row)) == set(_PERMISSION_FIELDS)
            for row in cast("list[object]", item["actual"])
        ):
            raise SiteUnavailable(f"isolation for {user.name} returned malformed actual permission objects")
        expected_values = {company.name for company in config.companies}
        for row in cast("list[Mapping[str, Any]]", item["expected"]):
            if (
                row.get("user") != user.name
                or row.get("allow") != "Company"
                or not _flag_is(row.get("apply_to_all_doctypes"), 1)
                or row.get("applicable_for") not in (None, "")
                or not _flag_is(row.get("is_default"), 0)
                or not _flag_is(row.get("hide_descendants"), 1)
            ):
                raise SiteUnavailable(
                    f"isolation for {user.name} reported an expected permission with unsafe semantics"
                )
        for field in ("missing", "unexpected", "duplicates", "invalid"):
            if not all(isinstance(value, str) for value in cast("list[object]", item[field])):
                raise SiteUnavailable(f"isolation for {user.name} returned malformed {field} details")
        reported_expected = {
            str(row.get("for_value") or "")
            for row in cast("list[Mapping[str, Any]]", item["expected"])
        }
        reported_actual = {
            str(row.get("for_value") or "")
            for row in cast("list[Mapping[str, Any]]", item["actual"])
        }
        if reported_expected != expected_values or len(item["expected"]) != len(expected_values):
            raise SiteUnavailable(f"isolation for {user.name} reported an unexpected expected Company set")
        if item["actual"] != permissions[user.name]:
            raise SiteUnavailable(f"isolation and company_permissions disagree for {user.name}")
        calculated_ok = (
            reported_actual == expected_values
            and len(item["actual"]) == len(expected_values)
            and not any(item[field] for field in ("missing", "unexpected", "duplicates", "invalid"))
        )
        if item["ok"] is not calculated_ok:
            raise SiteUnavailable(f"isolation for {user.name} has a contradictory ok value")
        checks.append(
            GateCheck(
                f"isolation:{user.name}",
                item["ok"],
                "the extension confirms exact Company isolation"
                if item["ok"]
                else f"missing {item['missing']}, unexpected {item['unexpected']}, "
                     f"duplicates {item['duplicates']}, invalid {item['invalid']}",
            )
        )
    if isolation["isolated"] != all(item["ok"] for item in per_user.values()):
        raise SiteUnavailable("isolation summary contradicts its per-user results")

    state = operator.call(
        extension_api_method(config.extension.name, "user_state"),
        params={"users": users_json},
    )
    if not isinstance(state, Mapping) or set(cast("Mapping[str, Any]", state)) != expected_users:
        raise SiteUnavailable("user_state returned missing or unexpected integration users")
    state = cast("Mapping[str, Any]", state)
    for user in config.users:
        item = state[user.name]
        if not isinstance(item, Mapping) or set(cast("Mapping[str, Any]", item)) != {
            "roles",
            "company_permissions",
        }:
            raise SiteUnavailable(f"user_state for {user.name} has an invalid response schema")
        item = cast("Mapping[str, Any]", item)
        roles = _roles_answer(item.get("roles"), user=user.name)
        role_ok = set(roles) == set(user.roles)
        state_permissions_ok, state_permissions_detail = _permission_contract(
            user.name, expected_companies, item.get("company_permissions")
        )
        checks.append(
            GateCheck(
                f"user_state:{user.name}",
                role_ok and state_permissions_ok,
                "roles and permission state read back exactly"
                if role_ok and state_permissions_ok
                else f"roles {roles!r}; {state_permissions_detail}",
            )
        )
        if item["company_permissions"] != permissions[user.name]:
            raise SiteUnavailable(f"user_state and company_permissions disagree for {user.name}")
    return checks


def c10(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    raise SiteUnavailable(
        "C10 is BLOCKED: the durable approval store and atomic posting-claim path are not available "
        "to this staging kit"
    )


def _posting(config: StagingConfig):
    if config.posting is None:
        raise SiteUnavailable(
            "no posting under test is configured, so there is no voucher whose ledger effect could be verified"
        )
    return config.posting


def _precision(
    operator: SiteOperator, posting: PostingUnderTest
) -> tuple[CurrencyPrecision, Mapping[str, Any], Mapping[str, Any]]:
    answers: dict[str, Mapping[str, Any]] = {}
    for field_name in ("debit", "credit"):
        answer = operator.call(
            PRECISION_METHOD,
            params={
                "company": posting.company,
                "currency": posting.currency,
                "field": field_name,
            },
        )
        if not isinstance(answer, Mapping):
            raise SiteUnavailable(
                f"the precision method answered for {field_name} with something that is not an object"
            )
        answers[field_name] = cast("Mapping[str, Any]", answer)
    try:
        debit = PrecisionConfiguration.from_site_response(
            answers["debit"], company=posting.company, currency=posting.currency, field_name="debit"
        )
        credit = PrecisionConfiguration.from_site_response(
            answers["credit"], company=posting.company, currency=posting.currency, field_name="credit"
        )
        resolved = resolve_gl_entry_precision(debit, credit)
    except PrecisionUnavailable as exc:
        raise SiteUnavailable(f"the Site's precision answer cannot be used: {exc}") from exc
    return resolved, answers["debit"], answers["credit"]


def _gl_filters(posting: PostingUnderTest) -> list[list[Any]]:
    return [
        ["voucher_type", "=", posting.voucher_type],
        ["voucher_no", "=", posting.voucher_no],
        ["company", "=", posting.company],
    ]


def _voucher_state(operator: SiteOperator, posting: PostingUnderTest) -> GateCheck:
    rows = operator.read(
        posting.voucher_type,
        filters=[["name", "=", posting.voucher_no]],
        fields=["name", "company", "docstatus"],
        limit=2,
    )
    if not rows:
        raise SiteUnavailable(
            f"{posting.voucher_type} {posting.voucher_no} is not available on the Site"
        )
    if len(rows) != 1 or not isinstance(cast("object", rows[0]), Mapping):
        raise SiteUnavailable(
            f"{posting.voucher_type} {posting.voucher_no} did not resolve to exactly one voucher"
        )
    voucher = rows[0]
    if not all(field in voucher for field in ("name", "company", "docstatus")):
        raise SiteUnavailable("the voucher response lacks name, Company or docstatus")
    problems: list[str] = []
    if voucher["name"] != posting.voucher_no:
        problems.append(f"returned voucher name {voucher['name']!r}")
    if voucher["company"] != posting.company:
        problems.append(f"Company {voucher['company']!r}, expected {posting.company!r}")
    docstatus = voucher["docstatus"]
    if isinstance(docstatus, bool) or docstatus not in (1, "1"):
        problems.append(f"docstatus {docstatus!r}, expected Submitted (1)")
    return GateCheck(
        "voucher:identity_and_submitted",
        not problems,
        "the configured voucher is submitted for the configured Company and DocType"
        if not problems
        else "; ".join(problems),
    )


def _complete_gl(
    operator: SiteOperator, posting: PostingUnderTest
) -> tuple[list[dict[str, Any]], int, bool, int]:
    """Count, read every bounded page, probe beyond the end, then re-count."""
    filters = _gl_filters(posting)
    initial = operator.count(GL_ENTRY, filters=filters)
    reported_initial = cast("object", initial)
    if (
        isinstance(reported_initial, bool)
        or not isinstance(reported_initial, int)
        or reported_initial < 0
    ):
        raise SiteUnavailable(f"the Site returned an invalid GL count {initial!r}")
    if initial == 0:
        raise SiteUnavailable(
            f"{posting.voucher_type} {posting.voucher_no} has zero GL Entry rows; "
            "an empty set is not posting evidence"
        )
    if initial > GL_MAX_ROWS:
        raise SiteUnavailable(
            f"the Site reports {initial} GL rows for {posting.voucher_no}, beyond the {GL_MAX_ROWS} "
            "row verification limit"
        )

    rows: list[dict[str, Any]] = []
    names: set[str] = set()
    while len(rows) < initial:
        requested = min(GL_PAGE_SIZE, initial - len(rows))
        page = operator.read(
            GL_ENTRY,
            filters=filters,
            fields=GL_FIELDS,
            limit=requested,
            limit_start=len(rows),
            order_by="name asc",
        )
        if not isinstance(cast("object", page), list) or not all(
            isinstance(row, Mapping) for row in cast("list[object]", page)
        ):
            raise SiteUnavailable("the GL paged read returned a malformed page")
        if not page:
            raise SiteUnavailable(
                f"the Site reported {initial} GL rows for {posting.voucher_no} but the paged read "
                f"stopped at {len(rows)}"
            )
        if len(page) > requested:
            raise SiteUnavailable(
                f"the GL page returned {len(page)} rows when at most {requested} were requested"
            )
        for row in page:
            missing = sorted(field for field in REQUIRED_ENTRY_FIELDS if field not in row)
            if missing:
                raise SiteUnavailable(
                    f"a returned GL row is missing required accounting fields: {missing}"
                )
            if not row.get("name") or str(row["name"]) in names:
                raise SiteUnavailable("the GL paged read returned a row with no identity or a duplicate")
            names.add(str(row["name"]))
            if row.get("voucher_type") != posting.voucher_type:
                raise SiteUnavailable("a returned GL row belongs to a different voucher type")
            if row.get("voucher_no") != posting.voucher_no:
                raise SiteUnavailable("a returned GL row belongs to a different voucher")
            if not isinstance(row.get("account"), str) or not row["account"].strip():
                raise SiteUnavailable("a returned GL row has no usable account")
            if not _flag_is(row.get("is_cancelled"), 0):
                raise SiteUnavailable("a returned GL row is cancelled or has malformed cancellation state")
            for amount_field in ("debit", "credit"):
                value = row.get(amount_field)
                if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                    raise SiteUnavailable(f"a returned GL row has malformed {amount_field}")
                try:
                    amount = Decimal(str(value))
                except (InvalidOperation, ValueError):
                    raise SiteUnavailable(f"a returned GL row has malformed {amount_field}") from None
                if not amount.is_finite():
                    raise SiteUnavailable(f"a returned GL row has non-finite {amount_field}")
        rows.extend(dict(cast("Mapping[str, Any]", row)) for row in cast("list[object]", page))

    beyond = operator.read(
        GL_ENTRY,
        filters=filters,
        fields=["name"],
        limit=1,
        limit_start=initial,
        order_by="name asc",
    )
    if not isinstance(cast("object", beyond), list) or not all(
        isinstance(row, Mapping) for row in cast("list[object]", beyond)
    ):
        raise SiteUnavailable("the GL extra-row probe returned a malformed response")
    if len(beyond) > 1:
        raise SiteUnavailable("the GL extra-row probe exceeded its one-row limit")
    final = operator.count(GL_ENTRY, filters=filters)
    reported_final = cast("object", final)
    if (
        isinstance(reported_final, bool)
        or not isinstance(reported_final, int)
        or reported_final < 0
    ):
        raise SiteUnavailable(f"the Site returned an invalid final GL count {final!r}")
    return rows, initial, bool(beyond), final


def c11(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C11 cannot be closed without an authoritative durable approval record.

    domain.approvals currently exposes only InMemoryApprovalStore (durable=False). A file path, valid
    accounting JSON, payload hash computed at verification time, or a Site voucher is not an approval.
    """
    _posting(config)
    raise SiteUnavailable(
        "C11 is BLOCKED: no authoritative durable ApprovalStore record is available to bind the "
        "approved snapshot, approval identity, payload hash, customer, Company, voucher and posting claim"
    )


def c12(config: StagingConfig, operator: SiteOperator) -> list[GateCheck]:
    """C12: submitted voucher, Site precision, and a non-empty stable complete GL set."""
    posting = _posting(config)
    precision, debit_answer, credit_answer = _precision(operator, posting)
    voucher_check = _voucher_state(operator, posting)
    rows, initial, probe, final = _complete_gl(operator, posting)

    foreign = [
        row for row in rows
        if str(row.get("company") or "") != posting.company
        or row.get("voucher_type") != posting.voucher_type
        or row.get("voucher_no") != posting.voucher_no
    ]
    return [
        GateCheck(
            "precision:from_site",
            bool(precision.source),
            precision.source,
        ),
        GateCheck(
            "precision:both_fields_agree",
            True,
            f"debit and credit both resolve to {precision.decimals} decimals",
        ),
        GateCheck(
            "precision:reported_matches",
            debit_answer.get("effective_precision") == precision.decimals
            and credit_answer.get("effective_precision") == precision.decimals,
            f"the Site reported {debit_answer.get('effective_precision')!r} and "
            f"{credit_answer.get('effective_precision')!r}, re-derived {precision.decimals}",
        ),
        voucher_check,
        GateCheck(
            "company_and_voucher:every_row_attributed",
            not foreign,
            "every GL row belongs to the exact configured voucher and Company"
            if not foreign
            else f"{len(foreign)} GL row(s) have incorrect voucher or Company attribution",
        ),
        GateCheck(
            "count:stable",
            initial == final,
            f"count {initial} -> {final} while the set was read",
        ),
        GateCheck(
            "count:complete",
            len(rows) == initial == final and not probe,
            f"{len(rows)} row(s) read, count {initial} -> {final}, extra row: {probe}",
        ),
    ]


PROFILES = {"A18": a18, "C10": c10, "C11": c11, "C12": c12}
KNOWN_GATES = tuple(PROFILES) + tuple(NON_SITE_GATES)


def _live_site(operator: SiteOperator, config: StagingConfig) -> bool:
    if type(operator) is not HttpSiteOperator or operator._client is not None:
        return False
    facts = operator.probe()
    if facts.site.rstrip("/") != config.site_url.rstrip("/"):
        raise SiteUnavailable(
            f"authenticated Site identity {facts.site!r} does not match configured {config.site_url!r}"
        )
    if facts.major != config.frappe_major:
        raise SiteUnavailable(
            f"the Site runs Frappe {facts.major}, expected {config.frappe_major}"
        )
    if facts.version_of(config.extension.name) != config.extension.version:
        raise SiteUnavailable(
            f"the Site does not report {config.extension.name} {config.extension.version}"
        )
    if not is_authenticated_live_site(
        operator,
        site_url=config.site_url,
        frappe_major=config.frappe_major,
        extension=config.extension.name,
        extension_version=config.extension.version,
    ):
        raise SiteUnavailable("the Site transport did not establish an authenticated live Site identity")
    return True


def verify(
    gate: str, config: StagingConfig, *, operator: SiteOperator | None
) -> GateResult:
    if gate in NON_SITE_GATES:
        return GateResult(
            gate=gate,
            status=IMPLEMENTED_NOT_VERIFIED,
            checks=(),
            reason=(
                f"{gate} is not a Site verification: it is evidence about platform stores and identity, "
                "and this kit does not verify it"
            ),
            origin="not-applicable",
        )
    profile = PROFILES.get(gate)
    if profile is None:
        return GateResult(
            gate=gate, status=BLOCKED, checks=(), reason=f"{gate} has no verification profile here"
        )
    if operator is None:
        return GateResult(
            gate=gate,
            status=BLOCKED,
            checks=(),
            reason="no Site operator was configured, so no evidence could be taken",
            origin="no-site",
        )

    live = False
    try:
        live = _live_site(operator, config)
        checks = profile(config, operator)
    except SiteUnavailable as exc:
        origin = "site" if live else (
            "no-site"
            if type(operator) is HttpSiteOperator and operator._client is None
            else "test-double"
        )
        reason = str(exc)
        if origin == "test-double":
            reason = f"untrusted test-double response; no Site evidence is established: {reason}"
        return GateResult(
            gate=gate, status=BLOCKED, checks=(), reason=reason, origin=origin
        )

    if not live:
        return GateResult(
            gate=gate,
            status=BLOCKED,
            checks=tuple(checks),
            reason=(
                "the checks were exercised against a test double; only the authenticated live Frappe "
                "15 transport can attest a Site-dependent gate"
            ),
            origin="test-double",
        )
    if checks and all(check.ok for check in checks):
        return GateResult(gate=gate, status=CLOSED, checks=tuple(checks), origin="site")
    failed = [check.name for check in checks if not check.ok]
    return GateResult(
        gate=gate,
        status=OPEN,
        checks=tuple(checks),
        reason="failing checks: " + ", ".join(failed) if failed else "no check was taken",
        origin="site",
    )


def verify_all(
    config: StagingConfig, *, operator: SiteOperator | None, gates: tuple[str, ...] | None = None
) -> tuple[GateResult, ...]:
    wanted = gates or config.gates
    return tuple(verify(gate, config, operator=operator) for gate in wanted)


#: The permission-row validator, shared with the preflight kit.
permission_contract = _permission_contract
