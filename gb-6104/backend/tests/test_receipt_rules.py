from src.domain.receipts import ReceiptLedger, reconcile_receipts


BATCH = {
    "id": 7,
    "review": {"actor": "reviewer", "note": "签核凭据-不变"},
    "result": {"rows": [
        {"航次": "V0", "净差（分）": 0},
        {"航次": "V1", "净差（分）": 6000},
        {"航次": "V2", "净差（分）": 3000},
        {"航次": "H1", "净差（分）": None},
    ]},
}


def ledger():
    return ReceiptLedger([BATCH])


def receipt(no, voyage, amount, typ="payment", **kw):
    return {"receipt_no": no, "batch_id": 7, "voyage": voyage,
            "amount_cents": amount, "type": typ, **kw}


def test_installments_settle_only_when_every_adjustable_voyage_balances():
    subject = ledger()
    assert subject.submit(receipt("P1", "V1", 2000))["status"] == "partial"
    paid = subject.submit(receipt("P2", "V1", 4000))
    assert paid["settled"] is True
    statement = subject.batch_statement("7")
    assert statement["settled"] is False  # V2 still unpaid.
    assert statement["settled_count"] == 2

    subject.submit(receipt("P3", "V2", 3000))
    assert subject.batch_statement("7")["settled"] is True


def test_held_voyage_receipt_is_suspended_and_idempotent():
    subject = ledger()
    first = subject.submit(receipt("H1", "H1", 999))
    assert first["status"] == "held" and first["held"] is True
    before = len(subject.state["entries"])

    retry = subject.submit(receipt("H1", "H1", 999))
    assert retry["status"] == "held"
    assert retry["replayed"] is True and retry["duplicate"] is True
    assert len(subject.state["entries"]) == before

    conflict = subject.submit(receipt("H1", "H1", 1000))
    assert conflict["status"] == "content_conflict"
    assert conflict["http_status"] == 409


def test_early_reversal_is_retained_and_blocks_settlement_until_pair_arrives():
    subject = ledger()
    subject.submit(receipt("OLD", "V1", 6000))
    assert subject.voyage_statement("7", "V1")["settled"] is True

    early = subject.submit(receipt("X", "V1", 2000, "reversal", payment_no="FUTURE"))
    assert early["status"] == "pending_reversal"
    assert early["settled"] is False

    paired = subject.submit(receipt("FUTURE", "V1", 2000))
    assert paired["paired"] is True
    assert paired["paired_receipts"] == ["FUTURE", "X"]
    assert paired["settled"] is True
    assert paired["balance_cents"] == 0


def test_valid_reversal_after_settlement_reopens_without_changing_review():
    subject = ledger()
    subject.submit(receipt("P", "V1", 6000))
    reversal = subject.submit(receipt("C", "V1", 6000, "reversal", payment_no="P"))
    assert reversal["status"] == "reopened"
    assert reversal["reopened"] is True
    assert reversal["settled"] is False
    assert subject.voyage_statement("7", "V1")["balance_cents"] == 6000
    assert BATCH["review"]["note"] == "签核凭据-不变"


def test_unknown_or_unsigned_batches_are_rejected():
    assert ledger().submit(receipt("U", "NOPE", 1))["status"] == "unknown_voyage"
    unsigned = ReceiptLedger([{"id": 8, "signed": False, "result": {"rows": []}}])
    result = unsigned.submit({
        "receipt_no": "U2", "batch_id": 8, "voyage": "X", "amount_cents": 1,
    })
    assert result["status"] == "unsigned_batch"


def test_bulk_helper_and_rebuild_produce_same_balance():
    events = [receipt("A", "V2", 1000), receipt("B", "V2", 2000)]
    output = reconcile_receipts(events, [BATCH])
    assert output["statements"]["7"]["voyages_by_code"]["V2"]["settled"] is True

    rebuilt = ReceiptLedger.rebuild(events, [BATCH])
    assert rebuilt.voyage_statement("7", "V2")["settled"] is True
