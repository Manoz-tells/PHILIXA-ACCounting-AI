"""Integration tests for PostgreSQL FORCE RLS tenant isolation and idempotent AlterID warehouse ETL."""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.database.session import AsyncSessionLocal
from app.models.organization import Organization
from app.models.tally import TallyReadCompany
from app.models.tally_warehouse import (
    DimTallyLedger,
    DimTallyStockItem,
    FactTallyVoucher,
    FactTallyVoucherInventory,
    FactTallyVoucherLedger,
    TallySyncWatermark,
)
from app.services.tally.tally_warehouse_sync import (
    analytics_session,
    reconcile_deleted_guids,
    sync_warehouse_from_snapshot,
    upsert_warehouse_delta,
)


def _sample_records(prefix: str, *, alter_id: int = 10, qty: str = "5.0000", amount: str = "1750.00", cancelled: bool = False):
    return [
        {
            "kind": "ledger",
            "row": {
                "guid": f"{prefix}-led-1",
                "master_id": 1,
                "alter_id": alter_id,
                "name": f"{prefix} Supplier",
                "parent_group": "Sundry Creditors",
                "gstin": "07ABCDE1234F1Z5",
                "state": "Delhi",
                "closing_balance": f"-{amount}",
                "is_supplier": True,
                "is_customer": False,
            },
        },
        {
            "kind": "stock_item",
            "row": {
                "guid": f"{prefix}-item-1",
                "master_id": 2,
                "alter_id": alter_id,
                "name": f"{prefix} Cement",
                "parent_group": "Primary",
                "base_unit": "bags",
                "hsn_code": "2523",
                "gst_rate": "28.00",
                "closing_qty": qty,
                "closing_value": amount,
            },
        },
        {
            "kind": "voucher",
            "row": {
                "guid": f"{prefix}-vch-1",
                "master_id": 3,
                "alter_id": alter_id,
                "voucher_number": f"{prefix}-01",
                "reference_no": f"REF-{prefix}",
                "voucher_date": "2026-11-20",
                "voucher_type": "Purchase",
                "party_ledger_guid": f"{prefix}-led-1",
                "party_name": f"{prefix} Supplier",
                "total_amount": amount,
                "is_cancelled": cancelled,
                "is_optional": False,
                "narration": "Test sync",
                "inventory_lines": [
                    {
                        "voucher_date": "2026-11-20",
                        "voucher_type": "Purchase",
                        "party_name": f"{prefix} Supplier",
                        "item_guid": f"{prefix}-item-1",
                        "item_name": f"{prefix} Cement",
                        "quantity": qty,
                        "unit": "bags",
                        "rate": "350.0000",
                        "discount_amount": "0.00",
                        "amount": amount,
                        "gst_rate": "28.00",
                    }
                ],
                "ledger_lines": [
                    {
                        "voucher_date": "2026-11-20",
                        "ledger_guid": f"{prefix}-led-1",
                        "ledger_name": f"{prefix} Supplier",
                        "ledger_group": "Sundry Creditors",
                        "amount": amount,
                        "is_deemed_positive": False,
                        "bill_ref_name": f"REF-{prefix}",
                        "bill_type": "New Ref",
                        "due_date": "2026-12-20",
                    }
                ],
            },
        },
    ]


def test_warehouse_rls_isolation_idempotency_edit_and_delete():
    asyncio.run(_verify_warehouse_rls_isolation_idempotency_edit_and_delete())


