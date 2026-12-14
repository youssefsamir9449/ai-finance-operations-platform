"""Per-customer ERPNext credentials, resolved from that customer's own OpenBao reference.

There is no global customer ERPNext credential. A customer's Site binding names the secret path that
holds that customer's API key/secret, and this module is the one place that turns the binding into a
usable credential. It refuses, rather than falling back:

* no binding for the customer;
* a binding without a secret path;
* a secret path that does not hold both fields;
* a credential that is empty, malformed or the agency's own.

Every refusal names the customer and the path and never the value, and the resolved object keeps the
secrets in `SecretStr` so a repr, a log line or an evidence record cannot leak them.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlparse

from pydantic import SecretStr

from finance_platform.config import ConfigurationError
from finance_platform.domain.integration_mappings import (
    ClientRegistry,
    CustomerRecord,
    MappingError,
)
from finance_platform.integrations.base import ExternalServiceError
from finance_platform.integrations.openbao.client import OpenBaoClient, SecretRecord

CREDENTIAL_FIELDS = ("api_key", "api_secret")
_LEGACY_IPV4_COMPONENT = r"(?:[0-9]+|0[xX][0-9a-fA-F]+)"
_LEGACY_IPV4_HOST = re.compile(
    rf"{_LEGACY_IPV4_COMPONENT}(?:\.{_LEGACY_IPV4_COMPONENT}){{0,3}}"
)


class CustomerCredentialError(ConfigurationError):
    """The customer's Site or credential cannot be used, so no call may be made with it."""


@dataclass(frozen=True)
class CustomerCredentials:
    """One customer's Site and credential, ready for a client to use."""

    customer_id: str
    site_name: str
    base_url: str
    secret_path: str
    api_key: SecretStr
    api_secret: SecretStr
    secret_version: int | None = None

    def __repr__(self) -> str:  # never print a credential
        return (
            f"CustomerCredentials(customer_id={self.customer_id!r}, site={self.site_name!r}, "
            f"secret_path={self.secret_path!r}, secret_version={self.secret_version!r})"
        )


class SecretReader(Protocol):
    def read_kv(self, path: str) -> SecretRecord: ...


def resolve_customer_credentials(
    registry: ClientRegistry,
    reader: SecretReader | OpenBaoClient,
    customer_id: str,
    *,
    require_https: bool = True,
    agency_base_url: str | None = None,
) -> CustomerCredentials:
    """Resolve this customer's own Site credential, or refuse.

    `agency_base_url`, when the caller supplies the platform's configured Agency Site, is one more
    refusal rather than a fallback: a customer binding that names the Agency Site is a binding
    that would make the agency's own Site a customer's accounting destination, so it never gets
    that far.
    """
    if not customer_id or not customer_id.strip():
        raise CustomerCredentialError("a customer id is required to resolve a Site credential")
    try:
        record: CustomerRecord = registry.get(customer_id)
    except MappingError as exc:
        raise CustomerCredentialError(
            f"customer {customer_id} has no ERPNext Site binding, so there is no Site or credential "
            "to use"
        ) from exc

    binding = record.site
    if not binding.site_name.strip():
        raise CustomerCredentialError(f"customer {customer_id} has a binding with no Site name")
    if not binding.secret_path.strip():
        raise CustomerCredentialError(
            f"customer {customer_id} has no OpenBao secret reference for {binding.site_name}; the "
            "platform does not fall back to a shared or agency credential"
        )
    if not binding.base_url.strip():
        raise CustomerCredentialError(f"customer {customer_id} has a binding with no Site URL")
    scheme = urlparse(binding.base_url).scheme
    if require_https and scheme != "https":
        raise CustomerCredentialError(
            f"the Site for customer {customer_id} must be https, not {scheme or 'no scheme'}"
        )
    if agency_base_url and _is_the_agency_site(binding.base_url, agency_base_url):
        raise CustomerCredentialError(
            f"the binding for customer {customer_id} names the Agency Site "
            f"{binding.base_url!r}, which is the platform's own Agency connection, not a "
            "customer's accounting destination: the Agency Site owns the Agency CRM and internal "
            "operational records only, and customer accounting data must never be written there"
        )

    try:
        secret = reader.read_kv(binding.secret_path)
    except ExternalServiceError as exc:
        raise CustomerCredentialError(
            f"the credential for customer {customer_id} could not be read from "
            f"{binding.secret_path}: {exc.message}"
        ) from exc

    values: dict[str, SecretStr] = {}
    for field in CREDENTIAL_FIELDS:
        try:
            value = secret.get(field)
        except Exception as exc:  # noqa: BLE001 - a missing field is a refusal, not a default
            raise CustomerCredentialError(
                f"{binding.secret_path} does not hold {field} for customer {customer_id}"
            ) from exc
        if not value.get_secret_value().strip():
            raise CustomerCredentialError(
                f"{binding.secret_path} holds an empty {field} for customer {customer_id}"
            )
        values[field] = SecretStr(value.get_secret_value().strip())

    return CustomerCredentials(
        customer_id=customer_id,
        site_name=binding.site_name,
        base_url=binding.base_url,
        secret_path=binding.secret_path,
        api_key=values["api_key"],
        api_secret=values["api_secret"],
        secret_version=secret.version,
    )


