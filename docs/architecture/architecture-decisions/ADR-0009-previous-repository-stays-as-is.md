# ADR-0009: The previous repository stays private, unlicensed and untouched

- Status: accepted
- Date: 2026-12-11

## Context

`youssefsamir9449/ai-finance-operations-company` is the earlier attempt at building a complete
finance operations application. It is the owner's own work, it has no LICENSE file, and it is now a
historical implementation and code-reuse reference for the new platform.

## Decision

1. **It stays private, unchanged, with no LICENSE file added.** Nothing is moved out of it, nothing
   in it is renamed, deleted or repurposed.
2. **No code was copied from it into the new platform.** Its tests were read as specifications and
   their invariants re-expressed in `tests/security/` and `domain/approvals.py`.
3. **Its missing licence does not block this project.** The owner owns the code; nobody else is
   granted anything, which is the correct default for a private repository.
4. **If it is ever published or offered for reuse, the licence is decided then**, after reviewing
   its contributions and third-party components. A licence is not added now just to close a note in
   a report.

## Consequences

- The new repository contains no code of uncertain provenance.
- The old repository remains a reference that only the owner can read.
- Anyone asking to reuse it later gets a real licensing decision, not a default.
