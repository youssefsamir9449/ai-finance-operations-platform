"""Hash-linked evidence.

Every step of a finance process appends a record. Records are append-only and each carries the
hash of its predecessor, so removing or reordering one is detectable without a central log.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping

from finance_platform.domain.ids import evidence_hash, new_id, utcnow


class EvidenceChainBroken(RuntimeError):
    pass


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    sequence: int
    kind: str
    occurred_at: datetime
    correlation_id: str
    process_id: str
    customer_id: str
    source_system: str
    source_ref: str
    payload_hash: str
    previous_hash: str
    record_hash: str
    storage_key: str | None = None
    detail: Mapping[str, Any] | None = None


class EvidenceLog:
    """Append-only chain for one process instance."""

    def __init__(
        self,
        *,
        customer_id: str,
        process_id: str,
        correlation_id: str,
        clock: Callable[[], datetime] = utcnow,
        genesis_hash: str = "0" * 64,
    ) -> None:
        self.customer_id = customer_id
        self.process_id = process_id
        self.correlation_id = correlation_id
        self._clock = clock
        self._genesis = genesis_hash
        self._records: list[EvidenceRecord] = []

    @property
    def records(self) -> tuple[EvidenceRecord, ...]:
        return tuple(self._records)

    @property
    def root_hash(self) -> str:
        return self._records[-1].record_hash if self._records else self._genesis

    def append(
        self,
        kind: str,
        *,
        source_system: str,
        source_ref: str,
        payload_hash: str,
        storage_key: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> EvidenceRecord:
        previous = self.root_hash
        body = {
            "kind": kind,
            "correlation_id": self.correlation_id,
            "process_id": self.process_id,
            "customer_id": self.customer_id,
            "source_system": source_system,
            "source_ref": source_ref,
            "payload_hash": payload_hash,
            "detail": dict(detail or {}),
        }
        record = EvidenceRecord(
            evidence_id=new_id("ev"),
            sequence=len(self._records) + 1,
            kind=kind,
            occurred_at=self._clock(),
            correlation_id=self.correlation_id,
            process_id=self.process_id,
            customer_id=self.customer_id,
            source_system=source_system,
            source_ref=source_ref,
            payload_hash=payload_hash,
            previous_hash=previous,
            record_hash=evidence_hash(previous, body),
            storage_key=storage_key,
            detail=dict(detail or {}),
        )
        self._records.append(record)
        return record

    def verify(self) -> bool:
        """Recompute every link. Raises on the first break."""
        previous = self._genesis
        for record in self._records:
            if record.previous_hash != previous:
                raise EvidenceChainBroken(
                    f"record {record.sequence} does not follow the chain"
                )
            body = {
                "kind": record.kind,
                "correlation_id": record.correlation_id,
                "process_id": record.process_id,
                "customer_id": record.customer_id,
                "source_system": record.source_system,
                "source_ref": record.source_ref,
                "payload_hash": record.payload_hash,
                "detail": dict(record.detail or {}),
            }
            if evidence_hash(previous, body) != record.record_hash:
                raise EvidenceChainBroken(f"record {record.sequence} was modified")
            previous = record.record_hash
        return True