async def _verify_warehouse_rls_isolation_idempotency_edit_and_delete():
    tag = uuid.uuid4().hex[:8]
    org_a = f"test_org_a_{tag}"
    org_b = f"test_org_b_{tag}"
    comp_a = uuid.uuid4().hex[:32]
    comp_b = uuid.uuid4().hex[:32]

    async with AsyncSessionLocal() as db:
        db.add_all(
            [
                Organization(id=org_a, name=f"Org A {tag}", slug=f"org-a-{tag}"),
                Organization(id=org_b, name=f"Org B {tag}", slug=f"org-b-{tag}"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                TallyReadCompany(
                    id=comp_a, organization_id=org_a, device_id=None, identity=f"id-a-{tag}", name=f"Co A {tag}", enabled=True
                ),
                TallyReadCompany(
                    id=comp_b, organization_id=org_b, device_id=None, identity=f"id-b-{tag}", name=f"Co B {tag}", enabled=True
                ),
            ]
        )
        await db.commit()

    try:
        async with AsyncSessionLocal() as db:
            await upsert_warehouse_delta(db, org_a, comp_a, _sample_records("A", alter_id=10))
            await upsert_warehouse_delta(db, org_b, comp_b, _sample_records("B", alter_id=20))

        # 1. Cross-tenant FORCE RLS verification across all 6 warehouse tables
        async with analytics_session(org_a, comp_a) as ro_db:
            for model in (
                TallySyncWatermark,
                DimTallyLedger,
                DimTallyStockItem,
                FactTallyVoucher,
                FactTallyVoucherInventory,
                FactTallyVoucherLedger,
            ):
                all_rows = list((await ro_db.scalars(select(model))).all())
                assert len(all_rows) >= 1
                assert all(r.organization_id == org_a and r.company_id == comp_a for r in all_rows)

                explicit_b = list((await ro_db.scalars(select(model).where(model.organization_id == org_b))).all())
                assert explicit_b == []

        # 2. Fail-closed verification when app.org_id / app.company_id are unset
        async with AsyncSessionLocal() as unconfigured:
            async with unconfigured.begin():
                await unconfigured.execute(text("SET LOCAL ROLE philixa_analytics_ro"))
                await unconfigured.execute(
                    text("SELECT set_config('app.org_id', '', true), set_config('app.company_id', '', true)")
                )
                assert list((await unconfigured.scalars(select(FactTallyVoucher))).all()) == []

        # 3. Read-only kernel enforcement inside analytics_session
        async with analytics_session(org_a, comp_a) as ro_db:
            with pytest.raises(DBAPIError):
                await ro_db.execute(
                    text("DELETE FROM fact_tally_vouchers WHERE organization_id = :org"), {"org": org_a}
                )

        # 4. Idempotency + edit with higher AlterID + cancelled flag
        async with AsyncSessionLocal() as db:
            await upsert_warehouse_delta(db, org_a, comp_a, _sample_records("A", alter_id=10))
            inv_count = await db.scalar(
                select(func.count()).select_from(FactTallyVoucherInventory).where(FactTallyVoucherInventory.company_id == comp_a)
            )
            assert inv_count == 1

            await upsert_warehouse_delta(
                db, org_a, comp_a, _sample_records("A", alter_id=15, qty="8.0000", amount="2800.00", cancelled=True)
            )
            vch = await db.scalar(select(FactTallyVoucher).where(FactTallyVoucher.company_id == comp_a))
            assert vch is not None
            assert vch.alter_id == 15
            assert vch.is_cancelled is True
            assert Decimal(str(vch.total_amount)) == Decimal("2800.00")
            inv_qty = await db.scalar(
                select(FactTallyVoucherInventory.quantity).where(FactTallyVoucherInventory.company_id == comp_a)
            )
            assert Decimal(str(inv_qty)) == Decimal("8.0000")
            wm = await db.get(TallySyncWatermark, comp_a)
            assert wm is not None and wm.last_voucher_alter_id == 15

            # 5. Hard-delete via GUID reconciliation
            deleted = await reconcile_deleted_guids(
                db, org_a, comp_a, {"ledgers": [], "stock_items": ["A-item-1"], "vouchers": []}
            )
            assert deleted["ledgers"] == 1
            assert deleted["stock_items"] == 0
            assert deleted["vouchers"] == 1
            vch_after = await db.scalar(select(FactTallyVoucher).where(FactTallyVoucher.company_id == comp_a))
            assert vch_after is not None and vch_after.is_deleted is True
    finally:
        async with AsyncSessionLocal() as cleanup_db:
            await cleanup_db.execute(text("DELETE FROM organizations WHERE id IN (:a, :b)"), {"a": org_a, "b": org_b})
            await cleanup_db.commit()


def test_fuzzystrmatch_extension_and_snapshot_rls_enrichment():
    asyncio.run(_verify_fuzzystrmatch_extension_and_snapshot_rls_enrichment())


async def _verify_fuzzystrmatch_extension_and_snapshot_rls_enrichment():
    tag = uuid.uuid4().hex[:8]
    org_a = f"test_snap_a_{tag}"
    org_b = f"test_snap_b_{tag}"
    comp_a = uuid.uuid4().hex[:32]
    comp_b = uuid.uuid4().hex[:32]

    catalog_a = {
        "non_gst": False,
        "cost_centres_enabled": False,
        "companies": [
            '<COMPANY NAME="Co Snap A"><ISGSTON>Yes</ISGSTON><STATENAME>Haryana</STATENAME><COUNTRYNAME>India</COUNTRYNAME><BOOKSFROM>20260401</BOOKSFROM></COMPANY>'
        ],
        "tax_units": [
            '<TAXUNIT NAME="Default Tax Unit"><STATENAME /><GSTREGNUMBER /></TAXUNIT>',
            '<TAXUNIT NAME="Haryana Registration"><STATENAME>Haryana</STATENAME><GSTREGNUMBER>06ABCPE1234F1ZF</GSTREGNUMBER></TAXUNIT>',
        ],
        "groups": [
            '<GROUP NAME="Fixed Assets"><PARENT>Primary</PARENT></GROUP>',
            '<GROUP NAME="Machinery"><PARENT>Fixed Assets</PARENT></GROUP>',
        ],
        "stock_groups": [
            '<STOCKGROUP NAME="Fabrics"><PARENT>Primary</PARENT><HSNDETAILS.LIST><HSNCODE>5208</HSNCODE></HSNDETAILS.LIST></STOCKGROUP>'
        ],
        "ledgers": [
            '<LEDGER NAME="Lathe Machine"><GUID>snap-led-1</GUID><PARENT>Machinery</PARENT><STATENAME /><LEDGSTREGDETAILS.LIST><GSTREGISTRATIONTYPE>Regular</GSTREGISTRATIONTYPE><STATE>Haryana</STATE><GSTIN>06ABCPF1234G1ZC</GSTIN></LEDGSTREGDETAILS.LIST></LEDGER>'
        ],
        "items": [
            '<STOCKITEM NAME="Cotton Fabric"><GUID>snap-item-1</GUID><PARENT>Fabrics</PARENT><BASEUNITS>mtr</BASEUNITS><CLOSINGBALANCE>400 mtr</CLOSINGBALANCE><HSNDETAILS.LIST><SRCOFHSNDETAILS>As per Company/Stock Group</SRCOFHSNDETAILS><HSNCODE /></HSNDETAILS.LIST></STOCKITEM>'
        ],
        "units": [],
        "godowns": [],
    }

    async with AsyncSessionLocal() as db:
        ext_name = await db.scalar(text("SELECT extname FROM pg_extension WHERE extname = 'fuzzystrmatch'"))
        assert ext_name == "fuzzystrmatch"

        db.add_all(
            [
                Organization(id=org_a, name=f"Snap Org A {tag}", slug=f"snap-a-{tag}"),
                Organization(id=org_b, name=f"Snap Org B {tag}", slug=f"snap-b-{tag}"),
            ]
        )
        await db.flush()
        db.add_all(
            [
                TallyReadCompany(
                    id=comp_a, organization_id=org_a, device_id=None, identity=f"id-sa-{tag}", name="Co Snap A", enabled=True
                ),
                TallyReadCompany(
                    id=comp_b, organization_id=org_b, device_id=None, identity=f"id-sb-{tag}", name="Co Snap B", enabled=True
                ),
            ]
        )
        await db.commit()

    try:
        async with AsyncSessionLocal() as db:
            counts = await sync_warehouse_from_snapshot(db, org_a, comp_a, "Co Snap A", catalog_a, commit=True)
            assert counts["ledgers"] == 1
            assert counts["stock_items"] == 1

        async with analytics_session(org_a, comp_a) as ro_a:
            wm = await ro_a.scalar(select(TallySyncWatermark))
            assert wm is not None
            assert wm.is_gst_on is True
            assert wm.company_gstin == "06ABCPE1234F1ZF"
            assert wm.company_state == "Haryana"
            assert wm.masters_synced_at is not None
            assert wm.last_synced_at is None  # Never falsely mark transactions synced on master-only snapshot!

            led = await ro_a.scalar(select(DimTallyLedger))
            assert led is not None
            assert led.state == "Haryana"
            assert led.gst_registration_type == "Regular"
            assert "|fixed assets|" in (led.group_lineage or "")

            itm = await ro_a.scalar(select(DimTallyStockItem))
            assert itm is not None
            assert itm.hsn_code == "5208"
            assert itm.hsn_source == "stock_group"

        async with analytics_session(org_b, comp_b) as ro_b:
            assert await ro_b.scalar(select(TallySyncWatermark)) is None
            assert await ro_b.scalar(select(DimTallyLedger)) is None
    finally:
        async with AsyncSessionLocal() as cleanup_db:
            await cleanup_db.execute(text("DELETE FROM organizations WHERE id IN (:a, :b)"), {"a": org_a, "b": org_b})
            await cleanup_db.commit()
