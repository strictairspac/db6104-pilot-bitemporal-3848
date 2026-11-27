from time import time
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.domain.receipts import ReceiptLedger, normalize_receipt, receipt_fingerprint
from src.models.cases import cases
from src.models.receipts import receipts
from src.models.reviews import reviews
from src.models.runs import runs
from . import audit, runs as run_service


def _now() -> int:
    return int(time())


def _run_select():
    return (
        select(
            runs,
            reviews.c.actor.label("review_actor"),
            reviews.c.note.label("review_note"),
            reviews.c.created_at.label("review_created_at"),
            cases.c.code.label("case_code"),
        )
        .select_from(runs)
        .outerjoin(reviews, reviews.c.run_id == runs.c.id)
        .join(cases, cases.c.id == runs.c.case_id)
    )


def _row_to_batch(row) -> dict[str, Any]:
    data = dict(row)
    review = None
    if data.get("review_actor"):
        review = {
            "actor": data.pop("review_actor", None),
            "note": data.pop("review_note", None),
            "created_at": data.pop("review_created_at", None),
        }
    else:
        data.pop("review_actor", None)
        data.pop("review_note", None)
        data.pop("review_created_at", None)
    data["review"] = review
    data["case_code"] = data.get("case_code")
    return data


def load_run_row(db, run_id: int):
    return db.execute(_run_select().where(runs.c.id == run_id)).mappings().first()


def _catalog(db, scoped_run_id: int | None = None):
    """Build signed-batch catalog, including business case-code aliases."""

    catalog: dict[str, dict[str, Any]] = {}
    rows = db.execute(_run_select().order_by(runs.c.id.desc()).limit(500)).mappings().all()
    for row in rows:
        raw = _row_to_batch(row)
        ledger = ReceiptLedger([raw])
        batch = ledger.state["catalog"].get(str(raw["id"]))
        if not batch:
            continue
        catalog[batch["batch_id"]] = batch
        code = raw.get("case_code")
        if code and batch.get("signed"):
            # Rows arrive newest-first. Keep the newest signed run under the
            # business fixture code, while every run id remains addressable.
            catalog.setdefault(str(code), {**batch, "batch_id": str(code)})
            catalog.setdefault(f"case:{code}", {**batch, "batch_id": f"case:{code}"})
    return catalog


def _resolve_run_pk(db, batch_ref: Any, path_run_id: int | None) -> int | None:
    if path_run_id is not None:
        return path_run_id
    if batch_ref is None:
        return None
    text = str(batch_ref)
    if text.isdigit():
        row = db.execute(select(runs.c.id).where(runs.c.id == int(text))).first()
        return int(row[0]) if row else None
    row = db.execute(
        select(runs.c.id).join(cases, cases.c.id == runs.c.case_id)
        .join(reviews, reviews.c.run_id == runs.c.id)
        .where(cases.c.code == text).order_by(runs.c.id.desc()).limit(1)
    ).first()
    return int(row[0]) if row else None


def _lock_receipt_by_no(db, receipt_no: str):
    statement = select(receipts).where(receipts.c.receipt_no == receipt_no)
    if db.dialect.name in {"mysql", "postgresql"}:
        statement = statement.with_for_update()
    return db.execute(statement).mappings().first()


def _lock_run(db, run_pk: int | None) -> None:
    if run_pk is None or db.dialect.name not in {"mysql", "postgresql"}:
        return
    db.execute(select(runs.c.id).where(runs.c.id == run_pk).with_for_update()).first()


def _history_ledger(db, catalog, run_id: int | None = None) -> ReceiptLedger:
    statement = select(receipts.c.request).order_by(receipts.c.id.asc())
    if run_id is not None:
        statement = statement.where(receipts.c.run_id == run_id)
    history = [dict(row)["request"] for row in db.execute(statement).mappings().all()]
    return ReceiptLedger.rebuild(history, catalog)


