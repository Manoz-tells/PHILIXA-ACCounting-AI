"""Add TallyPrime 3.0+ master metadata columns, company GST profile, and fuzzystrmatch."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "i1b8c9d0e1f2"
down_revision = "h0a7b8c9d0e1"
branch_labels = None
depends_on = None


def _ensure_column(inspector, table: str, column: sa.Column) -> None:
    if not inspector.has_table(table):
        return
    existing = {col["name"] for col in inspector.get_columns(table)}
    if column.name not in existing:
        op.add_column(table, column)


def _drop_column_if_exists(inspector, table: str, column_name: str) -> None:
    if not inspector.has_table(table):
        return
    existing = {col["name"] for col in inspector.get_columns(table)}
    if column_name in existing:
        op.drop_column(table, column_name)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    if bind.dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS fuzzystrmatch")

    for col in (
        sa.Column("masters_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_gst_on", sa.Boolean(), nullable=True),
        sa.Column("company_gstin", sa.String(length=32), nullable=True),
        sa.Column("company_state", sa.String(length=100), nullable=True),
        sa.Column("company_country", sa.String(length=100), nullable=True),
        sa.Column("books_from", sa.Date(), nullable=True),
        sa.Column("gst_registrations", sa.JSON(), nullable=True),
    ):
        _ensure_column(inspector, "tally_sync_watermarks", col)

    for col in (
        sa.Column("gst_registration_type", sa.String(length=64), nullable=True),
        sa.Column("group_lineage", sa.Text(), nullable=True),
    ):
        _ensure_column(inspector, "dim_tally_ledgers", col)

    _ensure_column(
        inspector,
        "dim_tally_stock_items",
        sa.Column("hsn_source", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    _drop_column_if_exists(inspector, "dim_tally_stock_items", "hsn_source")
    _drop_column_if_exists(inspector, "dim_tally_ledgers", "group_lineage")
    _drop_column_if_exists(inspector, "dim_tally_ledgers", "gst_registration_type")
    for name in (
        "gst_registrations",
        "books_from",
        "company_country",
        "company_state",
        "company_gstin",
        "is_gst_on",
        "masters_synced_at",
    ):
        _drop_column_if_exists(inspector, "tally_sync_watermarks", name)
