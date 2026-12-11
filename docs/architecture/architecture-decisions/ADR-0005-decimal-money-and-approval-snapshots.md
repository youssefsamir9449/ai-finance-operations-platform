# ADR-0005: Decimal money, deterministic rules, approval bound to a payload hash

- Status: accepted
- Date: 2026-12-11

## Context

Money computed in binary floating point drifts. Money computed by a language model is not
reproducible and cannot be audited. An approval that names a document but not its contents can be
satisfied by a different payload than the one the approver saw.

## Decision

1. All monetary values are `Decimal` with an explicit currency and a per-currency exponent.
   Float input is rejected at the type boundary.
2. Every financial calculation is deterministic code. An agent's output may inform a narrative
   field; it never produces an amount, a tax figure, a total or a posting decision.
3. An approval binds to the canonical JSON of the payload, hashed with SHA-256. The approval record
   stores that hash, the approver, the timestamp and the decision.
4. Before submission, the platform recomputes the payload hash and refuses to submit if it differs
   from the approved hash.

## Consequences

- Changing any material field after approval invalidates the approval; a new approval is required.
- Approval records are immutable and versioned by supersession.
- Tests must assert hash stability across serialization orderings.

## Addendum (2026-12-11): the snapshot is an envelope, and it is consumed once

The decision above stands: the approval's subject is a canonical snapshot, not a document id. Two
things were added to make it an authorization rather than a fingerprint.

The snapshot is now a versioned envelope: tenant (customer, Site, legal entity, Company) and process
(process, workflow instance, doctype, subject) around the financial content, so identical invoice data
in two customers can never share an authorization. And the approval is single-use: it is claimed by one
posting operation through a compare-and-set transition, revalidated inside the submit activity, and
reduced to a pointer when it travels through a Temporal signal. A hash on its own is a comparison, not
a credential.