def submit(db, payload: dict[str, Any], actor: str, path_run_id: int | None = None):
    if not isinstance(payload, dict):
        raise HTTPException(422, "回单内容须为 JSON 对象")

    incoming = dict(payload)
    if path_run_id is not None:
        incoming["run_id"] = path_run_id
        incoming["batch_id"] = path_run_id

    # Extract the idempotency key even if other fields are invalid.
    run_pk = path_run_id
    try:
        normalized = normalize_receipt(incoming)
        receipt_no = normalized["receipt_no"]
        fingerprint = normalized["fingerprint"]
        run_pk = _resolve_run_pk(db, normalized.get("batch_id"), path_run_id)
    except Exception:
        receipt_no = None
        fingerprint = receipt_fingerprint(incoming)

    _lock_run(db, run_pk)
    if receipt_no:
        existing = _lock_receipt_by_no(db, receipt_no)
        if existing is not None:
            existing = dict(existing)
            if existing["fingerprint"] == fingerprint:
                db.execute(receipts.update().where(receipts.c.id == existing["id"]).values(
                    attempts=int(existing.get("attempts") or 1) + 1, updated_at=_now(),
                ))
                result = dict(existing["result"])
                result.update({
                    "duplicate": True, "replayed": True, "idempotent_replay": True,
                    "retry": True, "attempt_count": int(existing.get("attempts") or 1),
                    "original_status": existing["result"].get("status"),
                })
                return int(result.get("http_status") or 200), result
            conflict = {
                "accepted": False, "ok": False, "duplicate": False, "replayed": False,
                "conflict": True, "receipt_no": receipt_no,
                "status": "content_conflict", "state": "退回", "state_cn": "退回",
                "status_text": "同号回单内容不一致，退回且沿用首次受理结果",
                "message": "同号回单内容不一致，退回", "reason": "同号回单内容不一致，退回",
                "http_status": 409, "settled": False,
            }
            audit.record(db, "receipt_conflict", actor, "receipt", existing["id"])
            return 409, conflict

    catalog = _catalog(db, path_run_id)
    ledger = _history_ledger(db, catalog, path_run_id)
    result = ledger.submit(incoming)
    status_code = int(result.get("http_status") or 200)

    if not result.get("receipt_no"):
        return status_code, result

    normalized = normalize_receipt(incoming)
    timestamp = _now()
    values = dict(
        receipt_no=normalized["receipt_no"],
        run_id=run_pk,
        batch_key=str(normalized.get("batch_id")) if normalized.get("batch_id") is not None else None,
        voyage=normalized.get("voyage"),
        kind=normalized.get("kind"),
        status=str(result.get("status") or "unknown"),
        fingerprint=normalized["fingerprint"],
        request=incoming,
        result=result,
        actor=actor,
        attempts=1,
        created_at=timestamp,
        updated_at=timestamp,
    )
    try:
        with db.begin_nested():
            change = db.execute(receipts.insert().values(**values))
            receipt_pk = change.inserted_primary_key[0]
            audit.record(db, "receipt", actor, "receipt", receipt_pk)
    except IntegrityError:
        # A concurrent retry won the unique receipt_no insert. Re-read and
        # replay its original acceptance result or report content conflict.
        winner = _lock_receipt_by_no(db, normalized["receipt_no"])
        if winner is None:
            raise
        winner = dict(winner)
        if winner["fingerprint"] == normalized["fingerprint"]:
            result = dict(winner["result"])
            result.update({"duplicate": True, "replayed": True, "idempotent_replay": True, "retry": True})
            return int(result.get("http_status") or 200), result
        conflict = {
            "accepted": False, "ok": False, "conflict": True,
            "receipt_no": normalized["receipt_no"], "status": "content_conflict",
            "state": "退回", "state_cn": "退回",
            "status_text": "同号回单内容不一致，退回且沿用首次受理结果",
            "message": "同号回单内容不一致，退回", "reason": "同号回单内容不一致，退回",
            "detail": "同号回单内容不一致，退回", "http_status": 409, "settled": False,
        }
        return 409, conflict

    result.update({"id": receipt_pk, "receipt_id": receipt_pk, "record_id": receipt_pk})
    db.execute(receipts.update().where(receipts.c.id == receipt_pk).values(
        result=result, updated_at=_now(),
    ))
    return status_code, result


def list_entries(db, run_id: int | None = None, batch_key: str | None = None, limit: int = 100):
    statement = select(receipts).order_by(receipts.c.id.desc()).limit(min(max(limit, 1), 500))
    if run_id is not None:
        statement = statement.where(receipts.c.run_id == run_id)
    if batch_key is not None:
        statement = statement.where(receipts.c.batch_key == str(batch_key))
    rows = [dict(row) for row in db.execute(statement).mappings().all()]
    for row in rows:
        row["response"] = row.get("result")
    return rows


def get_by_no(db, receipt_no: str):
    row = db.execute(select(receipts).where(receipts.c.receipt_no == receipt_no)).mappings().first()
    if row is None:
        return None
    entry = dict(row)
    entry["response"] = entry.get("result")
    return entry


def reconciliation_for_run(db, run_id: int):
    run_service.get(db, run_id)
    catalog = _catalog(db, run_id)
    ledger = _history_ledger(db, catalog, run_id)
    return ledger.batch_statement(str(run_id))


def reconciliation_for_batch(db, batch_ref: str):
    run_pk = _resolve_run_pk(db, batch_ref, None)
    if run_pk is None:
        raise HTTPException(404, "已签批次不存在")
    catalog = _catalog(db, run_pk)
    # The statement may be keyed by the supplied case-code alias.
    ledger = _history_ledger(db, catalog, run_pk)
    key = str(batch_ref)
    if key not in ledger.state["catalog"]:
        key = str(run_pk)
    statement = ledger.batch_statement(key)
    statement["resolved_run_id"] = run_pk
    return statement
