"""Object-storage contract for customer documents and evidence.

S3-compatible in production (SeaweedFS is one optional implementation). The platform never stores
document bytes in its own database, and never overwrites an object: a correction is a new object.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from finance_platform.domain.ids import sha256_of


@dataclass(frozen=True)
class StoredObject:
    key: str
    sha256: str
    size: int
    content_type: str


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes, *, content_type: str) -> StoredObject: ...

    def get(self, key: str) -> bytes: ...

    def exists(self, key: str) -> bool: ...


def document_key(customer_id: str, digest: str, filename: str) -> str:
    """Content-addressed key: the same document uploaded twice is one object."""
    safe_name = filename.replace("/", "_").replace("\\", "_")
    return f"customers/{customer_id}/documents/{digest}/{safe_name}"


def evidence_key(customer_id: str, process_id: str, sequence: int) -> str:
    return f"customers/{customer_id}/evidence/{process_id}/{sequence:04d}.json"


@dataclass
class InMemoryObjectStore:
    """Test double. Never used outside tests and local development."""

    objects: dict[str, bytes] = field(default_factory=dict)

    def put(self, key: str, data: bytes, *, content_type: str) -> StoredObject:
        self.objects[key] = data
        return StoredObject(
            key=key, sha256=sha256_of(data), size=len(data), content_type=content_type
        )

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def exists(self, key: str) -> bool:
        return key in self.objects
