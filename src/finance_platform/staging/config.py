"""The staging configuration: what a staging deployment is, and what it must never contain.

The file this reads describes a Site, its Companies, the integration users the platform acts as, the
Site extension the gates need, and where evidence goes. It carries **references** to secrets, never
secrets: an environment variable name or a secret-manager path. A literal password, token or API key in
the file is refused, because a configuration in Git is a configuration everybody can read.

Two more refusals are deliberate and come from the platform's own rules rather than from Frappe's:
an integration user may not hold `System Manager` or `Administrator`, and a Site URL has to be HTTPS
unless it is loopback.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, cast

#: Roles an integration user may never hold. The platform never grants them, and a staging
#: configuration that asks for them is refused rather than quietly honoured.
FORBIDDEN_ROLES = frozenset({"System Manager", "Administrator"})
ASSIGNABLE_ROLES = frozenset(
    {
        "Accounts User",
        "Accounts Manager",
        "Sales User",
        "Purchase User",
        "Stock User",
        "Report Manager",
    }
)

#: Keys that carry a secret. Each must be a reference (`env:NAME` or `openbao:path#field`), never a value.
SECRET_KEYS = frozenset({"password", "token", "api_key", "api_secret", "secret", "client_secret"})

#: The gates this kit can verify against a Site, and the ones it cannot.
SITE_GATES = ("A18", "C10", "C11", "C12")
NON_SITE_GATES = ("A12", "A13", "A19")


@dataclass(frozen=True)
class ExtensionEndpoint:
    """One caller-visible method in the Frappe extension contract."""

    arguments: tuple[str, ...]
    response: str
    authorization: str
    mutating: bool


EXTENSION_API_CONTRACT: dict[str, ExtensionEndpoint] = {
    "version": ExtensionEndpoint(
        arguments=(),
        response="{app: str, version: str}",
        authorization="authenticated non-Guest user",
        mutating=False,
    ),
    "user_roles": ExtensionEndpoint(
        arguments=("user",),
        response="list[str] of exact role names",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; target must be allowlisted",
        mutating=False,
    ),
    "company_permissions": ExtensionEndpoint(
        arguments=("users",),
        response="exact map[user, list[complete Company User Permission row]]",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; targets must match the integration allowlist",
        mutating=False,
    ),
    "isolation": ExtensionEndpoint(
        arguments=("users",),
        response="{isolated: bool, per_user: exact permission comparison}",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; targets must match the integration allowlist",
        mutating=False,
    ),
    "user_state": ExtensionEndpoint(
        arguments=("users",),
        response="exact map[user, {roles: list[str], company_permissions: list[row]}]",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; targets must match the integration allowlist",
        mutating=False,
    ),
    "non_company_permissions": ExtensionEndpoint(
        arguments=("users",),
        response="exact map[user, list[complete non-Company User Permission row]]",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; targets must match the integration allowlist",
        mutating=False,
    ),
    "mariadb_runtime": ExtensionEndpoint(
        arguments=(),
        response="fixed MariaDB version, isolation, locking-table engines and selected User Permission BTREE index metadata",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list",
        mutating=False,
    ),
    "apply_permissions": ExtensionEndpoint(
        arguments=("users",),
        response="{applied: list[user], state: exact read-back map}",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; targets must match the integration allowlist",
        mutating=True,
    ),
    "restore_state": ExtensionEndpoint(
        arguments=("state", "expected_current"),
        response="{restored: exact read-back map after atomic compare-and-swap}",
        authorization="Authenticated Frappe Desk/System User in the deployment-principal list; targets must match the integration allowlist",
        mutating=True,
    ),
}


def extension_api_method(extension_name: str, method_name: str) -> str:
    """Return the one fully qualified method name declared in EXTENSION_API_CONTRACT."""
    if method_name not in EXTENSION_API_CONTRACT:
        raise StagingConfigError(f"{method_name!r} is not a staging extension endpoint")
    return f"{extension_name}.api.{method_name}"


class StagingConfigError(ValueError):
    """The configuration cannot be used, and nothing will be deployed from it."""


@dataclass(frozen=True)
class IntegrationUser:
    """An integration user the platform acts as: a name, its roles, and where its secret lives."""

    name: str
    roles: tuple[str, ...]
    secret_ref: str


@dataclass(frozen=True)
class CompanyConfig:
    name: str
    currency: str


@dataclass(frozen=True)
class DeploymentAuthority:
    """The credential that may configure the Site: an operator's, never an integration user's.

    The integration users are the accounting accounts the platform acts as. One of them must never be
    able to reconfigure another, so the deployment authority is a separate principal with its own
    references, and the configuration has no default for it.
    """

    secret_ref: str
    api_secret_ref: str

    def __post_init__(self) -> None:
        for label, reference in cast(
            "tuple[tuple[str, object], ...]",
            (("secret_ref", self.secret_ref), ("api_secret_ref", self.api_secret_ref)),
        ):
            if not isinstance(reference, str) or not reference.strip():
                raise StagingConfigError(f"the deployment authority needs a {label}")
            _secret_reference(reference, where=f"the deployment authority's {label}")


@dataclass(frozen=True)
class PostingUnderTest:
    """The exact Site voucher whose Company, status and GL set C12 inspects.

    C11 remains blocked until an authoritative durable approval record can be read and bound to the
    voucher and posting operation. A local filesystem JSON path is not part of this contract.
    """

    company: str
    currency: str
    voucher_type: str
    voucher_no: str

    def __post_init__(self) -> None:
        for label, value in cast(
            "tuple[tuple[str, object], ...]",
            (
                ("company", self.company),
                ("currency", self.currency),
                ("voucher_type", self.voucher_type),
                ("voucher_no", self.voucher_no),
            ),
        ):
            if not isinstance(value, str) or not value.strip():
                raise StagingConfigError(f"the posting under test needs a {label}")


@dataclass(frozen=True)
class ExtensionSpec:
    """The Site extension the gates need: its name, its version and the methods it must expose."""

    name: str
    version: str
    methods: tuple[str, ...]


@dataclass(frozen=True)
class StagingConfig:
    site_url: str
    site_name: str
    frappe_major: str
    companies: tuple[CompanyConfig, ...]
    users: tuple[IntegrationUser, ...]
    extension: ExtensionSpec
    evidence_dir: str
    gates: tuple[str, ...]
    deployment_authority: DeploymentAuthority
    #: The voucher C12 inspects; C11 remains blocked pending authoritative approval provenance.
    posting: "PostingUnderTest | None" = None

    @property
    def host(self) -> str:
        return self.site_url.split("://", 1)[-1].split("/", 1)[0]


def load(path: str | Path) -> StagingConfig:
    """Read and validate a staging configuration. Raises `StagingConfigError` on anything doubtful."""
    file = Path(path)
    if not file.is_file():
        raise StagingConfigError(f"no staging configuration at {file}")
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise StagingConfigError(f"{file} is not valid JSON: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise StagingConfigError(f"{file} must contain an object")
    _refuse_inline_secrets(raw, where=str(file))
    return from_mapping(cast("Mapping[str, Any]", raw))


def from_mapping(raw: Mapping[str, Any]) -> StagingConfig:
    """Build a configuration from an already-parsed mapping, validating every field."""
    _refuse_inline_secrets(raw, where="the configuration")
    site_url = _text(raw, "site_url")
    if not (site_url.startswith("https://") or _is_loopback(site_url)):
        raise StagingConfigError(
            f"site_url {site_url!r} must be HTTPS: a staging Site carries customer data"
        )
    site_name = _text(raw, "site_name")
    frappe_major = str(raw.get("frappe_major") or "").strip()
    if not frappe_major.isdigit():
        raise StagingConfigError("frappe_major must be the pinned major version, e.g. \"15\"")

    companies = tuple(_company(entry) for entry in _list(raw, "companies"))
    if not companies:
        raise StagingConfigError("a staging Site needs at least one Company")
    if len({company.name for company in companies}) != len(companies):
        raise StagingConfigError("company names must be unique")

    users = tuple(_user(entry) for entry in _list(raw, "users"))
    if not users:
        raise StagingConfigError("a staging Site needs at least one integration user")
    if len({user.name for user in users}) != len(users):
        raise StagingConfigError("integration user names must be unique")

    extension = _extension(raw.get("extension"))
    authority = raw.get("deployment_authority")
    if not isinstance(authority, Mapping):
        raise StagingConfigError(
            "the configuration must name a deployment_authority: the credential that configures the "
            "Site is not an integration user's"
        )
    authority = cast("Mapping[str, Any]", authority)
    deployment_authority = DeploymentAuthority(
        secret_ref=str(authority.get("secret_ref") or ""),
        api_secret_ref=str(authority.get("api_secret_ref") or ""),
    )
    posting = _posting(raw.get("posting"))
    if posting is not None:
        company = next((item for item in companies if item.name == posting.company), None)
        if company is None:
            raise StagingConfigError(
                f"posting Company {posting.company!r} is not in the configured Company set"
            )
        if posting.currency != company.currency:
            raise StagingConfigError(
                f"posting currency {posting.currency!r} does not match {company.name!r} currency "
                f"{company.currency!r}"
            )
    gates = tuple(str(gate).strip() for gate in _list(raw, "gates"))
    unknown = sorted(set(gates) - set(SITE_GATES))
    if unknown:
        raise StagingConfigError(
            f"this kit verifies {', '.join(SITE_GATES)} against a Site, not {', '.join(unknown)}"
        )
    return StagingConfig(
        site_url=site_url.rstrip("/"),
        site_name=site_name,
        frappe_major=frappe_major,
        companies=companies,
        users=users,
        extension=extension,
        deployment_authority=deployment_authority,
        posting=posting,
        evidence_dir=str(raw.get("evidence_dir") or "evidence"),
        gates=gates,
    )


def _refuse_inline_secrets(raw: Any, *, where: str) -> None:
    """Any secret-shaped key must hold a reference, and a reference has a documented form."""
    if isinstance(raw, Mapping):
        for key, value in cast("Mapping[object, object]", raw).items():
            if str(key).lower() in SECRET_KEYS:
                if not isinstance(value, str) or not value.startswith(("env:", "openbao:")):
                    raise StagingConfigError(
                        f"{where}: {key!r} must be a reference (env:NAME or openbao:path), never a "
                        "literal secret; configuration is committed and shared"
                    )
            _refuse_inline_secrets(value, where=where)
    elif isinstance(raw, list):
        for entry in cast("list[object]", raw):
            _refuse_inline_secrets(entry, where=where)


def _company(entry: Any) -> CompanyConfig:
    if not isinstance(entry, Mapping):
        raise StagingConfigError(f"a company entry must be an object, not {entry!r}")
    entry = cast("Mapping[str, Any]", entry)
    return CompanyConfig(
        name=_text(entry, "name"), currency=_text(entry, "currency")
    )


def _user(entry: Any) -> IntegrationUser:
    if not isinstance(entry, Mapping):
        raise StagingConfigError(f"an integration user must be an object, not {entry!r}")
    entry = cast("Mapping[str, Any]", entry)
    raw_roles = _list(entry, "roles")
    if not all(isinstance(role, str) and role.strip() for role in raw_roles):
        raise StagingConfigError(f"{entry.get('name')!r} roles must be non-empty role names")
    roles = tuple(role.strip() for role in raw_roles)
    if len(roles) != len(set(roles)):
        raise StagingConfigError(f"{entry.get('name')!r} has duplicate roles")
    unsupported = sorted(set(roles) - ASSIGNABLE_ROLES)
    if unsupported:
        raise StagingConfigError(
            f"{entry.get('name')!r} requests roles outside the extension allowlist: {unsupported}"
        )
    if not roles:
        raise StagingConfigError(f"{entry.get('name')!r} needs at least one role")
    secret_ref = _text(entry, "secret_ref")
    _secret_reference(secret_ref, where=f"{entry.get('name')!r} secret_ref")
    return IntegrationUser(name=_text(entry, "name"), roles=roles, secret_ref=secret_ref)


def _secret_reference(reference: str, *, where: str) -> str:
    """A reference says where the secret is and which field of it is the credential.

    `env:NAME` is a variable this run was given. `openbao:path#field` is a KV path and the field to
    read from it; a path with no field is refused because the kit would otherwise have to guess which
    value is the password, and guessing a credential is how the wrong one gets used. A literal is
    refused outright: a configuration file is committed.
    """
    if not isinstance(cast("object", reference), str) or not reference.strip():
        raise StagingConfigError(f"{where} must be a reference (env:NAME or openbao:path#field)")
    reference = reference.strip()
    if reference.startswith("env:"):
        if not reference[len("env:") :].strip():
            raise StagingConfigError(f"{where} names no environment variable")
        return reference
    if reference.startswith("openbao:"):
        path, _, field = reference[len("openbao:") :].partition("#")
        if not path.strip():
            raise StagingConfigError(f"{where} names no OpenBao path")
        if not field.strip():
            raise StagingConfigError(
                f"{where} must name the field to read from {path} (openbao:{path}#field)"
            )
        return reference
    raise StagingConfigError(
        f"{where} must be a reference (env:NAME or openbao:path#field), not a value"
    )


def _posting(raw: Any) -> "PostingUnderTest | None":
    """The posting C11 and C12 are verified against, when the configuration names one."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise StagingConfigError("posting must be an object when it is present")
    raw = cast("Mapping[str, Any]", raw)
    if "snapshot_path" in raw:
        raise StagingConfigError(
            "posting.snapshot_path is not approval evidence; C11 requires an authoritative durable "
            "approval record and never trusts a filesystem JSON snapshot"
        )
    return PostingUnderTest(
        company=str(raw.get("company") or ""),
        currency=str(raw.get("currency") or ""),
        voucher_type=str(raw.get("voucher_type") or ""),
        voucher_no=str(raw.get("voucher_no") or ""),
    )


