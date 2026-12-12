"""Object-storage contract for customer documents and evidence.

S3-compatible in production (SeaweedFS is one optional implementation). The platform never stores
document bytes in its own database, and never overwrites an object: a correction is a new object.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, cast

from finance_platform.domain.ids import sha256_of


class DocumentOwnershipError(RuntimeError):
    """The object is not this customer's, or its key cannot be attributed safely.

    A read that cannot attribute an object to the requesting customer is refused, not attempted: a
    key prefix is a convention, and a convention is not an authorization decision.
    """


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


DOCUMENT_PREFIX = "customers"


def document_key(customer_id: str, digest: str, filename: str) -> str:
    """Content-addressed key: the same document uploaded twice is one object."""
    safe_name = filename.replace("/", "_").replace("\\", "_")
    return f"{DOCUMENT_PREFIX}/{customer_id}/documents/{digest}/{safe_name}"


def document_key_owner(object_key: str) -> str:
    """The customer a document key belongs to, or a refusal.

    The key must be exactly the shape `document_key` produces. Empty segments, `.`, `..`, a
    backslash, a NUL byte, a leading slash or a different number of segments are all refused: each of
    them is a way to make a key look like one customer's while naming another object.
    """
    if not isinstance(cast("object", object_key), str) or not object_key:
        raise DocumentOwnershipError("an object key is required")
    if "\\" in object_key or "\x00" in object_key or object_key.startswith("/"):
        raise DocumentOwnershipError("the object key contains a character that cannot be attributed")
    segments = object_key.split("/")
    if len(segments) != 5:
        raise DocumentOwnershipError(
            "the object key is not a document key: expected "
            "customers/<customer>/documents/<digest>/<filename>"
        )
    prefix, customer_id, kind, digest, filename = segments
    if prefix != DOCUMENT_PREFIX:
        raise DocumentOwnershipError("the object key does not start with the document prefix")
    if kind != "documents":
        raise DocumentOwnershipError("the object key is not a document key")
    for label, value in (("customer", customer_id), ("digest", digest), ("filename", filename)):
        if not value or value in {".", ".."}:
            raise DocumentOwnershipError(f"the object key has no usable {label} segment")
    return customer_id


def read_document(
    store: "ObjectStore",
    *,
    customer_id: str,
    object_key: str,
    expected_sha256: str | None = None,
) -> bytes:
    """Read one document, for one customer, and prove it is the document that was received.

    Ownership is decided here, at read time, from the key itself: a key that belongs to another
    customer, that cannot be attributed, or whose bytes do not hash to the receipt's digest is
    refused. Every store implementation goes through this function, so a production store cannot be
    laxer than the in-memory one.
    """
    owner = document_key_owner(object_key)
    if not customer_id or not customer_id.strip():
        raise DocumentOwnershipError("a document read requires the requesting customer")
    if owner != customer_id:
        raise DocumentOwnershipError(
            "the object belongs to a different customer, so this read is refused"
        )
    data = store.get(object_key)
    if expected_sha256 and sha256_of(data) != expected_sha256:
        raise DocumentOwnershipError(
            "the stored object does not match the digest recorded on the receipt, so it is not "
            "extracted"
        )
    return data


def evidence_key(customer_id: str, process_id: str, sequence: int) -> str:
    return f"customers/{customer_id}/evidence/{process_id}/{sequence:04d}.json"


@dataclass
class InMemoryObjectStore:
    """Test double. Never used outside tests and local development."""

    objects: dict[str, bytes] = field(default_factory=dict[str, bytes])

    def put(self, key: str, data: bytes, *, content_type: str) -> StoredObject:
        self.objects[key] = data
        return StoredObject(
            key=key, sha256=sha256_of(data), size=len(data), content_type=content_type
        )

    def get(self, key: str) -> bytes:
        return self.objects[key]

    def exists(self, key: str) -> bool:
        return key in self.objects
