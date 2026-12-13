"""The disposable-Site gate for the mutating Agency origin race, as one honest program.

The workflow condition that protected the mutating job answered only one question - "may the job
start?" - with `skipped` for both "nobody requested the test" and "the test was requested but its
disposable-Site confirmation is absent". A requested test that silently reports as skipped is the
dangerous case: the operator asked for the live race, the run looks clean, and nothing ran.

This program separates the two answers before any Agency host is contacted:

- the race was not requested: nothing to guard, exit 0, no job starts;
- the race was requested and the operator selected `CONFIRM_DISPOSABLE_SITE`: the protected job may
  start, exit 0;
- the race was requested and the confirmation is missing, empty or any other value: exit 1 with the
  exact reason, so the dispatch fails at the guard instead of quietly skipping.

The confirmation is an explicit operator selection on the dispatch form. It is never inferred from
a repository variable, a default, or the mere presence of a runner.

Inputs arrive as environment variables because both the guard job and the contract tests execute
this file as a program: AGENCY_ORIGIN_REQUESTED (`1` or `0`) and AGENCY_ORIGIN_CONFIRMATION (the
selected value, possibly empty). Neither carries a secret; the script prints neither Site
identifiers nor credentials.
"""

from __future__ import annotations

import os
import sys

#: The only value that confirms the configured Agency Site is isolated and disposable. The word is
#: the contract between the dispatch form and this guard; a typo is a refusal, not a best-effort
#: match.
CONFIRMATION_VALUE = "CONFIRM_DISPOSABLE_SITE"

REQUESTED_ENV = "AGENCY_ORIGIN_REQUESTED"
CONFIRMATION_ENV = "AGENCY_ORIGIN_CONFIRMATION"

EXIT_AUTHORIZED = 0
EXIT_NOT_REQUESTED = 0
EXIT_REFUSED = 1


def main() -> int:
    requested = os.environ.get(REQUESTED_ENV, "").strip()
    confirmation = os.environ.get(CONFIRMATION_ENV, "")

    if requested not in {"0", "1"}:
        print(
            f"{REQUESTED_ENV} must be exactly '1' or '0'; the workflow must pass the dispatch "
            "input through unmodified",
            file=sys.stderr,
        )
        return EXIT_REFUSED

    if requested == "0":
        print(
            "the Agency origin race was not requested; no Agency Site connection or mutation "
            "will occur"
        )
        return EXIT_NOT_REQUESTED

    if confirmation == CONFIRMATION_VALUE:
        print(
            "the Agency origin race is requested and the disposable-Site confirmation is present; "
            "the protected self-hosted job may start"
        )
        return EXIT_AUTHORIZED

    if not confirmation:
        reason = "the disposable-Site confirmation is missing"
    elif confirmation == "NOT_CONFIRMED":
        reason = "the disposable-Site confirmation is still the 'NOT_CONFIRMED' default"
    else:
        reason = f"the disposable-Site confirmation is {confirmation!r}, not {CONFIRMATION_VALUE!r}"
    print(
        f"the mutating Agency origin race was requested, but {reason}. The dispatch fails here, "
        f"before any Agency host is contacted: select {CONFIRMATION_VALUE} on the dispatch form "
        "only when the configured Agency Site is isolated and disposable. A requested test is "
        "never represented by a skipped or successful job.",
        file=sys.stderr,
    )
    return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
