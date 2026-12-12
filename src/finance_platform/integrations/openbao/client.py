"""OpenBao KV v2 over its Vault-compatible HTTP API.

Values are returned as `SecretStr`, never logged, never serialized into evidence. Evidence records
the secret path and version, not the value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, cast

from pydantic import SecretStr

from finance_platform.integrations.base import HttpAdapter, PermanentError, json_body


def _secret(value: SecretStr | str) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


@dataclass(frozen=True)
class SecretRecord:
    path: str
    version: int | None
    values: Mapping[str, SecretStr]

    def get(self, key: str) -> SecretStr:
        try:
            return self.values[key]
        except KeyError as exc:
            raise PermanentError(
                "openbao", "read_kv", f"{self.path} has no field {key}"
            ) from exc

    def __repr__(self) -> str:  # never print values
        return f"SecretRecord(path={self.path!r}, version={self.version!r}, fields={sorted(self.values)})"


class OpenBaoClient(HttpAdapter):
    service = "openbao"

    def __init__(
        self,
        base_url: str,
        *,
        token: SecretStr | str,
        kv_mount: str = "secret",
        timeout: float = 10.0,
        **kw: Any,
    ) -> None:
        super().__init__(base_url, timeout=timeout, **kw)
        self._token = _secret(token)
        self._mount = kv_mount.strip("/")

    def _default_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "X-Vault-Token": self._token,
            "X-Vault-Request": "true",
        }

    def read_kv(self, path: str) -> SecretRecord:
        response = self.request(
            "GET",
            f"/v1/{self._mount}/data/{path.strip('/')}",
            idempotent=True,
            operation="read secret",
        )
        body = json_body(response, service=self.service, operation="read_kv")
        envelope: Mapping[str, Any] = (
            cast("Mapping[str, Any]", body) if isinstance(body, dict) else {}
        )
        data = envelope.get("data", {})
        inner: Mapping[str, Any] = (
            cast("Mapping[str, Any]", data) if isinstance(data, dict) else {}
        )
        values = inner.get("data", {})
        metadata = inner.get("metadata", {})
        if not isinstance(values, Mapping):
            raise PermanentError(self.service, "read_kv", "secret payload was not a mapping")
        return SecretRecord(
            path=path,
            version=int(metadata["version"]) if metadata.get("version") else None,
            values={
                str(key): SecretStr(str(value))
                for key, value in cast("Mapping[object, object]", values).items()
            },
        )
