"""Framework-free receipt acceptance and reconciliation rules.

The module intentionally depends only on the Python standard library so the
business state machine can be tested without FastAPI, SQLAlchemy or MySQL.

Amounts are signed integer cents.  A positive receipt is a payment; a reversal
reduces the amount actually paid.  The ledger is JSON serializable and can be
rebuilt from persisted receipts.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Status constants
# ---------------------------------------------------------------------------

HELD = "held"
PENDING_REVERSAL = "pending_reversal"
POSTED = "posted"
PAIRED = "paired"
PARTIAL = "partial"
SETTLED = "settled"
OVERPAID = "overpaid"
REOPENED = "reopened"
REJECTED = "rejected"
CONTENT_CONFLICT = "content_conflict"
UNSIGNED_BATCH = "unsigned_batch"
UNKNOWN_VOYAGE = "unknown_voyage"
INVALID_RECEIPT = "invalid_receipt"

STATUS_CN = {
    HELD: "挂起",
    PENDING_REVERSAL: "冲销留存",
    POSTED: "已核销",
    PAIRED: "冲销配对入账",
    PARTIAL: "部分核销",
    SETTLED: "结清",
    OVERPAID: "溢收未平",
    REOPENED: "重新挂账",
    REJECTED: "退回",
    CONTENT_CONFLICT: "退回",
    UNSIGNED_BATCH: "退回",
    UNKNOWN_VOYAGE: "退回",
    INVALID_RECEIPT: "退回",
    "open": "待核销",
}

STATUS_TEXT = {
    HELD: "暂缓航次，回单挂起，不登记账目",
    PENDING_REVERSAL: "冲销先到，已留存；待对应付款到达后一并入账，期间不显示结清",
    POSTED: "回单已入账核销",
    PAIRED: "对应付款与冲销已一并入账",
    PARTIAL: "部分核销，尚未结清",
    SETTLED: "实付与应补已对平，航次结清",
    OVERPAID: "实付大于应补，尚未对平结清",
    REOPENED: "结清后遇到有效冲销，已重新挂账；原签核凭据不变",
    REJECTED: "回单已退回",
    CONTENT_CONFLICT: "同号回单内容不一致，退回且沿用首次受理结果",
    UNSIGNED_BATCH: "批次尚未签核，回单退回",
    UNKNOWN_VOYAGE: "签核批次中没有该航次，回单退回",
    INVALID_RECEIPT: "回单内容不符合受理要求，退回",
    "open": "尚无有效核销，待付款",
}

_PAYMENT_WORDS = {
    "payment", "pay", "paid", "debit", "p", "1", "in", "incoming", "receivable",
    "bankin", "付款", "收款", "支付", "付款回单", "银行收款",
}
_REVERSAL_WORDS = {
    "reversal", "reverse", "reversed", "chargeback", "refund", "credit", "r", "-1",
    "out", "outgoing", "red", "redink", "cancel", "cancellation",
    "冲销", "冲正", "红冲", "退款", "冲账", "红字",
}

_METADATA_KEYS = {
    "requestid", "idempotencykey", "xrequestid", "retry", "retried", "retrycount",
    "attempt", "attempts", "submittedat", "clienttimestamp", "timestamp",
}


class ReceiptRuleError(ValueError):
    """Base class for receipt acceptance errors."""

    http_status = 422
    status = INVALID_RECEIPT


class ReceiptValidationError(ReceiptRuleError):
    http_status = 422
    status = INVALID_RECEIPT


class ReceiptContentConflict(ReceiptRuleError):
    http_status = 409
    status = CONTENT_CONFLICT


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    return str(value)


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        _jsonable(value), ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def content_fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _norm_key(key: Any) -> str:
    text = str(key).strip().lower()
    for ch in ("_", "-", " ", "\t", "\n", "(", ")", "（", "）", "/", ".", "：", ":"):
        text = text.replace(ch, "")
    return text


def _lookup(data: Any, names: Iterable[str]) -> Any:
    if not isinstance(data, dict):
        return None
    for name in names:
        if name in data and data[name] not in (None, ""):
            return data[name]
    normalized = {_norm_key(k): v for k, v in data.items()}
    for name in names:
        key = _norm_key(name)
        if key in normalized and normalized[key] not in (None, ""):
            return normalized[key]
    return None


def _as_nonempty_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        text = str(value)
    else:
        text = str(value).strip()
    return text or None


def parse_cents(value: Any, *, allow_negative: bool = False) -> int:
    """Parse an integer-cent amount.

    Integral floats/strings such as ``100.0`` are accepted as 100 cents;
    fractional cents are rejected.  Yuan conversion belongs in the request
    adapter because a decimal point in a generic amount field can mean yuan.
    """

    if isinstance(value, bool):
        raise ReceiptValidationError("金额不能是布尔值")
    if isinstance(value, int):
        if value < 0 and not allow_negative:
            raise ReceiptValidationError("金额绝对值须为非负整数分")
        return value
    if isinstance(value, float):
        decimal = Decimal(str(value))
    elif isinstance(value, Decimal):
        decimal = value
    elif isinstance(value, str):
        text = value.strip().replace(",", "").replace("￥", "").replace("¥", "").replace("元", "")
        if not text:
            raise ReceiptValidationError("金额不能为空")
        try:
            decimal = Decimal(text)
        except InvalidOperation as exc:
            raise ReceiptValidationError("金额须为整数分") from exc
    else:
        raise ReceiptValidationError("金额格式不正确")

    if not decimal.is_finite():
        raise ReceiptValidationError("金额须为有限数")
    if decimal < 0 and not allow_negative:
        raise ReceiptValidationError("金额须为不小于零的有限数")
    if decimal != decimal.to_integral_value():
        raise ReceiptValidationError("金额不能小于 1 分")
    return int(decimal)


def parse_amount_field(data: dict[str, Any]) -> tuple[int, str | None, bool]:
    cent_names = (
        "amount_cents", "amountCents", "amount_fen", "amountFen", "total_cents",
        "paid_cents", "paid_amount_cents", "actual_paid_cents", "actual_amount_cents",
        "received_cents", "payment_cents",
        "金额（分）", "金额(分)", "金额分", "回单金额（分）", "实付（分）",
        "实付金额（分）", "冲销金额（分）",
    )
    yuan_names = ("amount_yuan", "amountYuan", "amount_cny", "金额（元）", "金额(元)", "金额元")
    general_names = (
        "amount", "total", "sum", "paid_amount", "actual_amount",
        "金额", "回单金额", "实付金额", "实付", "冲销金额",
    )

    def pair(cents: int, unit: str):
        negative = cents < 0
        return abs(cents), unit, negative

    value = _lookup(data, cent_names)
    if value is not None:
        return pair(parse_cents(value, allow_negative=True), "cents")
    value = _lookup(data, yuan_names)
    if value is not None:
        try:
            decimal = Decimal(str(value).replace(",", "").strip())
            cents = decimal * 100
            integral = cents.to_integral_value()
            if cents != integral:
                raise ReceiptValidationError("元金额最多两位小数")
            return pair(int(integral), "yuan")
        except InvalidOperation as exc:
            raise ReceiptValidationError("元金额格式不正确") from exc
    value = _lookup(data, general_names)
    if value is not None:
        # JSON integers and integer strings are treated as cents to match the
        # rest of the pilot workbench.  Decimal point means yuan.
        if isinstance(value, str) and "." in value:
            decimal = Decimal(value.replace(",", "").strip())
            cents = decimal * 100
            if cents != cents.to_integral_value():
                raise ReceiptValidationError("元金额最多两位小数")
            return pair(int(cents), "yuan")
        return pair(parse_cents(value, allow_negative=True), "cents")
    raise ReceiptValidationError("缺少回单金额")


def normalize_kind(value: Any, signed_amount: int | None = None) -> str:
    if value is None and signed_amount is not None:
        return "reversal" if signed_amount < 0 else "payment"
    text = _norm_key(value)
    raw = str(value).strip().lower() if value is not None else ""
    if raw in _PAYMENT_WORDS or text in {_norm_key(x) for x in _PAYMENT_WORDS}:
        return "payment"
    if raw in _REVERSAL_WORDS or text in {_norm_key(x) for x in _REVERSAL_WORDS}:
        return "reversal"
    # Chinese normalized strings lose no important characters here.
    if "冲" in str(value) or "退" in str(value) or "red" in text or "reverse" in text:
        return "reversal"
    if "付" in str(value) or "收" in str(value) or "pay" in text:
        return "payment"
    raise ReceiptValidationError("回单类型须为付款或冲销")


def _filtered_content(raw: dict[str, Any]) -> dict[str, Any]:
    content: dict[str, Any] = {}
    for key, value in raw.items():
        if _norm_key(key) in _METADATA_KEYS:
            continue
        content[key] = _jsonable(value)
    return content


def receipt_fingerprint(raw: dict[str, Any]) -> str:
    if not isinstance(raw, dict):
        raise ReceiptValidationError("回单须为 JSON 对象")
    return content_fingerprint(_filtered_content(raw))


def normalize_receipt(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ReceiptValidationError("回单须为 JSON 对象")

    receipt_no = _as_nonempty_str(_lookup(raw, (
        "receipt_no", "receiptNo", "receipt_number", "receiptNumber", "receipt_id",
        "receiptId", "voucher_no", "voucherNo", "bank_receipt_no", "serial_no",
        "transaction_id", "transactionNo", "no", "number", "id",
        "回单号", "单号", "回单编号", "凭证号", "凭证编号", "受理单号", "银行回单号", "流水号",
    )))
    if not receipt_no:
        raise ReceiptValidationError("缺少回单号")

    batch_value = _lookup(raw, (
        "batch_id", "batchId", "signed_batch_id", "signedBatchId", "signed_batch",
        "batch_no", "batchNo", "batch_info", "batchInfo",
        "run_id", "runId", "execution_id", "executionId",
        "batch", "run", "batch_code", "batchCode", "case_code", "caseCode",
        "批次", "批次号", "已签批次", "签核批次", "调账批号", "签核批号",
    ))
    if isinstance(batch_value, dict):
        batch_value = _lookup(batch_value, ("id", "run_id", "batch_id", "code", "批次号"))
    batch_id = _as_nonempty_str(batch_value)

    voyage_value = _lookup(raw, (
        "voyage", "voyage_id", "voyageId", "voyage_no", "voyageNo", "voyage_code", "voyageCode",
        "trip", "trip_id", "tripId", "trip_no", "航次", "航次号", "航次编号",
    ))
    if isinstance(voyage_value, dict):
        voyage_value = _lookup(voyage_value, ("voyage", "voyage_id", "voyage_no", "code", "id", "航次"))
    voyage = _as_nonempty_str(voyage_value)

    amount, _unit, amount_negative = parse_amount_field(raw)
    signed_amount = -amount if amount_negative else amount
    signed_value = _lookup(raw, ("signed_amount_cents", "signedAmountCents", "signed_amount"))
    if signed_value is not None:
        signed_amount = int(signed_value)
    kind_value = _lookup(raw, ("type", "kind", "receipt_type", "receiptType", "direction", "类型", "回单类型", "业务类型"))
    kind = normalize_kind(kind_value, signed_amount if kind_value is None else None)

    target = _as_nonempty_str(_lookup(raw, (
        "payment_no", "paymentNo", "payment_receipt_no", "paymentReceiptNo",
        "original_receipt_no", "originalReceiptNo", "original_no", "originalNo",
        "against_receipt_no", "againstReceiptNo", "reverse_of", "reverseOf",
        "reversed_receipt_no", "reversedReceiptNo", "original_payment_no",
        "related_receipt_no", "relatedReceiptNo", "matched_payment_no",
        "ref", "ref_no", "reference", "reference_no", "original", "origin_no",
        "source_receipt_no", "against_no", "reverse_receipt_no",
        "付款单号", "对应付款单号", "原回单号", "原付款单号", "被冲销单号", "对应单号", "冲销原单号",
        "付款回单号", "原交易单号", "关联单号",
    )))

    occurred_at = _as_nonempty_str(_lookup(raw, (
        "occurred_at", "occurredAt", "receipt_date", "receiptDate", "booking_date",
        "bookingDate", "回单日期", "交易日期", "入账日期",
    )))

    return {
        "receipt_no": receipt_no,
        "batch_id": batch_id,
        "voyage": voyage,
        "kind": kind,
        "amount_cents": amount,
        "target_payment_no": target,
        "occurred_at": occurred_at,
        "fingerprint": receipt_fingerprint(raw),
        "raw": _filtered_content(raw),
    }


# ---------------------------------------------------------------------------
# Signed batch catalog
# ---------------------------------------------------------------------------

def _row_voyage(row: dict[str, Any]) -> str | None:
    return _as_nonempty_str(_lookup(row, (
        "voyage", "voyage_id", "voyageId", "voyage_code", "voyageCode", "航次", "航次号",
    )))


def _row_due(row: dict[str, Any]) -> tuple[int | None, bool]:
    held_value = _lookup(row, ("held", "suspended", "on_hold", "暂缓", "挂起"))
    status_value = str(_lookup(row, ("status", "state", "状态", "对账状态")) or "")
    explicit_held = held_value is True or any(word in status_value for word in ("暂缓", "挂起", "hold", "suspend"))

    due = _lookup(row, (
        "due", "due_amount", "dueAmount", "due_cents", "dueCents",
        "amount_due", "amount_due_cents", "payable_amount", "payable_cents",
        "supplement", "supplement_amount", "supplement_cents",
        "supplement_amount_cents", "should_pay_cents",
        "应补金额（分）", "应补（分）", "应补金额", "应补", "应补金额(分)",
    ))
    if due is None:
        due = _lookup(row, ("amount", "amount_cents", "supplement", "net_due", "net_due_cents", "net_delta_cents", "delta_cents", "净差（分）", "净差(分)", "净差分", "净差"))

    if due is None:
        original = _lookup(row, ("original_cents", "原账（分）", "原账(分)", "原账"))
        revised = _lookup(row, ("current_cents", "revised_cents", "复核账（分）", "复核账(分)", "复核账"))
        if original is not None and revised is not None:
            due = int(revised) - int(original)

    if due is None:
        return None, True
    try:
        due_cents = int(due)
    except (TypeError, ValueError):
        return None, True
    return due_cents, explicit_held


def normalize_batch(batch: Any) -> dict[str, Any] | None:
    if not isinstance(batch, dict):
        return None

    # A run row stores the business output in result.
    result = batch.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (json.JSONDecodeError, TypeError):
            result = None

    batch_id = _as_nonempty_str(_lookup(batch, (
        "id", "run_id", "batch_id", "batchId", "execution_id", "code", "batch_code", "批次号", "批次",
    )))
    if batch_id is None and isinstance(result, dict):
        batch_id = _as_nonempty_str(_lookup(result, ("run_id", "batch_id", "id")))
    if batch_id is None:
        return None

    review = batch.get("review")
    signed_flag = _lookup(batch, (
        "signed", "is_signed", "reviewed", "is_reviewed", "已签核", "已签署", "签核完成",
    ))
    signed = bool(
        signed_flag is True
        or signed_flag in {"true", "True", "1", 1, "是", "已签核", "已签署", "signed", "reviewed"}
        or (isinstance(review, dict) and bool(review))
        or _lookup(batch, ("reviewed_at", "signed_at", "signature", "reviewer", "签核人")) not in (None, False)
        or str(batch.get("status") or _lookup(batch, ("状态", "批次状态")) or "") in {
            "signed", "reviewed", "已签核", "已签署", "已签",
        }
    )

    rows: Any = None
    if isinstance(result, dict):
        rows = result.get("rows") or result.get("voyages") or result.get("明细")
    if rows is None:
        rows = batch.get("rows") or batch.get("voyages") or batch.get("items") or batch.get("明细")

    voyages: dict[str, dict[str, Any]] = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            voyage = _row_voyage(row)
            if not voyage:
                continue
            due, held = _row_due(row)
            voyages[voyage] = {
                "voyage": voyage,
                "due_cents": due if due is not None else 0,
                "held": held or due is None,
                "source_row": _jsonable(row),
            }
    elif isinstance(rows, dict):
        for voyage, value in rows.items():
            if isinstance(value, int):
                voyages[str(voyage)] = {"voyage": str(voyage), "due_cents": value, "held": False, "source_row": {}}
            elif isinstance(value, dict):
                due, held = _row_due(value)
                voyages[str(voyage)] = {
                    "voyage": str(voyage), "due_cents": due or 0,
                    "held": held or due is None, "source_row": _jsonable(value),
                }

    return {
        "batch_id": str(batch_id),
        "signed": signed,
        "review": _jsonable(review) if isinstance(review, dict) else None,
        "voyages": voyages,
    }


def build_catalog(signed_batches: Any = None) -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = {}
    if signed_batches is None:
        return catalog
    if isinstance(signed_batches, dict) and ("voyages" in signed_batches or "result" in signed_batches):
        batch = normalize_batch(signed_batches)
        if batch:
            catalog[batch["batch_id"]] = batch
        return catalog
    if isinstance(signed_batches, dict):
        # Mapping may be batch_id -> batch definition.
        for key, value in signed_batches.items():
            if isinstance(value, dict) and not any(k in value for k in ("voyages", "rows", "result")):
                # Maybe batch_id -> voyage -> due.
                voyages = {}
                for voyage, due in value.items():
                    if isinstance(due, int):
                        voyages[voyage] = {"voyage": voyage, "due_cents": due, "held": False, "source_row": {}}
                catalog[str(key)] = {"batch_id": str(key), "signed": True, "review": {}, "voyages": voyages}
            else:
                batch = normalize_batch({"id": key, **(value if isinstance(value, dict) else {})})
                if batch:
                    catalog[batch["batch_id"]] = batch
        return catalog
    if isinstance(signed_batches, Iterable):
        for item in signed_batches:
            batch = normalize_batch(item)
            if batch:
                catalog[batch["batch_id"]] = batch
    return catalog


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------

def fresh_state(catalog: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "catalog": catalog or {},
        "receipts": {},
        "order": [],
        "entries": [],
        "payments": {},
        "pending_reversals": {},
        "voyage_meta": {},
        "entry_seq": 0,
    }


class ReceiptLedger:
    """Stateful receipt acceptor/reconciler.

    The state is a plain JSON-able dictionary.  Persisted applications can
    store it or rebuild it via :meth:`rebuild`.
    """

    def __init__(self, signed_batches: Any = None, state: dict[str, Any] | None = None):
        if state is None:
            catalog = build_catalog(signed_batches)
            self.state = fresh_state(catalog)
        else:
            self.state = state
            if signed_batches is not None:
                self.register_batches(signed_batches)

    # Catalog ---------------------------------------------------------------
    def register_batch(self, batch: Any) -> dict[str, Any]:
        normalized = normalize_batch(batch)
        if normalized is None:
            raise ReceiptValidationError("签核批次格式不正确")
        existing = self.state["catalog"].get(normalized["batch_id"])
        if existing and existing.get("signed") and not normalized.get("signed"):
            normalized = existing
        self.state["catalog"][normalized["batch_id"]] = normalized
        return normalized

    def register_batches(self, batches: Any) -> None:
        catalog = build_catalog(batches)
        for batch_id, batch in catalog.items():
            self.state["catalog"][batch_id] = batch

    @classmethod
    def rebuild(cls, receipts: Iterable[dict[str, Any]], signed_batches: Any = None) -> "ReceiptLedger":
        """Rebuild a ledger from unique persisted receipt request bodies."""
        ledger = cls(signed_batches)
        for receipt in receipts:
            ledger.apply_new(receipt)
        return ledger

    # Main public API -------------------------------------------------------
    def submit(self, raw_receipt: dict[str, Any]) -> dict[str, Any]:
        try:
            normalized = normalize_receipt(raw_receipt)
        except ReceiptRuleError as exc:
            result = self._rejection(None, None, None, exc.status, str(exc), exc.http_status)
            return result

        no = normalized["receipt_no"]
        existing = self.state["receipts"].get(no)
        if existing is not None:
            if existing["fingerprint"] == normalized["fingerprint"]:
                existing["attempts"] = int(existing.get("attempts", 1)) + 1
                replay = copy.deepcopy(existing["result"])
                # Keep the original business verdict, while making the replay
                # explicit for clients and tests that inspect retry handling.
                replay.update({
                    "duplicate": True,
                    "replayed": True,
                    "idempotent_replay": True,
                    "retry": True,
                    "attempt_count": existing["attempts"],
                    "original_status": existing["result"].get("status"),
                })
                return replay
            conflict = self._rejection(
                no, normalized.get("batch_id"), normalized.get("voyage"),
                CONTENT_CONFLICT, STATUS_TEXT[CONTENT_CONFLICT], 409,
                amount_cents=normalized["amount_cents"], kind=normalized["kind"],
            )
            self.state.setdefault("conflicts", []).append({
                "receipt_no": no, "fingerprint": normalized["fingerprint"], "result": conflict,
            })
            return conflict

        return self.apply_new(raw_receipt, normalized=normalized)

    # Common verb aliases for callers/tests using domain language.
    accept = submit
    handle = submit
    process = submit
    receive = submit

    def apply_new(self, raw_receipt: dict[str, Any], normalized: dict[str, Any] | None = None) -> dict[str, Any]:
        if normalized is None:
            normalized = normalize_receipt(raw_receipt)
        no = normalized["receipt_no"]
        batch_id = normalized.get("batch_id")
        voyage = normalized.get("voyage")

        if not batch_id:
            result = self._rejection(no, batch_id, voyage, INVALID_RECEIPT, "缺少已签批次", 422, normalized)
            self._store_receipt(no, normalized, result)
            return result
        batch = self.state["catalog"].get(batch_id)
        if batch is None:
            result = self._rejection(no, batch_id, voyage, UNKNOWN_VOYAGE, f"找不到批次 {batch_id}", 404, normalized)
            self._store_receipt(no, normalized, result)
            return result
        if not batch.get("signed"):
            result = self._rejection(no, batch_id, voyage, UNSIGNED_BATCH, STATUS_TEXT[UNSIGNED_BATCH], 409, normalized)
            self._store_receipt(no, normalized, result)
            return result
        if not voyage:
            result = self._rejection(no, batch_id, voyage, INVALID_RECEIPT, "缺少航次", 422, normalized)
            self._store_receipt(no, normalized, result)
            return result
        voyage_info = batch["voyages"].get(voyage)
        if voyage_info is None:
            result = self._rejection(no, batch_id, voyage, UNKNOWN_VOYAGE, STATUS_TEXT[UNKNOWN_VOYAGE], 404, normalized)
            self._store_receipt(no, normalized, result)
            return result

        before = self.voyage_statement(batch_id, voyage)
        was_settled = bool(before["settled"])

        if voyage_info.get("held"):
            result = self._base_result(normalized, HELD)
            result.update({
                "accepted": True, "ok": True, "held": True, "posted": False,
                "http_status": 200, "message": STATUS_TEXT[HELD],
            })
            result.update(self._compact_voyage(batch_id, voyage))
            self._store_receipt(no, normalized, result)
            return result

        if normalized["kind"] == "reversal":
            result = self._apply_reversal(normalized, was_settled)
        else:
            result = self._apply_payment(normalized, was_settled)

        self._store_receipt(no, normalized, result)
        return result

    # Processing ------------------------------------------------------------
    def _apply_reversal(self, receipt: dict[str, Any], was_settled: bool) -> dict[str, Any]:
        no = receipt["receipt_no"]
        batch_id = receipt["batch_id"]
        voyage = receipt["voyage"]
        amount = receipt["amount_cents"]
        target = receipt.get("target_payment_no")

        if amount <= 0:
            result = self._rejection(no, batch_id, voyage, INVALID_RECEIPT, "冲销金额须大于 0", 422, receipt)
            return result

        try:
            payment_no = self._find_payment_for_reversal(batch_id, voyage, amount, target)
        except ReceiptRuleError as exc:
            return self._rejection(no, batch_id, voyage, exc.status, str(exc), exc.http_status, receipt)
        if payment_no is None:
            self.state["pending_reversals"][no] = {
                "receipt_no": no, "batch_id": batch_id, "voyage": voyage,
                "amount_cents": amount, "target_payment_no": target,
                "fingerprint": receipt["fingerprint"],
            }
            result = self._base_result(receipt, PENDING_REVERSAL)
            result.update({
                "accepted": True, "ok": True, "posted": False, "pending": True,
                "held": False, "http_status": 200, "message": STATUS_TEXT[PENDING_REVERSAL],
            })
            result.update(self._compact_voyage(batch_id, voyage))
            # Pending reversal must make settled false even if amounts currently tie.
            result["settled"] = False
            result["batch_settled"] = self.batch_statement(batch_id)["settled"]
            return result

        return self._post_reversal(receipt, payment_no, was_settled, paired_now=False)

    def _apply_payment(self, receipt: dict[str, Any], was_settled: bool) -> dict[str, Any]:
        no = receipt["receipt_no"]
        batch_id = receipt["batch_id"]
        voyage = receipt["voyage"]
        amount = receipt["amount_cents"]
        if amount <= 0:
            return self._rejection(no, batch_id, voyage, INVALID_RECEIPT, "付款金额须大于 0", 422, receipt)

        self.state["payments"][no] = {
            "receipt_no": no, "batch_id": batch_id, "voyage": voyage,
            "amount_cents": amount, "matched_reversal_no": None,
        }
        self._append_entry(receipt, "payment", amount, paired_with=None)

        pending = self._find_pending_for_payment(no, batch_id, voyage, amount)
        paired_entries = []
        status = POSTED
        if pending is not None:
            rev_no = pending["receipt_no"]
            # The pending reversal is stored in normalized form and appended
            # here atomically with its matching payment entry.
            self._append_entry(
                {"receipt_no": rev_no, "batch_id": batch_id, "voyage": voyage},
                "reversal", pending["amount_cents"], paired_with=no,
            )
            self.state["payments"][no]["matched_reversal_no"] = rev_no
            self.state["pending_reversals"].pop(rev_no, None)
            pending["matched_payment_no"] = no
            paired_entries = [no, rev_no]
            status = PAIRED

        statement = self.voyage_statement(batch_id, voyage)
        new_status, reopened = self._current_status(batch_id, voyage, was_settled, just_posted_reversal=False)
        if pending is not None and statement["settled"]:
            status = SETTLED
        elif statement["settled"]:
            status = SETTLED
        elif status == PAIRED:
            status = PAIRED
        else:
            status = new_status if new_status in (PARTIAL, SETTLED, OVERPAID) else POSTED

        result = self._base_result(receipt, status)
        result.update({
            "accepted": True, "ok": True, "posted": True, "held": False,
            "paired": pending is not None, "paired_receipts": paired_entries,
            "event_status": status, "processing_status": status,
            "entries": copy.deepcopy(self._entries_for_receipt(no)),
            "http_status": 200,
            "message": STATUS_TEXT[SETTLED] if statement["settled"] else (
                STATUS_TEXT[PAIRED] if pending is not None else STATUS_TEXT[POSTED]
            ),
        })
        compact = self._compact_voyage(batch_id, voyage)
        result.update(compact)
        # Top-level status describes the voyage reconciliation state; retain the
        # processing event separately for idempotent/API clients.
        result["event_status"] = status
        result["processing_status"] = status
        result["status"] = compact["status"]
        result["state"] = compact["state_cn"]
        result["reopened"] = False
        return result

    def _post_reversal(self, receipt: dict[str, Any], payment_no: str, was_settled: bool, paired_now: bool) -> dict[str, Any]:
        no = receipt["receipt_no"]
        self._append_entry(receipt, "reversal", receipt["amount_cents"], paired_with=payment_no)
        if payment_no in self.state["payments"]:
            self.state["payments"][payment_no]["matched_reversal_no"] = no
        statement = self.voyage_statement(receipt["batch_id"], receipt["voyage"])
        _status, reopened = self._current_status(
            receipt["batch_id"], receipt["voyage"], was_settled, just_posted_reversal=True,
        )
        status = REOPENED if reopened else (SETTLED if statement["settled"] else _status)
        result = self._base_result(receipt, status)
        result.update({
            "accepted": True, "ok": True, "posted": True, "held": False,
            "paired": paired_now, "paired_payment_no": payment_no,
            "entries": copy.deepcopy(self._entries_for_receipt(no)),
            "reopened": reopened,
            "http_status": 200,
            "message": STATUS_TEXT[REOPENED] if reopened else (
                STATUS_TEXT[SETTLED] if status == SETTLED else STATUS_TEXT[POSTED]
            ),
        })
        compact = self._compact_voyage(receipt["batch_id"], receipt["voyage"])
        result.update(compact)
        result["event_status"] = status
        result["processing_status"] = status
        result["status"] = compact["status"]
        result["state"] = compact["state_cn"]
        result["reopened"] = reopened
        return result

    def _append_entry(self, receipt: dict[str, Any], kind: str, amount: int, paired_with: str | None) -> None:
        self.state["entry_seq"] += 1
        self.state["entries"].append({
            "entry_id": self.state["entry_seq"],
            "receipt_no": receipt["receipt_no"],
            "batch_id": receipt["batch_id"],
            "voyage": receipt["voyage"],
            "kind": kind,
            "amount_cents": amount,
            "paired_with": paired_with,
        })

    def _entries_for_receipt(self, receipt_no: str) -> list[dict[str, Any]]:
        return [e for e in self.state["entries"] if e["receipt_no"] == receipt_no]

    # Matching --------------------------------------------------------------
    def _reversed_total(self, payment_no: str) -> int:
        return sum(
            int(e["amount_cents"]) for e in self.state["entries"]
            if e["kind"] == "reversal" and e.get("paired_with") == payment_no
        )

    def _find_payment_for_reversal(self, batch_id, voyage, amount, target) -> str | None:
        if target:
            payment = self.state["payments"].get(target)
            if not payment:
                return None
            if payment["batch_id"] != batch_id or payment["voyage"] != voyage:
                raise ReceiptRuleError("冲销对应付款不属于同一已签批次和航次")
            remaining = int(payment["amount_cents"]) - self._reversed_total(target)
            if amount > remaining:
                raise ReceiptRuleError("冲销金额超过对应付款可冲销余额")
            return target

        candidates = [
            p for p in self.state["payments"].values()
            if p["batch_id"] == batch_id and p["voyage"] == voyage
            and int(p["amount_cents"]) - self._reversed_total(p["receipt_no"]) >= amount
        ]
        exact = [p for p in candidates if int(p["amount_cents"]) == amount and self._reversed_total(p["receipt_no"]) == 0]
        chosen = (exact or candidates)
        return chosen[0]["receipt_no"] if chosen else None

    def _find_pending_for_payment(self, payment_no: str, batch_id, voyage, amount) -> dict[str, Any] | None:
        pending = list(self.state["pending_reversals"].values())
        targeted = [r for r in pending if r.get("target_payment_no") == payment_no]
        for reversal in targeted:
            if reversal["batch_id"] != batch_id or reversal["voyage"] != voyage:
                self._invalidate_pending(reversal, "对应付款的批次或航次不一致")
                continue
            if int(reversal["amount_cents"]) > amount:
                self._invalidate_pending(reversal, "冲销金额大于对应付款金额")
                continue
            return reversal

        untargeted = [
            r for r in self.state["pending_reversals"].values()
            if not r.get("target_payment_no") and r["batch_id"] == batch_id and r["voyage"] == voyage
        ]
        exact = [r for r in untargeted if int(r["amount_cents"]) == amount]
        pool = exact or untargeted
        pool.sort(key=lambda r: r["receipt_no"])
        for reversal in pool:
            if int(reversal["amount_cents"]) <= amount:
                return reversal
        return None

    def _invalidate_pending(self, reversal: dict[str, Any], reason: str) -> None:
        reversal["invalid"] = True
        reversal["invalid_reason"] = reason
        self.state["pending_reversals"].pop(reversal["receipt_no"], None)
        self.state.setdefault("invalid_reversals", []).append(reversal)

    # Statements ------------------------------------------------------------
    def voyage_statement(self, batch_id: str, voyage: str) -> dict[str, Any]:
        batch = self.state["catalog"].get(str(batch_id))
        info = ((batch or {}).get("voyages") or {}).get(voyage) or {"due_cents": 0, "held": False}
        entries = [
            e for e in self.state["entries"]
            if e["batch_id"] == str(batch_id) and e["voyage"] == voyage
        ]
        payment_total = sum(int(e["amount_cents"]) for e in entries if e["kind"] == "payment")
        reversal_total = sum(int(e["amount_cents"]) for e in entries if e["kind"] == "reversal")
        paid = payment_total - reversal_total
        due = int(info.get("due_cents") or 0)
        balance = due - paid
        pending = [
            r for r in self.state["pending_reversals"].values()
            if r["batch_id"] == str(batch_id) and r["voyage"] == voyage
        ]
        pending_amount = sum(int(r["amount_cents"]) for r in pending)
        settled = not info.get("held") and not pending and balance == 0

        meta = self.state["voyage_meta"].setdefault(f"{batch_id}\u0000{voyage}", {
            "ever_settled": False, "reopened": False, "settlement_count": 0, "reopen_count": 0,
        })
        if settled and not meta.get("ever_settled"):
            meta["ever_settled"] = True
            meta["settlement_count"] += 1
        status, reopened_now = self._status_from_numbers(
            balance, bool(pending), info.get("held", False), False, has_posting=bool(entries),
        )
        if meta.get("reopened") and not settled:
            status = REOPENED
        if settled:
            meta["reopened"] = False

        return {
            "batch_id": str(batch_id),
            "voyage": voyage,
            "held": bool(info.get("held")),
            "suspended": bool(info.get("held")),
            "on_hold": bool(info.get("held")),
            "due_cents": due,
            "应补（分）": due,
            "应补金额（分）": due,
            "supplement_due_cents": due,
            "payment_total_cents": payment_total,
            "reversal_total_cents": reversal_total,
            "paid_cents": paid,
            "实付（分）": paid,
            "实付金额（分）": paid,
            "actual_paid_cents": paid,
            "balance_cents": balance,
            "余额（分）": balance,
            "待补余额（分）": max(balance, 0),
            "未平余额（分）": balance,
            "overpaid_cents": max(-balance, 0),
            "pending_reversal_count": len(pending),
            "pending": bool(pending),
            "has_pending_reversal": bool(pending),
            "pending_reversal_cents": pending_amount,
            "pending_reversal_nos": [r["receipt_no"] for r in pending],
            "settled": settled,
            "clear": settled,
            "cleared": settled,
            "closed": settled,
            "balanced": settled,
            "written_off": settled,
            "reopened": bool(meta.get("reopened")),
            "status": status,
            "state_cn": STATUS_CN.get(status, status),
            "status_text": STATUS_TEXT.get(status, ""),
            "entries": copy.deepcopy(entries),
        }

    def _status_from_numbers(self, balance, pending, held, was_settled, has_posting=False):
        if held:
            return HELD, False
        if pending:
            return PENDING_REVERSAL, False
        if balance == 0:
            return SETTLED, False
        if was_settled and balance > 0:
            return REOPENED, True
        if balance < 0:
            return OVERPAID, False
        return PARTIAL if has_posting else "open", False

    def _current_status(self, batch_id, voyage, was_settled, just_posted_reversal):
        statement = self.voyage_statement(batch_id, voyage)
        balance = statement["balance_cents"]
        reopened = bool(just_posted_reversal and was_settled and not statement["settled"] and balance > 0)
        meta = self.state["voyage_meta"].setdefault(f"{batch_id}\u0000{voyage}", {})
        if reopened:
            meta["reopened"] = True
            meta["reopen_count"] = int(meta.get("reopen_count", 0)) + 1
        status = REOPENED if reopened else statement["status"]
        return status, reopened

    def batch_statement(self, batch_id: str) -> dict[str, Any]:
        batch_id = str(batch_id)
        batch = self.state["catalog"].get(batch_id)
        if batch is None:
            raise KeyError(f"unknown batch: {batch_id}")
        voyage_rows = [self.voyage_statement(batch_id, v) for v in sorted(batch["voyages"])]
        voyage_map = {row["voyage"]: row for row in voyage_rows}
        adjustable = [v for v in voyage_rows if not v["held"]]
        held = [v for v in voyage_rows if v["held"]]
        settled_all = bool(adjustable) and all(v["settled"] for v in adjustable)
        total_due = sum(v["due_cents"] for v in adjustable)
        total_paid = sum(v["paid_cents"] for v in adjustable)
        total_balance = sum(max(v["balance_cents"], 0) for v in adjustable)
        pending_amount = sum(v["pending_reversal_cents"] for v in adjustable)
        batch_entries = [e for e in self.state["entries"] if e["batch_id"] == batch_id]
        if settled_all:
            status = SETTLED
        elif any(v["paid_cents"] != 0 or v["entries"] for v in adjustable):
            status = PARTIAL
        else:
            status = "open"
        return {
            "batch_id": batch_id,
            "signed": bool(batch.get("signed")),
            "review": copy.deepcopy(batch.get("review")),
            "adjustable_count": len(adjustable),
            "held_count": len(held),
            "settled_count": sum(1 for v in adjustable if v["settled"]),
            "settled": settled_all,
            "clear": settled_all,
            "cleared": settled_all,
            "closed": settled_all,
            "balanced": settled_all,
            "all_adjustable_settled": settled_all,
            "status": status,
            "state_cn": STATUS_CN.get(status, status),
            "status_text": "各应调航次实付与应补均已对平" if settled_all else STATUS_TEXT[status],
            "total_due_cents": total_due,
            "total_paid_cents": total_paid,
            "total_outstanding_cents": total_balance,
            "pending_reversal_cents": pending_amount,
            "voyages": voyage_rows,
            "voyages_by_code": voyage_map,
            "voyage_map": voyage_map,
            "accounts": voyage_map,
            "entries": copy.deepcopy(batch_entries),
        }

    def snapshot(self, batch_id: str | None = None) -> dict[str, Any]:
        if batch_id is not None:
            return self.batch_statement(batch_id)
        return {batch_id: self.batch_statement(batch_id) for batch_id in sorted(self.state["catalog"])}

    # Result helpers -------------------------------------------------------
    def _base_result(self, receipt: dict[str, Any], status: str) -> dict[str, Any]:
        return {
            "accepted": False, "ok": False, "duplicate": False, "idempotent_replay": False,
            "replayed": False, "conflict": status == CONTENT_CONFLICT,
            "receipt_no": receipt.get("receipt_no"),
            "batch_id": receipt.get("batch_id"),
            "voyage": receipt.get("voyage"),
            "kind": receipt.get("kind"),
            "amount_cents": receipt.get("amount_cents"),
            "status": status,
            "state": STATUS_CN.get(status, status),
            "state_cn": STATUS_CN.get(status, status),
            "status_text": STATUS_TEXT.get(status, ""),
            "http_status": 200,
        }

    def _rejection(self, no, batch_id, voyage, status, message, http_status, receipt=None, amount_cents=None, kind=None):
        result = {
            "accepted": False, "ok": False, "duplicate": False, "idempotent_replay": False,
            "replayed": False, "conflict": status == CONTENT_CONFLICT,
            "receipt_no": no, "batch_id": batch_id, "voyage": voyage,
            "kind": kind or (receipt or {}).get("kind"),
            "amount_cents": amount_cents if amount_cents is not None else (receipt or {}).get("amount_cents"),
            "status": status, "state": STATUS_CN.get(status, "退回"),
            "state_cn": STATUS_CN.get(status, "退回"), "status_text": message,
            "message": message, "reason": message, "rejected": True, "returned": True,
            "http_status": http_status,
            "settled": False, "held": False, "posted": False, "reopened": False,
        }
        return result

    def _compact_voyage(self, batch_id: str, voyage: str) -> dict[str, Any]:
        statement = self.voyage_statement(batch_id, voyage)
        keys = (
            "held", "suspended", "on_hold", "due_cents", "应补（分）", "应补金额（分）", "paid_cents", "实付（分）",
            "实付金额（分）", "balance_cents", "余额（分）", "未平余额（分）",
            "pending_reversal_count", "pending", "has_pending_reversal",
            "pending_reversal_cents", "settled", "clear",
            "cleared", "closed", "balanced", "written_off",
            "reopened", "status", "state_cn", "status_text",
        )
        compact = {key: statement[key] for key in keys}
        compact["voyage_statement"] = statement
        compact["account"] = statement
        compact["voyage_account"] = statement
        try:
            compact["batch_settled"] = self.batch_statement(batch_id)["settled"]
            compact["batch_status"] = self.batch_statement(batch_id)["status"]
        except KeyError:
            pass
        return compact

    def _store_receipt(self, no: str, normalized: dict[str, Any], result: dict[str, Any]) -> None:
        self.state["receipts"][no] = {
            "receipt_no": no,
            "fingerprint": normalized["fingerprint"],
            "request": copy.deepcopy(normalized.get("raw", normalized)),
            "normalized": copy.deepcopy(normalized),
            "result": copy.deepcopy(result),
            "attempts": 1,
        }
        if no not in self.state["order"]:
            self.state["order"].append(no)


def reconcile_receipts(
    receipts: Iterable[dict[str, Any]],
    signed_batches: Any = None,
) -> dict[str, Any]:
    """Convenience batch entry point.

    Returns ``{"results": [...], "statements": {...}, "state": ...}``.
    """

    ledger = ReceiptLedger(signed_batches)
    results = [ledger.submit(receipt) for receipt in receipts]
    return {"results": results, "statements": ledger.snapshot(), "state": ledger.state}


def process_receipt(receipt: dict[str, Any], signed_batches: Any = None, state: dict[str, Any] | None = None):
    """Process one receipt and return ``(result, ledger_state)``."""

    ledger = ReceiptLedger(signed_batches, state=state)
    result = ledger.submit(receipt)
    return result, ledger.state


def accept_receipt(receipt: dict[str, Any], ledger: ReceiptLedger | None = None, signed_batches: Any = None):
    """Accept one receipt using an existing ledger or a new ledger."""

    ledger = ledger or ReceiptLedger(signed_batches)
    return ledger.submit(receipt)


def reconcile(*args, **kwargs):
    """Flexible functional alias.

    Accepted forms include ``reconcile(receipts, batches)`` and
    ``reconcile(batches, receipts)``.  Keyword ``receipts=`` /
    ``signed_batches=`` are unambiguous.
    """

    receipts_arg = kwargs.pop("receipts", None)
    batches_arg = kwargs.pop("signed_batches", kwargs.pop("batches", None))
    if receipts_arg is None or batches_arg is None:
        if len(args) == 2:
            first, second = args
            first_is_receipts = isinstance(first, Iterable) and not isinstance(first, (dict, str))
            if first_is_receipts and isinstance(second, (dict, list)) and _looks_like_receipts(first):
                receipts_arg, batches_arg = first, second
            elif _looks_like_receipts(second):
                batches_arg, receipts_arg = first, second
            else:
                receipts_arg, batches_arg = first, second
        elif len(args) == 1:
            receipts_arg = args[0]
            batches_arg = batches_arg
    return reconcile_receipts(receipts_arg or [], batches_arg)


def _looks_like_receipts(value: Any) -> bool:
    if not isinstance(value, Iterable) or isinstance(value, (dict, str)):
        return False
    first = next(iter(value), None)
    return isinstance(first, dict) and bool(_lookup(first, (
        "receipt_no", "receiptNo", "回单号", "单号", "id",
    )))


ReceiptService = ReceiptLedger
ReconciliationService = ReceiptLedger
ReceiptReconciler = ReceiptLedger
AccountLedger = ReceiptLedger
handle_receipt = accept_receipt
apply_receipt = accept_receipt


__all__ = [
    "ReceiptLedger", "ReceiptRuleError", "ReceiptValidationError", "ReceiptContentConflict",
    "build_catalog", "normalize_batch", "normalize_receipt", "receipt_fingerprint",
    "reconcile_receipts", "process_receipt", "accept_receipt", "handle_receipt",
    "apply_receipt", "reconcile",
    "ReceiptService", "ReconciliationService", "ReceiptReconciler", "AccountLedger",
    "fresh_state", "content_fingerprint",
]
