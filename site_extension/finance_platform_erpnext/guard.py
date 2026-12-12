"""Who may call this app, and for which Company.

Every rule here is read from Site-side configuration (``frappe.conf``), never from the request. A
caller can name a Company; only the configuration can authorise one.

The shape of ``finance_platform_purchase_invoice`` in ``site_config.json``:

    {
      "integration_user": "finplat-integration@example.test",
      "match_role": "Finance Purchase Invoice Matcher",
      "ensure_role": "Finance Purchase Invoice Creator",
      "companies": ["Example Company"]
    }

A missing, empty or malformed block authorises nobody: the app fails closed rather than guessing an
integration principal.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

import frappe

CONFIG_KEY = "finance_platform_purchase_invoice"
MATCH_ROLE_KEY = "match_role"
ENSURE_ROLE_KEY = "ensure_role"


class NotAuthorized(frappe.PermissionError):
    """The caller is not the dedicated integration principal this capability is granted to."""


def configuration() -> dict[str, Any]:
    """The trusted Site-side block, or a refusal."""
    raw = frappe.conf.get(CONFIG_KEY)
    if not isinstance(raw, Mapping):
        raise NotAuthorized(
            f"this Site has no {CONFIG_KEY} configuration, so the capability is not enabled"
        )
    user = raw.get("integration_user")
    companies = raw.get("companies")
    if not isinstance(user, str) or not user.strip():
        raise NotAuthorized("the capability has no configured integration principal")
    if not isinstance(companies, (list, tuple)) or not companies:
        raise NotAuthorized("the capability has no configured Company allowlist")
    if any(not isinstance(company, str) or not company.strip() for company in companies):
        raise NotAuthorized("the configured Company allowlist contains an empty or non-string entry")
    return dict(raw)


def _roles_of(user: str) -> set[str]:
    return {str(row.role) for row in frappe.get_doc("User", user).roles}


def require_principal(*, roles: Iterable[str]) -> str:
    """Prove the session user is the configured principal and holds every required role.

    A role is an explicit grant to this narrow capability, not general invoice administration. The
    check is the Site's own: knowing a method name is not authorization.
    """
    config = configuration()
    user = frappe.session.user
    if not user or user in {"Guest", "Administrator"}:
        raise NotAuthorized("this capability is not available to the session user")
    if user != config["integration_user"]:
        raise NotAuthorized(
            "this capability is granted to the configured integration principal only"
        )
    required = [role for role in roles if role]
    if not required:
        raise NotAuthorized("the capability has no configured role to require")
    held = _roles_of(user)
    missing = sorted(set(required) - held)
    if missing:
        raise NotAuthorized(f"the integration principal is missing {', '.join(missing)}")
    return user


def require_company(company: Any) -> str:
    """The requested Company, if the Site's allowlist names it exactly."""
    config = configuration()
    if not isinstance(company, str) or not company.strip():
        raise NotAuthorized("a Company is required")
    if company not in config["companies"]:
        raise NotAuthorized("the requested Company is not in this Site's allowlist")
    return company


def authorized_roles() -> tuple[str, str]:
    """The match and ensure roles, as configured."""
    config = configuration()
    match_role = config.get(MATCH_ROLE_KEY)
    ensure_role = config.get(ENSURE_ROLE_KEY)
    for key, value in ((MATCH_ROLE_KEY, match_role), (ENSURE_ROLE_KEY, ensure_role)):
        if not isinstance(value, str) or not value.strip():
            raise NotAuthorized(f"the capability has no configured {key}")
    return match_role, ensure_role
