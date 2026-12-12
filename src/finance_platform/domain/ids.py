"""Canonical serialization, payload hashes, idempotency keys and correlation ids."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Mapping, cast, Collection

from pydantic import BaseModel


def new_correlation_id() -> str:
    return f"fin-{uuid.uuid4().hex}"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _normalise(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return _normalise(asdict(value))
    if isinstance(value, Mapping):
        return {
            str(key): _normalise(item)
            for key, item in cast("Mapping[object, object]", value).items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_normalise(item) for item in cast("Collection[object]", value)]
    if isinstance(value, BaseModel):
        return _normalise(value.model_dump(mode="python"))
    return value


def canonical_json(value: Any) -> str:
    """Deterministic JSON: sorted keys, no whitespace, Decimals as exact strings.

    The same logical payload always produces the same string, so the hash is stable across
    processes, dict insertion order and decimal formatting.
    """
    return json.dumps(
        _normalise(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def sha256_of(payload: bytes | str) -> str:
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    return hashlib.sha256(data).hexdigest()


def payload_hash(value: Any) -> str:
    """Hash of a payload, used as the subject of an approval."""
    return sha256_of(canonical_json(value))


def idempotency_key(*parts: object) -> str:
    """Deterministic key for an external write, derived from business identity."""
    joined = "|".join(str(part) for part in parts)
    return sha256_of(joined)[:40]


def evidence_hash(previous_hash: str, record: Any) -> str:
    return sha256_of(previous_hash + canonical_json(record))


def utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def ensure_sorted(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(values))