def _site_authority(url: str) -> tuple[str, int | None]:
    """One Site URL's authority, folded the way the Agency boundary compares it.

    The comparison key is the host and a port that is only meaningful when it is not the URL's
    own scheme default: `https://host` and `https://host:443` are the same Site, `http://host`
    and `http://host:80` are the same Site, and because the policy is scheme-insensitive,
    `https://host` and `http://host` are the same Site too. An explicitly configured non-default
    port stays a distinct origin on purpose: it names a different Site.

    The host is compared case-insensitively, without its DNS trailing dot, and an IPv6 literal is
    compared as `urlsplit` normalises it (brackets and case). A URL that cannot be reduced to a
    comparable authority is not "a different Site" - it is a URL the guard cannot judge, so it is
    refused rather than compared ambiguously.
    """

    try:
        parsed = urlparse((url or "").strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise CustomerCredentialError(
            f"{url!r} is not a usable Site URL: its authority is malformed, so it cannot be "
            "compared with the Agency Site"
        ) from exc
    if not host:
        raise CustomerCredentialError(
            f"{url!r} names no Site host, so it cannot be compared with the Agency Site"
        )
    if ":" in host:
        # An IPv6 literal must be compared in one canonical spelling, not as whatever mixture of
        # case and zero padding each side happened to use: `2001:0DB8::1` and `2001:db8::1` are
        # the same address.
        try:
            host = str(ipaddress.IPv6Address(host))
        except ValueError as exc:
            raise CustomerCredentialError(
                f"{url!r} does not name a usable IPv6 Site host, so it cannot be compared with "
                "the Agency Site"
            ) from exc
    else:
        try:
            host = str(ipaddress.IPv4Address(host))
        except ValueError:
            # The system resolver also accepts legacy numeric IPv4 spellings such as 127.1,
            # 2130706433 and 0x7f000001. They reach the same socket as 127.0.0.1, so leaving
            # them as distinct hostname strings would let a customer binding alias the Agency Site.
            # Only numeric-looking IPv4 forms are passed to inet_aton; ordinary DNS names are not
            # resolved here and remain ordinary case-folded hostnames.
            if _LEGACY_IPV4_HOST.fullmatch(host):
                try:
                    host = socket.inet_ntoa(socket.inet_aton(host))
                except OSError as exc:
                    raise CustomerCredentialError(
                        f"{url!r} does not name a usable IPv4 Site host, so it cannot be compared "
                        "with the Agency Site"
                    ) from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise CustomerCredentialError(
            f"{url!r} is not an http or https Site URL, so the port it would be reached on "
            "cannot be established for the Agency Site comparison"
        )
    default_port = 443 if scheme == "https" else 80
    return host, None if port in (None, default_port) else port


def _is_the_agency_site(customer_url: str, agency_url: str) -> bool:
    """Whether two URLs name the same Site, comparing scheme-insensitively.

    A trailing slash, an http/https difference, a hostname spelled with different case, a DNS
    trailing dot and a scheme-default port written out explicitly must not let an Agency Site slip
    past the boundary as a customer destination. Neither side of the comparison may be malformed:
    an unusable URL raises rather than comparing as merely "different", because a guard that
    cannot judge is a guard that can be bypassed.
    """

    return _site_authority(customer_url) == _site_authority(agency_url)


def assert_not_the_agency_credential(
    credentials: CustomerCredentials, *, agency_api_key: SecretStr | str | None
) -> None:
    """Refuse a customer whose secret is the agency's own key.

    One credential in two places is how an agency action becomes a customer action. If the values are
    the same, the customer's Site is being driven by the agency's identity, and the operation is
    refused.
    """
    if agency_api_key is None:
        return
    agency = (
        agency_api_key.get_secret_value()
        if isinstance(agency_api_key, SecretStr)
        else agency_api_key
    )
    if agency and credentials.api_key.get_secret_value() == agency:
        raise CustomerCredentialError(
            f"customer {credentials.customer_id} is configured with the agency's own credential; "
            "customer and agency credentials must stay separate"
        )


__all__ = [
    "CREDENTIAL_FIELDS",
    "CustomerCredentialError",
    "CustomerCredentials",
    "SecretReader",
    "assert_not_the_agency_credential",
    "resolve_customer_credentials",
]
