import pytest

from finance_platform.domain.evidence import EvidenceChainBroken, EvidenceLog


def make_log():
    return EvidenceLog(customer_id="cust-a", process_id="proc-1", correlation_id="fin-1")


def test_chain_links_and_verifies():
    log = make_log()
    first = log.append("received", source_system="storage", source_ref="sha", payload_hash="a" * 64)
    second = log.append("extracted", source_system="docling", source_ref="sha", payload_hash="b" * 64)
    assert second.previous_hash == first.record_hash
    assert second.sequence == 2
    assert log.verify() is True
    assert log.root_hash == second.record_hash


def test_tampering_is_detected():
    log = make_log()
    log.append("received", source_system="storage", source_ref="sha", payload_hash="a" * 64)
    log.append("extracted", source_system="docling", source_ref="sha", payload_hash="b" * 64)

    tampered = log.records[1]
    object.__setattr__(tampered, "source_ref", "different")
    with pytest.raises(EvidenceChainBroken):
        log.verify()
