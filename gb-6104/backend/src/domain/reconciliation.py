"""Compatibility name for callers importing the reconciliation domain."""

from .receipts import *  # noqa: F401,F403
from .receipts import ReceiptLedger

ReconciliationLedger = ReceiptLedger
ReceiptReconciler = ReceiptLedger
Ledger = ReceiptLedger
