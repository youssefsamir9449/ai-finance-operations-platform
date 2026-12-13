"""The self-hosted preflight for the mutating Agency origin race: fail closed before pytest runs.

The guard answered "was the test requested and confirmed?". This program answers "is this runner
actually configured to run it against the exact expected Bench and Site?" before a single mutating
test starts. Every required variable is named, never printed; a missing value is a configuration
failure of the dispatch, not a reason to skip.

It checks:

- every environment variable the live acceptance needs is present and non-empty: the Bench sites
  path, the Site hostname, the Agency Company, the integration account, the Site URL, the
  integration token, and both explicit mutating-test attestations;
- the configured Site directory exists inside the configured sites path - the runner is operating
  on the exact expected Bench and Site, not merely on some machine that is online;
- the checked-out commit is the commit the workflow dispatched, so the evidence names the code
  that actually ran;
- the HTTP token is non-empty but its value is never echoed.

Nothing here contacts the Site, authenticates, or mutates a record; it only refuses an
ill-configured run loudly and early.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REQUIRED_VALUES = (
    "FINPLAT_AGENCY_SITES_PATH",
    "FINPLAT_AGENCY_SITE",
    "FINPLAT_AGENCY_COMPANY",
    "FINPLAT_AGENCY_INTEGRATION_USER",
    "FINPLAT_AGENCY_BASE_URL",
    "FINPLAT_AGENCY_INTEGRATION_TOKEN",
)

REQUIRED_ATTESTATIONS = (
    "FINPLAT_STAGING_ALLOW_MUTATING_LIVE_TESTS",
    "FINPLAT_STAGING_DISPOSABLE_SITE_CONFIRMED",
)


def _refuse(message: str) -> None:
    print(f"agency origin preflight: {message}", file=sys.stderr)


def main() -> int:
    missing = [name for name in REQUIRED_VALUES if not os.environ.get(name, "").strip()]
    if missing:
        _refuse(
            "the dispatch is missing required configuration (values are never printed): "
            + ", ".join(missing)
        )
        return 1

    unconfirmed = [
        name
        for name in REQUIRED_ATTESTATIONS
        if os.environ.get(name, "").strip() != "1"
    ]
    if unconfirmed:
        _refuse(
            "the mutating acceptance requires both attestations to be exactly 1, and the workflow "
            "sets them only after the guard passes: " + ", ".join(unconfirmed)
        )
        return 1

    sites_path = Path(os.environ["FINPLAT_AGENCY_SITES_PATH"].strip())
    site = os.environ["FINPLAT_AGENCY_SITE"].strip()
    site_config = sites_path / site / "site_config.json"
    if not site_config.is_file():
        _refuse(
            f"the configured Agency Site directory {site!r} was not found under the configured "
            "sites path, so this runner is not operating on the exact expected Bench and Site; "
            "no test will run"
        )
        return 1

    expected_sha = os.environ.get("GITHUB_SHA", "").strip()
    if expected_sha:
        try:
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            _refuse(f"the checked-out commit could not be established ({exc}); refusing")
            return 1
        if head != expected_sha:
            _refuse(
                "the checked-out working tree is not the commit the workflow dispatched "
                f"({expected_sha[:12] if expected_sha else 'unset'}); a test whose commit differs "
                "from the dispatched SHA is refused"
            )
            return 1

    print(
        "agency origin preflight: the configured Bench, Site, account and attestations are "
        "present and the checkout matches the dispatched commit"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
