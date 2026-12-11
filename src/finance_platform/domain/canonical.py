"""One canonical snapshot, used by every step that has to agree about what was approved.

The envelope binds tenant and process identity to the financial content, so two customers with
identical invoice data can never share an authorization, and a change of document identity
invalidates the approval even when the amounts are the same. The financial content is not padded
with operational metadata to force uniqueness: identity lives in the envelope, where it belongs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from finance_platform.domain.ids import payload_hash

CANONICAL_VERSION = "approval-envelope/1"
SNAPSHOT_SCHEMA = "approval-snapshot/3"


@dataclass(frozen=True)
class ApprovalIdentity:
    """Who and what this approval is about. Never derived from a signal or a caller argument."""

    customer_id: str
    site: str
    legal_entity: str
    company: str
    process_id: str
    workflow_id: str
    doctype: str
    subject_ref: str
    document_ref: str = ""

    def tenant(self) -> dict[str, str]:
        return {
            "customer_id": self.customer_id,
            "site": self.site,
            "legal_entity": self.legal_entity,
            "company": self.company,
        }

    def process(self) -> dict[str, str]:
        return {
            "process_id": self.process_id,
            "workflow_id": self.workflow_id,
            "doctype": self.doctype,
            "subject_ref": self.subject_ref,
            "document_ref": self.document_ref,
        }

    def as_mapping(self) -> dict[str, Any]:
        return {**self.tenant(), **self.process()}

    def differs_from(self, other: "ApprovalIdentity") -> tuple[str, ...]:
        """The fields where two identities disagree, by name."""
        mine = self.as_mapping()
        theirs = other.as_mapping()
        return tuple(sorted(key for key in mine if mine[key] != theirs.get(key)))


def build_snapshot(identity: ApprovalIdentity, financial: Mapping[str, Any]) -> dict[str, Any]:
    """The one canonical object: versioned, deterministic, tenant-bound."""
    return {
        "schema": SNAPSHOT_SCHEMA,
        "canonicalization": {
            "version": CANONICAL_VERSION,
            "money": "2dp-string",
            "quantity": "4dp-string",
            "dates": "iso-8601",
            "ordering": "document-order",
        },
        "tenant": identity.tenant(),
        "process": identity.process(),
        "financial": dict(financial),
    }


def snapshot_hash(snapshot: Mapping[str, Any]) -> str:
    return payload_hash(snapshot)
