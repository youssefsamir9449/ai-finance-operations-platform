"""Verification artefacts for the gates that need a real Site.

C11 and C12 are questions about a Site's ledger, so the code here verifies captured evidence and says
plainly which questions a bundle can and cannot answer. Nothing in this package contacts a Site.
"""

from finance_platform.verification.site_evidence import (
    BLOCKED,
    CLOSED,
    IMPLEMENTED_NOT_VERIFIED,
    OPEN,
    EvidenceBundle,
    EvidenceError,
    GateOutcome,
    bundle_from_mapping,
    load_bundle,
    verify,
    verify_c11,
    verify_c12,
)

__all__ = [
    "BLOCKED",
    "CLOSED",
    "IMPLEMENTED_NOT_VERIFIED",
    "OPEN",
    "EvidenceBundle",
    "EvidenceError",
    "GateOutcome",
    "bundle_from_mapping",
    "load_bundle",
    "verify",
    "verify_c11",
    "verify_c12",
]
