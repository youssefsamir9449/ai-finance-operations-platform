# Contributing

This repository is a thin integration platform. The most valuable contribution is usually a
decision *not* to build something that Frappe CRM, ERPNext, Euron, Press, Temporal or Docling already
does.

## Ground rules

1. **No capability is reproduced.** If a feature exists in an upstream system, integrate it. If it
   is missing, write the gap down in the relevant `docs/integrations/*.md` before writing code.
2. **No direct database access to an upstream system.** Integrations speak HTTP APIs. A migration
   in this repository never targets another system's schema.
3. **Money is `Decimal`.** No floats, no LLM output in a financial calculation.
4. **Every external write goes through the durable idempotency record.** A create claims a stable
   key with a payload fingerprint before it sends anything, a replay returns the recorded remote
   reference, a different payload under the same key is a conflict, and an ambiguous outcome is
   recorded as uncertain instead of being retried. A pre-read is an adoption step, never the
   guarantee: `finance_platform.domain.idempotency` and `storage/sql_idempotency.py`.
5. **Every claim in a document is either verified or marked unresolved.** Do not describe an
   interface as a working integration.
6. **No secrets, tokens or customer document contents in logs, fixtures or tests.**
7. **No issue or PR numbers in application code.** Reference the decision in `docs/`, not the
   ticket.
8. **Typed contracts at every boundary.** `dataclass`/pydantic models in, models out; no bare dicts
   across module lines.

## Workflow

- Branch from `main`; keep changes small and committed often.
- Run `make check` (format-agnostic: import check + full test suite) before pushing.
- A pull request states what changed, which document it implements, and what remains unverified.

## Adding an integration

1. Add `docs/integrations/<system>.md` with the pinned upstream commit, the endpoints used, the
   authentication mechanism, the error and idempotency behaviour, and the gaps.
2. Add the typed adapter under `src/finance_platform/integrations/<system>/`.
3. Add contract tests under `tests/contracts/` that use `httpx.MockTransport`; they must cover
   timeout, retry, duplicate request, auth failure and partial failure.
4. Register the dependency in `config.py` so `/readyz` reports it.

## Licence hygiene

Do not copy code from GPL-3.0, AGPL-3.0 or MPL-2.0 projects into this repository. Consume them over
their APIs. Any reuse of MIT/Apache-2.0 code needs an entry in `docs/reuse/reuse-decisions.md`
naming the upstream repository, the pinned commit, the file, and the attribution carried in the
source header.
