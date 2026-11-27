"""Compatibility alias for accounting callers."""

from .receipts import *  # noqa: F401,F403
from .receipts import ReceiptLedger as AccountingLedger

ReceiptBook = AccountingLedger
