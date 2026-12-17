"""Normalized PostgreSQL warehouse models for incremental Tally AlterID sync and RLS analytics."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TallySyncWatermark(Base):
    __tablename__ = "tally_sync_watermarks"

    company_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
        primary_key=True,
    )
    organization_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    last_master_alter_id: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    last_voucher_alter_id: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    masters_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_gst_on: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    company_gstin: Mapped[str | None] = mapped_column(String(32), nullable=True)
    company_state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    company_country: Mapped[str | None] = mapped_column(String(100), nullable=True)
    books_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    gst_registrations: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="idle", server_default="idle", nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class DimTallyLedger(Base):
    __tablename__ = "dim_tally_ledgers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_read_companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[str] = mapped_column(String(250), nullable=False)
    master_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    group_lineage: Mapped[str | None] = mapped_column(Text, nullable=True)
    gstin: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gst_registration_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    closing_balance: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )
    is_supplier: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    is_customer: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("company_id", "guid", name="uq_dim_tally_ledgers_company_guid"),
        Index("ix_dim_tally_ledgers_tenant", "organization_id", "company_id", "is_deleted"),
    )


class DimTallyStockItem(Base):
    __tablename__ = "dim_tally_stock_items"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_read_companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[str] = mapped_column(String(250), nullable=False)
    master_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    base_unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    hsn_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    hsn_source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closing_qty: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), server_default="0", nullable=False)
    closing_value: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("company_id", "guid", name="uq_dim_tally_stock_items_company_guid"),
        Index("ix_dim_tally_stock_items_tenant", "organization_id", "company_id", "is_deleted"),
    )


class FactTallyVoucher(Base):
    __tablename__ = "fact_tally_vouchers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_read_companies.id", ondelete="CASCADE"), nullable=False
    )
    guid: Mapped[str] = mapped_column(String(250), nullable=False)
    master_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    alter_id: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    voucher_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reference_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    voucher_type: Mapped[str] = mapped_column(String(100), nullable=False)
    party_ledger_guid: Mapped[str | None] = mapped_column(String(250), nullable=True)
    party_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )
    is_cancelled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    is_optional: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    narration: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("company_id", "guid", name="uq_fact_tally_vouchers_company_guid"),
        Index("ix_fact_tally_vouchers_type_date", "organization_id", "company_id", "voucher_type", "voucher_date"),
        Index("ix_fact_tally_vouchers_alter", "organization_id", "company_id", "alter_id"),
    )


class FactTallyVoucherInventory(Base):
    __tablename__ = "fact_tally_voucher_inventory"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_read_companies.id", ondelete="CASCADE"), nullable=False
    )
    voucher_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("fact_tally_vouchers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    voucher_type: Mapped[str] = mapped_column(String(100), nullable=False)
    party_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    item_guid: Mapped[str | None] = mapped_column(String(250), nullable=True)
    item_name: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rate: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), server_default="0", nullable=False)
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)

    __table_args__ = (
        Index("ix_fact_tally_vinv_type_date", "organization_id", "company_id", "voucher_type", "voucher_date"),
        Index("ix_fact_tally_vinv_party_date", "organization_id", "company_id", "party_name", "voucher_date"),
        Index("ix_fact_tally_vinv_item_date", "organization_id", "company_id", "item_name", "voucher_date"),
    )


class FactTallyVoucherLedger(Base):
    __tablename__ = "fact_tally_voucher_ledgers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        String, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("tally_read_companies.id", ondelete="CASCADE"), nullable=False
    )
    voucher_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("fact_tally_vouchers.id", ondelete="CASCADE"), index=True, nullable=False
    )
    voucher_date: Mapped[date] = mapped_column(Date, nullable=False)
    ledger_guid: Mapped[str | None] = mapped_column(String(250), nullable=True)
    ledger_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ledger_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    is_deemed_positive: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    bill_ref_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bill_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    __table_args__ = (
        Index("ix_fact_tally_vled_name_date", "organization_id", "company_id", "ledger_name", "voucher_date"),
        Index("ix_fact_tally_vled_bill_ref", "organization_id", "company_id", "bill_ref_name"),
    )