def _extension(raw: Any) -> ExtensionSpec:
    if not isinstance(raw, Mapping):
        raise StagingConfigError("the Site extension must be described as an object")
    raw = cast("Mapping[str, Any]", raw)
    name = _text(raw, "name")
    if name != "finance_platform_staging":
        raise StagingConfigError(
            "the staging extension must be finance_platform_staging; arbitrary app endpoints are not supported"
        )
    version = _text(raw, "version")
    methods = tuple(str(method).strip() for method in _list(raw, "methods"))
    required = {
        extension_api_method(name, method_name)
        for method_name in EXTENSION_API_CONTRACT
    }
    if len(methods) != len(set(methods)):
        raise StagingConfigError("the Site extension method contract contains duplicate endpoints")
    if set(methods) != required:
        missing = sorted(required - set(methods))
        unexpected = sorted(set(methods) - required)
        raise StagingConfigError(
            f"the Site extension method contract is incompatible: missing {missing}, unexpected {unexpected}"
        )
    return ExtensionSpec(name=name, version=version, methods=methods)


def _text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise StagingConfigError(f"{key} is required and must be non-empty text")
    return value.strip()


def _list(raw: Mapping[str, Any], key: str) -> list[Any]:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise StagingConfigError(f"{key} must be a list")
    return cast("list[Any]", value)


def _is_loopback(url: str) -> bool:
    host = url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return url.startswith("http://") and host in {"localhost", "127.0.0.1", "::1"}
