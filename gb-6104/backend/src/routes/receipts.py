from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse

from src.config.resources import engine
from src.controllers.access import accounting_writer, identity
from src.domain.receipts import ReceiptLedger
from src.services import receipts as receipt_service

router = APIRouter(tags=["Receipt Reconciliation"])


def _json(status_body):
    status_code, body = status_body
    if status_code >= 400 and isinstance(body, dict):
        body.setdefault("detail", body.get("message") or body.get("reason") or "回单请求未受理")
    return JSONResponse(status_code=status_code, content=body)


def _with_idempotency_header(payload: dict, idempotency_key: str | None, x_key: str | None) -> dict:
    key = (idempotency_key or x_key or "").strip()
    if key and isinstance(payload, dict):
        payload.setdefault("receipt_no", key)
    return payload


IdempotencyHeader = Annotated[str | None, Header(alias="Idempotency-Key")]
XIdempotencyHeader = Annotated[str | None, Header(alias="X-Idempotency-Key")]


@router.post("/receipts")
@router.post("/receipt")
@router.post("/receipts/callback")
@router.post("/accounting/receipts")
def create_receipt(
    payload: dict,
    user=Depends(accounting_writer),
    idempotency_key: IdempotencyHeader = None,
    x_key: XIdempotencyHeader = None,
):
    payload = _with_idempotency_header(payload, idempotency_key, x_key)
    with engine.begin() as db:
        return _json(receipt_service.submit(db, payload, user["username"]))


@router.post("/reconcile/receipts")
def reconcile_alias(payload: dict, user=Depends(accounting_writer)):
    with engine.begin() as db:
        return _json(receipt_service.submit(db, payload, user["username"]))


@router.post("/reconcile")
def reconcile_bulk(payload: dict | list[dict], user=Depends(accounting_writer)):
    """Accept one receipt or a bulk envelope ``{"receipts": [...]}``.

    The persistent endpoint processes sequentially so arrival order and
    idempotency behave exactly like repeated bank callbacks.
    """

    if isinstance(payload, list):
        items = payload
    else:
        items = payload.get("receipts") or payload.get("items") or [payload]
    responses = []
    with engine.begin() as db:
        for item in items:
            status_code, body = receipt_service.submit(db, item, user["username"])
            responses.append({"http_status": status_code, **body})
    return {"accepted": True, "results": responses}


@router.post("/runs/{run_id}/receipts")
@router.post("/runs/{run_id}/receipt")
@router.post("/runs/{run_id}/receipts/callback")
def create_run_receipt(
    run_id: int,
    payload: dict,
    user=Depends(accounting_writer),
    idempotency_key: IdempotencyHeader = None,
    x_key: XIdempotencyHeader = None,
):
    payload = _with_idempotency_header(payload, idempotency_key, x_key)
    with engine.begin() as db:
        return _json(receipt_service.submit(db, payload, user["username"], path_run_id=run_id))


@router.post("/batches/{batch_ref}/receipts")
@router.post("/batches/{batch_ref}/receipt")
@router.post("/batches/{batch_ref}/receipts/submit")
def create_batch_receipt(
    batch_ref: str,
    payload: dict,
    user=Depends(accounting_writer),
    idempotency_key: IdempotencyHeader = None,
    x_key: XIdempotencyHeader = None,
):
    payload = _with_idempotency_header(payload, idempotency_key, x_key)
    payload = dict(payload)
    payload.setdefault("batch_id", batch_ref)
    with engine.begin() as db:
        run_pk = receipt_service._resolve_run_pk(db, batch_ref, None)
        return _json(receipt_service.submit(db, payload, user["username"], path_run_id=run_pk))


@router.post("/receipts/bulk")
@router.post("/receipts/batch")
def create_receipts_bulk(payload: dict | list[dict], user=Depends(accounting_writer)):
    if isinstance(payload, list):
        items = payload
    else:
        items = payload.get("receipts") or payload.get("items") or [payload]
    results = []
    with engine.begin() as db:
        for item in items:
            status_code, body = receipt_service.submit(db, item, user["username"])
            results.append({"http_status": status_code, **body})
    return {"accepted": True, "results": results}


