"""Contention check for a durable approval store: N claims, one winner, no lost record.

This is the runnable part of the C10 evidence that does not need a Site. Point it at the deployment's
own approval database and it starts several claim attempts at once, then reports what the store did:

    python -m finance_platform.storage.approval_contention --db /var/lib/finplat/approvals.sqlite3

What it proves is a property of the store: concurrent claims of one approval have exactly one winner,
the approval ends in `posting_claimed`, and every losing attempt was refused rather than silently
succeeding. What it does **not** prove is anything about the Site or the approval surface: C10 needs a
real staging Site, a real durable backend and a real approval recorded through the production path, and
this command is one line of that evidence rather than the gate.

It creates its own approval and leaves it behind with a recognisable id, so a run is auditable. It
refuses to run against a store it cannot open, and it never reports a pass it did not observe.
"""

from __future__ import annotations

import argparse
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Sequence

from finance_platform.domain.approvals import (
    ApprovalStatus,
    ApprovalStore,
    ConcurrentModification,
    PostingClaim,
)
from finance_platform.storage.sql_approvals import SqlApprovalStore


@dataclass(frozen=True)
class ContentionResult:
    approval_id: str
    attempts: int
    winners: tuple[str, ...]
    refused: tuple[str, ...]
    final_status: str

    @property
    def single_winner(self) -> bool:
        return len(self.winners) == 1 and len(self.refused) == self.attempts - 1


def run(store: ApprovalStore, state, *, attempts: int = 8) -> ContentionResult:  # type: ignore[no-untyped-def]
    """Claim one approved approval from `attempts` threads at once, and report what happened."""
    if attempts < 2:
        raise ValueError("a contention check needs at least two attempts")
    barrier = threading.Barrier(attempts)
    winners: list[str] = []
    refused: list[str] = []
    lock = threading.Lock()

    def claim(index: int) -> None:
        barrier.wait()
        label = f"attempt-{index}"
        try:
            store.compare_and_set(
                state.approval_id,
                expected_version=state.version,
                expected=frozenset({ApprovalStatus.APPROVED}),
                new_status=ApprovalStatus.POSTING_CLAIMED,
                changes={
                    "claim": PostingClaim(
                        operation_id=f"c10:{label}",
                        document_ref="C10-DOC",
                        claimed_by=label,
                        claimed_at=datetime.now(tz=timezone.utc),
                    )
                },
            )
            with lock:
                winners.append(label)
        except ConcurrentModification:
            with lock:
                refused.append(label)

    threads = [threading.Thread(target=claim, args=(index,)) for index in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    final = store.get(state.approval_id)
    return ContentionResult(
        approval_id=state.approval_id,
        attempts=attempts,
        winners=tuple(sorted(winners)),
        refused=tuple(sorted(refused)),
        final_status=final.status.value if final is not None else "missing",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="finance_platform.storage.approval_contention")
    parser.add_argument("--db", required=True, help="the deployment's approval database")
    parser.add_argument("--attempts", type=int, default=8)
    parser.add_argument("--approval-id", default="")
    args = parser.parse_args(argv)
    store = SqlApprovalStore(args.db)
    result = run(store, _seed(store, args.approval_id), attempts=args.attempts)
    print(f"approval: {result.approval_id}")
    print(f"attempts: {result.attempts}")
    print(f"winners: {', '.join(result.winners) or 'none'}")
    print(f"refused: {', '.join(result.refused) or 'none'}")
    print(f"final status: {result.final_status}")
    print("single winner:", "yes" if result.single_winner else "NO")
    return 0 if result.single_winner else 1


def _seed(store: ApprovalStore, approval_id: str):  # type: ignore[no-untyped-def]
    """An approved approval for the check to contend over. Created through the store, not by SQL."""
    from finance_platform.domain.approvals import ApprovalRequest, ApprovalState
    from finance_platform.domain.canonical import ApprovalIdentity, build_snapshot, snapshot_hash
    from finance_platform.domain.ids import utcnow

    financial = {
        "doctype": "Purchase Invoice",
        "header": {"company": "Contention Check", "supplier": "SUP-0", "bill_no": "C10"},
        "items": [{"expense_account": "Expenses", "amount": "1.00"}],
        "taxes": [],
        "totals": {"net_total": "1.00", "tax_total": "0.00", "grand_total": "1.00"},
    }
    identity = ApprovalIdentity(
        customer_id="c10-check",
        site="c10-check",
        legal_entity="C10",
        company="Contention Check",
        process_id="c10-check",
        workflow_id="c10-check",
        doctype="Purchase Invoice",
        subject_ref="SUP-0:C10",
    )
    snapshot = build_snapshot(identity, financial)
    now = utcnow()
    request = ApprovalRequest(
        approval_id=approval_id or f"c10-contention-{int(now.timestamp())}",
        identity=identity,
        payload_hash=snapshot_hash(snapshot),
        snapshot=snapshot,
        canonical_version="1",
        amount="1.00",
        requested_by="c10-check",
        required_role=None,
        policy={},
        created_at=now,
        expires_at=now + timedelta(minutes=5),
    )
    return store.create(ApprovalState(request=request, status=ApprovalStatus.APPROVED))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
