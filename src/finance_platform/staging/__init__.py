"""The staging deployment kit: preflight, deploy, verify, collect evidence and roll back.

It is a runnable module rather than a document (`python -m finance_platform.staging ...`), and every part
of it is written so that a run without a Site refuses rather than reporting a pass: the gates it verifies
are Site-dependent, and a gate it could not verify stays BLOCKED.
"""

from finance_platform.staging.config import (
    StagingConfig,
    StagingConfigError,
    load,
)
from finance_platform.staging.deploy import (
    Journal,
    deploy as deploy_site,
    load_journal,
    plan,
    rollback,
)
from finance_platform.staging.evidence import (
    EvidenceReport,
    build as build_evidence,
    write as write_evidence,
)
from finance_platform.staging.preflight import Check, PreflightReport, run_preflight
from finance_platform.staging.site import (
    HttpSiteOperator,
    SecretUnavailable,
    SiteFacts,
    SiteOperator,
    SiteUnavailable,
    credential_for,
)
from finance_platform.staging.verify import GateResult, verify as verify_gate, verify_all

__all__ = [
    "Check",
    "EvidenceReport",
    "GateResult",
    "HttpSiteOperator",
    "Journal",
    "PreflightReport",
    "SecretUnavailable",
    "SiteFacts",
    "SiteOperator",
    "SiteUnavailable",
    "StagingConfig",
    "StagingConfigError",
    "build_evidence",
    "credential_for",
    "deploy_site",
    "load",
    "load_journal",
    "plan",
    "rollback",
    "run_preflight",
    "verify_all",
    "verify_gate",
    "write_evidence",
]
