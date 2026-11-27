from sqlalchemy import JSON, BigInteger, Column, ForeignKey, Integer, String, Table

from .base import metadata


receipts = Table(
    "receipts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("receipt_no", String(64), unique=True, nullable=False, index=True),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=True, index=True),
    Column("batch_key", String(64), nullable=True, index=True),
    Column("voyage", String(64), nullable=True, index=True),
    Column("kind", String(16), nullable=True),
    Column("status", String(32), nullable=False, index=True),
    Column("fingerprint", String(64), nullable=False),
    Column("request", JSON(none_as_null=True), nullable=False),
    Column("result", JSON(none_as_null=True), nullable=False),
    Column("actor", String(48), nullable=False),
    Column("attempts", Integer, nullable=False, default=1),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
)
