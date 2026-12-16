"""Add normalized Tally warehouse tables, pg_trgm indexes, and FORCE RLS."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "h0a7b8c9d0e1"
down_revision = "g9z6a7b8c9d0"
branch_labels = None
depends_on = None

WAREHOUSE_TABLES = (
    "tally_sync_watermarks",
    "dim_tally_ledgers",
    "dim_tally_stock_items",
    "fact_tally_vouchers",
    "fact_tally_voucher_inventory",
    "fact_tally_voucher_ledgers",
)


def _ensure_index(inspector, table: str, index_name: str, columns: list[str]) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table)}
    if index_name not in existing:
        op.create_index(index_name, table, columns)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)

    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    if not inspector.has_table("tally_sync_watermarks"):
        op.create_table(
            "tally_sync_watermarks",
            sa.Column(
                "company_id",
                sa.String(length=32),
                sa.ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "organization_id",
                sa.String(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("last_master_alter_id", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("last_voucher_alter_id", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("last_reconciled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(length=24), server_default="idle", nullable=False),
            sa.Column("error", sa.Text(), nullable=True),
        )
    _ensure_index(inspector, "tally_sync_watermarks", "ix_tally_sync_watermarks_organization_id", ["organization_id"])

    if not inspector.has_table("dim_tally_ledgers"):
        op.create_table(
            "dim_tally_ledgers",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column(
                "organization_id",
                sa.String(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "company_id",
                sa.String(length=32),
                sa.ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("guid", sa.String(length=250), nullable=False),
            sa.Column("master_id", sa.BigInteger(), nullable=True),
            sa.Column("alter_id", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("parent_group", sa.String(length=255), nullable=True),
            sa.Column("gstin", sa.String(length=32), nullable=True),
            sa.Column("state", sa.String(length=100), nullable=True),
            sa.Column("closing_balance", sa.Numeric(18, 2), server_default="0", nullable=False),
            sa.Column("is_supplier", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("is_customer", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("is_deleted", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.UniqueConstraint("company_id", "guid", name="uq_dim_tally_ledgers_company_guid"),
        )
    _ensure_index(inspector, "dim_tally_ledgers", "ix_dim_tally_ledgers_tenant", ["organization_id", "company_id", "is_deleted"])

    if not inspector.has_table("dim_tally_stock_items"):
        op.create_table(
            "dim_tally_stock_items",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column(
                "organization_id",
                sa.String(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "company_id",
                sa.String(length=32),
                sa.ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("guid", sa.String(length=250), nullable=False),
            sa.Column("master_id", sa.BigInteger(), nullable=True),
            sa.Column("alter_id", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("parent_group", sa.String(length=255), nullable=True),
            sa.Column("base_unit", sa.String(length=64), nullable=True),
            sa.Column("hsn_code", sa.String(length=32), nullable=True),
            sa.Column("gst_rate", sa.Numeric(5, 2), nullable=True),
            sa.Column("closing_qty", sa.Numeric(18, 4), server_default="0", nullable=False),
            sa.Column("closing_value", sa.Numeric(18, 2), server_default="0", nullable=False),
            sa.Column("is_deleted", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.UniqueConstraint("company_id", "guid", name="uq_dim_tally_stock_items_company_guid"),
        )
    _ensure_index(
        inspector, "dim_tally_stock_items", "ix_dim_tally_stock_items_tenant", ["organization_id", "company_id", "is_deleted"]
    )

    if not inspector.has_table("fact_tally_vouchers"):
        op.create_table(
            "fact_tally_vouchers",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column(
                "organization_id",
                sa.String(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "company_id",
                sa.String(length=32),
                sa.ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("guid", sa.String(length=250), nullable=False),
            sa.Column("master_id", sa.BigInteger(), nullable=True),
            sa.Column("alter_id", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("voucher_number", sa.String(length=128), nullable=True),
            sa.Column("reference_no", sa.String(length=128), nullable=True),
            sa.Column("voucher_date", sa.Date(), nullable=False),
            sa.Column("voucher_type", sa.String(length=100), nullable=False),
            sa.Column("party_ledger_guid", sa.String(length=250), nullable=True),
            sa.Column("party_name", sa.String(length=255), nullable=True),
            sa.Column("total_amount", sa.Numeric(18, 2), server_default="0", nullable=False),
            sa.Column("is_cancelled", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("is_optional", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("is_deleted", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("narration", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
            sa.UniqueConstraint("company_id", "guid", name="uq_fact_tally_vouchers_company_guid"),
        )
    _ensure_index(
        inspector,
        "fact_tally_vouchers",
        "ix_fact_tally_vouchers_type_date",
        ["organization_id", "company_id", "voucher_type", "voucher_date"],
    )
    _ensure_index(
        inspector, "fact_tally_vouchers", "ix_fact_tally_vouchers_alter", ["organization_id", "company_id", "alter_id"]
    )

    if not inspector.has_table("fact_tally_voucher_inventory"):
        op.create_table(
            "fact_tally_voucher_inventory",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column(
                "organization_id",
                sa.String(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "company_id",
                sa.String(length=32),
                sa.ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "voucher_id",
                sa.String(length=32),
                sa.ForeignKey("fact_tally_vouchers.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("voucher_date", sa.Date(), nullable=False),
            sa.Column("voucher_type", sa.String(length=100), nullable=False),
            sa.Column("party_name", sa.String(length=255), nullable=True),
            sa.Column("item_guid", sa.String(length=250), nullable=True),
            sa.Column("item_name", sa.String(length=255), nullable=False),
            sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
            sa.Column("unit", sa.String(length=64), nullable=True),
            sa.Column("rate", sa.Numeric(18, 4), server_default="0", nullable=False),
            sa.Column("discount_amount", sa.Numeric(18, 2), server_default="0", nullable=False),
            sa.Column("amount", sa.Numeric(18, 2), nullable=False),
            sa.Column("gst_rate", sa.Numeric(5, 2), nullable=True),
        )
    _ensure_index(inspector, "fact_tally_voucher_inventory", "ix_fact_tally_voucher_inventory_voucher_id", ["voucher_id"])
    _ensure_index(
        inspector,
        "fact_tally_voucher_inventory",
        "ix_fact_tally_vinv_type_date",
        ["organization_id", "company_id", "voucher_type", "voucher_date"],
    )
    _ensure_index(
        inspector,
        "fact_tally_voucher_inventory",
        "ix_fact_tally_vinv_party_date",
        ["organization_id", "company_id", "party_name", "voucher_date"],
    )
    _ensure_index(
        inspector,
        "fact_tally_voucher_inventory",
        "ix_fact_tally_vinv_item_date",
        ["organization_id", "company_id", "item_name", "voucher_date"],
    )

    if not inspector.has_table("fact_tally_voucher_ledgers"):
        op.create_table(
            "fact_tally_voucher_ledgers",
            sa.Column("id", sa.String(length=32), primary_key=True),
            sa.Column(
                "organization_id",
                sa.String(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "company_id",
                sa.String(length=32),
                sa.ForeignKey("tally_read_companies.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "voucher_id",
                sa.String(length=32),
                sa.ForeignKey("fact_tally_vouchers.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("voucher_date", sa.Date(), nullable=False),
            sa.Column("ledger_guid", sa.String(length=250), nullable=True),
            sa.Column("ledger_name", sa.String(length=255), nullable=False),
            sa.Column("ledger_group", sa.String(length=255), nullable=True),
            sa.Column("amount", sa.Numeric(18, 2), nullable=False),
            sa.Column("is_deemed_positive", sa.Boolean(), server_default="false", nullable=False),
            sa.Column("bill_ref_name", sa.String(length=255), nullable=True),
            sa.Column("bill_type", sa.String(length=64), nullable=True),
            sa.Column("due_date", sa.Date(), nullable=True),
        )
    _ensure_index(inspector, "fact_tally_voucher_ledgers", "ix_fact_tally_voucher_ledgers_voucher_id", ["voucher_id"])
    _ensure_index(
        inspector,
        "fact_tally_voucher_ledgers",
        "ix_fact_tally_vled_name_date",
        ["organization_id", "company_id", "ledger_name", "voucher_date"],
    )
    _ensure_index(
        inspector,
        "fact_tally_voucher_ledgers",
        "ix_fact_tally_vled_bill_ref",
        ["organization_id", "company_id", "bill_ref_name"],
    )

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_dim_tally_ledgers_name_trgm "
        "ON dim_tally_ledgers USING gin (lower(name) gin_trgm_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_dim_tally_stock_items_name_trgm "
        "ON dim_tally_stock_items USING gin (lower(name) gin_trgm_ops)"
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'philixa_analytics_ro') THEN
                CREATE ROLE philixa_analytics_ro NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
            END IF;
        END
        $$;
        """
    )
    op.execute("GRANT USAGE ON SCHEMA public TO philixa_analytics_ro")

    for table in WAREHOUSE_TABLES:
        op.execute(f"REVOKE ALL ON TABLE {table} FROM philixa_analytics_ro")
        op.execute(f"GRANT SELECT ON TABLE {table} TO philixa_analytics_ro")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS p_{table}_tenant_isolation ON {table}")
        op.execute(
            f"CREATE POLICY p_{table}_tenant_isolation ON {table} "
            f"FOR SELECT TO philixa_analytics_ro "
            f"USING (organization_id = NULLIF(current_setting('app.org_id', true), '') "
            f"AND company_id = NULLIF(current_setting('app.company_id', true), ''))"
        )


def downgrade() -> None:
    for table in WAREHOUSE_TABLES:
        op.execute(f"DROP POLICY IF EXISTS p_{table}_tenant_isolation ON {table}")
        op.execute(f"REVOKE ALL ON TABLE {table} FROM philixa_analytics_ro")

    op.execute("DROP INDEX IF EXISTS ix_dim_tally_stock_items_name_trgm")
    op.execute("DROP INDEX IF EXISTS ix_dim_tally_ledgers_name_trgm")

    op.drop_table("fact_tally_voucher_ledgers")
    op.drop_table("fact_tally_voucher_inventory")
    op.drop_table("fact_tally_vouchers")
    op.drop_table("dim_tally_stock_items")
    op.drop_table("dim_tally_ledgers")
    op.drop_table("tally_sync_watermarks")