@router.post("/runs/{run_id}/receipts/bulk")
@router.post("/runs/{run_id}/receipts/batch")
def create_run_receipts_bulk(run_id: int, payload: dict | list[dict], user=Depends(accounting_writer)):
    if isinstance(payload, list):
        items = payload
    else:
        items = payload.get("receipts") or payload.get("items") or [payload]
    results = []
    with engine.begin() as db:
        for item in items:
            status_code, body = receipt_service.submit(db, item, user["username"], path_run_id=run_id)
            results.append({"http_status": status_code, **body})
    return {"accepted": True, "run_id": run_id, "results": results}


@router.get("/reconciliation", dependencies=[Depends(identity)])
@router.get("/reconciliations", dependencies=[Depends(identity)])
def all_reconciliations():
    with engine.connect() as db:
        catalog = receipt_service._catalog(db)
        ledger = receipt_service._history_ledger(db, catalog)
        return ledger.snapshot()


@router.get("/receipts", dependencies=[Depends(identity)])
def list_receipts():
    with engine.connect() as db:
        return receipt_service.list_entries(db)


@router.get("/receipts/{receipt_no}", dependencies=[Depends(identity)])
def receipt_detail(receipt_no: str):
    with engine.connect() as db:
        entry = receipt_service.get_by_no(db, receipt_no)
    if entry is None:
        raise HTTPException(404, "回单不存在")
    return entry


@router.get("/runs/{run_id}/receipts", dependencies=[Depends(identity)])
def list_run_receipts(run_id: int):
    with engine.connect() as db:
        return receipt_service.list_entries(db, run_id=run_id)


@router.get("/runs/{run_id}/reconciliation", dependencies=[Depends(identity)])
@router.get("/runs/{run_id}/reconcile", dependencies=[Depends(identity)])
@router.get("/runs/{run_id}/settlement", dependencies=[Depends(identity)])
@router.get("/runs/{run_id}/statement", dependencies=[Depends(identity)])
@router.get("/runs/{run_id}/ledger", dependencies=[Depends(identity)])
@router.get("/runs/{run_id}/accounts", dependencies=[Depends(identity)])
def run_reconciliation(run_id: int):
    with engine.connect() as db:
        return receipt_service.reconciliation_for_run(db, run_id)


@router.post("/runs/{run_id}/reconcile")
@router.post("/runs/{run_id}/settle")
def reconcile_run(
    run_id: int,
    payload: dict,
    user=Depends(accounting_writer),
    idempotency_key: IdempotencyHeader = None,
    x_key: XIdempotencyHeader = None,
):
    payload = _with_idempotency_header(payload, idempotency_key, x_key)
    with engine.begin() as db:
        return _json(receipt_service.submit(db, payload, user["username"], path_run_id=run_id))


@router.post("/batches/{batch_ref}/reconcile")
def reconcile_batch(batch_ref: str, payload: dict, user=Depends(accounting_writer)):
    payload = dict(payload)
    payload.setdefault("batch_id", batch_ref)
    with engine.begin() as db:
        run_pk = receipt_service._resolve_run_pk(db, batch_ref, None)
        return _json(receipt_service.submit(db, payload, user["username"], path_run_id=run_pk))


@router.get("/batches/{batch_ref}/reconciliation", dependencies=[Depends(identity)])
def batch_reconciliation(batch_ref: str):
    with engine.connect() as db:
        return receipt_service.reconciliation_for_batch(db, batch_ref)


@router.get("/batches/{batch_ref}/receipts", dependencies=[Depends(identity)])
def batch_receipts(batch_ref: str):
    with engine.connect() as db:
        run_pk = receipt_service._resolve_run_pk(db, batch_ref, None)
        if run_pk is None:
            raise HTTPException(404, "批次不存在")
        return receipt_service.list_entries(db, run_id=run_pk)


@router.post("/domain/receipts/preview", dependencies=[Depends(identity)])
def preview_domain(payload: dict):
    """Stateless compatibility endpoint for callers that supply signed batches."""

    receipts = payload.get("receipts") if isinstance(payload, dict) else None
    batches = payload.get("signed_batches") or payload.get("batches")
    if receipts is None:
        receipts = [payload]
    ledger = ReceiptLedger(batches)
    results = [ledger.submit(item) for item in receipts]
    return {"results": results, "statements": ledger.snapshot()}
